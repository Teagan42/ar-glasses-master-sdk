"""
M4 — Voice pipeline: ALSA microphone → wake-word → HA Assist → TTS playback.

Flow
----
1. Open the ALSA/PipeWire microphone with PyAudio (standard UAC driver, no SDK).
2. Stream 30 ms PCM chunks through openwakeword for on-device wake detection.
3. On wake: open an HA Assist pipeline WebSocket run with start_stage="stt".
4. Stream PCM chunks to HA until the pipeline reports stt-end.
5. Wait for the intent result (intent-end event) and tts-end event.
6. Download the TTS audio URL and play via ALSA.
7. Show live transcript on the HUD overlay throughout.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import ssl
import time
from typing import TYPE_CHECKING, Any, Optional

import aiohttp
import pyaudio
import websockets

if TYPE_CHECKING:
    from .config import AppConfig
    from .hud import Hud

log = logging.getLogger(__name__)

# Audio constants.
SAMPLE_RATE = 16_000
CHANNELS = 1
FORMAT = pyaudio.paInt16
BYTES_PER_SAMPLE = 2


class AudioPipeline:
    """Bare-metal audio pipeline: mic → wake → HA Assist → speaker.

    Run `await pipeline.run()` as an asyncio task.
    """

    def __init__(self, config: "AppConfig", hud: "Hud") -> None:
        self._cfg = config
        self._hud = hud
        self._running = False
        self._pa: Optional[pyaudio.PyAudio] = None

    async def run(self) -> None:
        """Entry point — loops forever until cancelled."""
        self._running = True
        self._pa = pyaudio.PyAudio()
        try:
            await self._mic_loop()
        finally:
            self._pa.terminate()
            self._running = False

    # ── Mic capture + wake-word ───────────────────────────────────────────────

    async def _mic_loop(self) -> None:
        """Stream mic audio through openwakeword in a background thread."""
        import numpy as np
        from openwakeword.model import Model

        cfg = self._cfg.audio
        chunk_frames = int(SAMPLE_RATE * cfg.chunk_ms / 1000)

        oww = Model(
            wakeword_models=[cfg.wakeword_model],
            inference_framework="tflite",
        )
        log.info("Wake-word model loaded: %s", cfg.wakeword_model)

        stream = self._pa.open(
            format=FORMAT,
            channels=CHANNELS,
            rate=SAMPLE_RATE,
            input=True,
            input_device_index=self._device_index(cfg.mic_device),
            frames_per_buffer=chunk_frames,
        )
        log.info("Microphone open (%s, %d Hz)", cfg.mic_device, SAMPLE_RATE)

        loop = asyncio.get_event_loop()

        try:
            while self._running:
                # Read chunk in executor so we don't block the event loop.
                raw = await loop.run_in_executor(
                    None, lambda: stream.read(chunk_frames, exception_on_overflow=False)
                )
                audio_int16 = np.frombuffer(raw, dtype=np.int16)

                prediction = oww.predict(audio_int16)
                # prediction is a dict of {model_name: score}.
                max_score = max(prediction.values()) if prediction else 0.0

                if max_score >= cfg.wakeword_threshold:
                    log.info("Wake word detected (score=%.2f)", max_score)
                    await self._hud.show_overlay("🎤 Listening…", colour=(0, 220, 255))
                    await self._run_assist_session(stream, chunk_frames, loop)
                    await self._hud.clear_overlay()
                    # Brief pause so the wake word doesn't retrigger immediately.
                    await asyncio.sleep(0.5)
        finally:
            stream.stop_stream()
            stream.close()

    # ── HA Assist pipeline ────────────────────────────────────────────────────

    async def _run_assist_session(
        self,
        mic_stream: pyaudio.Stream,
        chunk_frames: int,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        """Open an HA Assist pipeline WebSocket run and stream mic audio."""
        from .config import get_ha_token
        from .security import build_ssl_context

        cfg = self._cfg
        token = get_ha_token()
        ssl_ctx = build_ssl_context(cfg.ha) if cfg.ha.ssl else None
        url = cfg.ha.ws_url

        try:
            async with websockets.connect(url, ssl=ssl_ctx) as ws:
                # Authenticate.
                msg = json.loads(await ws.recv())
                if msg["type"] != "auth_required":
                    return
                await ws.send(json.dumps({"type": "auth", "access_token": token}))
                msg = json.loads(await ws.recv())
                if msg.get("type") != "auth_ok":
                    log.error("Assist auth failed")
                    return

                # Start pipeline run.
                await ws.send(
                    json.dumps({
                        "id": 1,
                        "type": "assist_pipeline/run",
                        "start_stage": "stt",
                        "end_stage": "tts",
                        "input": {"sample_rate": SAMPLE_RATE},
                    })
                )

                # Wait for the run-start event to get the handler_id.
                handler_id: Optional[str] = None
                msg = json.loads(await ws.recv())
                if msg.get("type") == "result" and msg.get("success"):
                    # Next event carries the handler id.
                    event_msg = json.loads(await ws.recv())
                    handler_id = (
                        event_msg.get("event", {})
                        .get("data", {})
                        .get("runner_data", {})
                        .get("stt_binary_handler_id")
                    )

                if handler_id is None:
                    log.error("Could not get Assist STT handler ID")
                    return

                log.debug("Assist STT handler: %s", handler_id)

                # Stream audio and process events concurrently.
                tts_url: list[Optional[str]] = [None]
                done = asyncio.Event()

                async def send_audio() -> None:
                    """Stream PCM until pipeline signals STT end or task is done."""
                    while not done.is_set():
                        raw = await loop.run_in_executor(
                            None,
                            lambda: mic_stream.read(chunk_frames, exception_on_overflow=False),
                        )
                        # Binary message: 1-byte handler_id + PCM payload.
                        await ws.send(bytes([handler_id]) + raw)
                    # Send empty binary to signal end-of-speech.
                    await ws.send(bytes([handler_id]))

                async def recv_events() -> None:
                    """Process Assist pipeline events until TTS is done."""
                    async for raw in ws:
                        evt = json.loads(raw)
                        etype = evt.get("event", {}).get("type", "")

                        if etype == "stt-end":
                            transcript = (
                                evt.get("event", {})
                                .get("data", {})
                                .get("stt_output", {})
                                .get("text", "")
                            )
                            log.info("Transcript: %s", transcript)
                            await self._hud.show_overlay(f"You: {transcript}")
                            done.set()

                        elif etype == "intent-end":
                            speech = (
                                evt.get("event", {})
                                .get("data", {})
                                .get("intent_output", {})
                                .get("response", {})
                                .get("speech", {})
                                .get("plain", {})
                                .get("speech", "")
                            )
                            if speech:
                                log.info("HA response: %s", speech)
                                await self._hud.show_overlay(f"HA: {speech}", colour=(0, 255, 128))

                        elif etype == "tts-end":
                            tts_url[0] = (
                                evt.get("event", {})
                                .get("data", {})
                                .get("tts_output", {})
                                .get("url")
                            )
                            break

                        elif etype == "error":
                            log.error("Assist pipeline error: %s", evt)
                            done.set()
                            break

                await asyncio.gather(send_audio(), recv_events())

                # Play TTS audio.
                if tts_url[0]:
                    await self._play_tts(tts_url[0])

        except Exception as exc:  # noqa: BLE001
            log.error("Assist session error: %s", exc)

    # ── TTS playback ──────────────────────────────────────────────────────────

    async def _play_tts(self, url: str) -> None:
        """Download TTS audio from HA and play through the ALSA speaker."""
        from .config import get_ha_token
        from .security import build_ssl_context

        cfg = self._cfg
        ssl_ctx = build_ssl_context(cfg.ha) if cfg.ha.ssl else None
        token = get_ha_token()

        # Build absolute URL if HA returns a relative path.
        if url.startswith("/"):
            url = cfg.ha.http_base + url

        try:
            connector = aiohttp.TCPConnector(ssl=ssl_ctx)
            async with aiohttp.ClientSession(connector=connector) as session:
                async with session.get(
                    url, headers={"Authorization": f"Bearer {token}"}
                ) as resp:
                    if resp.status != 200:
                        log.error("TTS download failed: HTTP %d", resp.status)
                        return
                    audio_bytes = await resp.read()

            await asyncio.get_event_loop().run_in_executor(
                None, self._play_pcm_bytes, audio_bytes
            )
        except Exception as exc:  # noqa: BLE001
            log.error("TTS playback error: %s", exc)

    def _play_pcm_bytes(self, data: bytes) -> None:
        """Write raw audio bytes to the ALSA speaker (blocking, runs in executor)."""
        # HA TTS typically returns MP3.  Decode with PyAudio's built-in support
        # via audioop + wave, or fall back to raw PCM if already WAV.
        # For simplicity, use aiohttp already retrieved bytes — play via ALSA.
        import audioop
        import wave

        cfg = self._cfg.audio
        try:
            # Try to read as WAV.
            buf = io.BytesIO(data)
            with wave.open(buf) as wf:
                rate = wf.getframerate()
                channels = wf.getnchannels()
                sampwidth = wf.getsampwidth()
                frames = wf.readframes(wf.getnframes())
        except wave.Error:
            # Not WAV — treat as raw 16-bit PCM at configured sample rate.
            rate = SAMPLE_RATE
            channels = CHANNELS
            sampwidth = BYTES_PER_SAMPLE
            frames = data

        out_stream = self._pa.open(
            format=self._pa.get_format_from_width(sampwidth),
            channels=channels,
            rate=rate,
            output=True,
            output_device_index=self._device_index(cfg.speaker_device),
        )
        try:
            chunk = 1024
            offset = 0
            while offset < len(frames):
                out_stream.write(frames[offset : offset + chunk])
                offset += chunk
        finally:
            out_stream.stop_stream()
            out_stream.close()

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _device_index(self, device_name: str) -> Optional[int]:
        """Resolve an ALSA device name/index string to a PyAudio device index."""
        if device_name in ("default", ""):
            return None
        if device_name.isdigit():
            return int(device_name)
        pa = self._pa
        assert pa is not None
        for i in range(pa.get_device_count()):
            info = pa.get_device_info_by_index(i)
            if device_name.lower() in info["name"].lower():
                return i
        log.warning("Audio device '%s' not found — using default", device_name)
        return None
