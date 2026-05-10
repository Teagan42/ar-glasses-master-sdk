"""
M2 — HUD compositor for the Rokid Air/Max display.

Renders Home Assistant entity state cards on the Rokid glasses screen using
pygame.  The glasses appear as a standard HDMI monitor (1920×1080, or
3840×1080 in side-by-side mode split across both eyes).

Design rules (from RayNeo Feishu docs, applied here because Rokid has a
similar birdbath waveguide with 45° FoV):
- Background: pure black (0, 0, 0) — waveguide passes light, not dark.
- Foreground: bright green (0, 255, 128) or cyan (0, 220, 255).
- Safety margin: at least 24 px on every edge.
- Minimum line weight: 2 px.
- Font size: 28 px for body, 36 px for headings.

The compositor runs in its own asyncio task and updates whenever the state
dictionary changes.  Entity state changes pushed by HaClient are applied
via `update_entity(entity_id, state, attributes)`.
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Optional

log = logging.getLogger(__name__)

# Colour palette (RGB tuples).
BLACK = (0, 0, 0)
GREEN = (0, 255, 128)
CYAN = (0, 220, 255)
YELLOW = (255, 220, 0)
RED = (255, 60, 60)
GREY = (80, 80, 80)
WHITE = (255, 255, 255)

# Domain → accent colour mapping for entity cards.
DOMAIN_COLOURS: dict[str, tuple[int, int, int]] = {
    "light": YELLOW,
    "switch": GREEN,
    "lock": CYAN,
    "alarm_control_panel": RED,
    "media_player": CYAN,
    "binary_sensor": GREEN,
    "sensor": WHITE,
    "climate": CYAN,
}


@dataclass
class EntityCard:
    entity_id: str
    state: str = "unavailable"
    attributes: dict[str, Any] = field(default_factory=dict)

    @property
    def domain(self) -> str:
        return self.entity_id.split(".", 1)[0]

    @property
    def friendly_name(self) -> str:
        return self.attributes.get("friendly_name", self.entity_id)

    @property
    def accent(self) -> tuple[int, int, int]:
        return DOMAIN_COLOURS.get(self.domain, GREEN)


class Hud:
    """Pygame-based HUD compositor.

    Call `update_entity(...)` from any asyncio coroutine to push state changes.
    Run `run()` as an asyncio task — it owns the pygame event loop in a thread.
    """

    def __init__(self, config: "AppConfig") -> None:  # type: ignore[name-defined]
        self._cfg = config
        self._entities: dict[str, EntityCard] = {}
        # Initialise entity cards from the watch list.
        for eid in config.hud.watch_entities:
            self._entities[eid] = EntityCard(entity_id=eid)

        self._dirty = asyncio.Event()
        self._screen: Optional[Any] = None  # pygame.Surface
        self._font_body: Optional[Any] = None
        self._font_heading: Optional[Any] = None
        self._font_small: Optional[Any] = None
        self._running = False

        # Overlay message (e.g. voice transcript or confirmation prompt).
        self._overlay: Optional[str] = None
        self._overlay_colour: tuple[int, int, int] = CYAN

    # ── Public API ────────────────────────────────────────────────────────────

    async def update_entity(
        self, entity_id: str, state: str, attributes: dict[str, Any]
    ) -> None:
        """Apply a state update and mark the HUD as dirty."""
        if entity_id not in self._entities:
            if self._cfg.hud.watch_entities and entity_id not in self._cfg.hud.watch_entities:
                return
            self._entities[entity_id] = EntityCard(entity_id=entity_id)
        card = self._entities[entity_id]
        card.state = state
        card.attributes = attributes
        self._dirty.set()

    async def show_overlay(self, text: str, colour: tuple[int, int, int] = CYAN) -> None:
        """Show a temporary full-width overlay (transcript, confirmation, etc.)."""
        self._overlay = text
        self._overlay_colour = colour
        self._dirty.set()

    async def clear_overlay(self) -> None:
        """Remove the overlay text."""
        self._overlay = None
        self._dirty.set()

    async def run(self) -> None:
        """Main HUD task — blocks until cancelled."""
        import pygame

        self._running = True
        os.environ.setdefault("SDL_VIDEODRIVER", "x11")
        os.environ.setdefault("DISPLAY", self._cfg.hud.display)

        pygame.init()
        pygame.font.init()

        flags = pygame.FULLSCREEN if self._cfg.hud.fullscreen else 0
        self._screen = pygame.display.set_mode(
            (self._cfg.hud.width, self._cfg.hud.height), flags
        )
        pygame.display.set_caption("Rokid HA Companion")

        self._font_heading = pygame.font.SysFont("DejaVu Sans", 36, bold=True)
        self._font_body = pygame.font.SysFont("DejaVu Sans", self._cfg.hud.font_size)
        self._font_small = pygame.font.SysFont("DejaVu Sans", 20)

        log.info("HUD started (%dx%d)", self._cfg.hud.width, self._cfg.hud.height)

        try:
            while self._running:
                # Process pygame events (needed to keep the window responsive).
                for event in pygame.event.get():
                    if event.type == pygame.QUIT:
                        self._running = False

                # Redraw only when state has changed.
                if self._dirty.is_set():
                    self._dirty.clear()
                    self._render()

                # Yield to the asyncio event loop.
                await asyncio.sleep(1 / 60)  # ~60 fps cap
        finally:
            pygame.quit()
            log.info("HUD stopped.")

    # ── Rendering ─────────────────────────────────────────────────────────────

    def _render(self) -> None:
        """Redraw the entire screen."""
        import pygame

        screen = self._screen
        assert screen is not None

        screen.fill(BLACK)

        margin = self._cfg.hud.margin_px
        w, h = self._cfg.hud.width, self._cfg.hud.height
        usable_w = w - 2 * margin
        usable_h = h - 2 * margin

        cards = list(self._entities.values())
        n = len(cards)

        if n == 0:
            self._draw_text(
                screen, "Waiting for entity updates…", GREY,
                margin, margin, self._font_body
            )
        else:
            # Grid layout: up to 3 columns, as many rows as needed.
            cols = min(3, n)
            rows = (n + cols - 1) // cols
            card_w = (usable_w - (cols - 1) * margin) // cols
            card_h = min(160, (usable_h - (rows - 1) * margin) // rows)

            for idx, card in enumerate(cards):
                col = idx % cols
                row = idx // cols
                x = margin + col * (card_w + margin)
                y = margin + row * (card_h + margin)
                self._draw_card(screen, card, x, y, card_w, card_h)

        # Overlay (voice transcript / confirmation prompt).
        if self._overlay:
            overlay_surf = pygame.Surface((w, 80), pygame.SRCALPHA)
            overlay_surf.fill((0, 0, 0, 200))
            screen.blit(overlay_surf, (0, h - 80 - margin))
            self._draw_text(
                screen, self._overlay, self._overlay_colour,
                margin, h - 80 - margin + 16, self._font_body, max_width=usable_w
            )

        pygame.display.flip()

    def _draw_card(
        self,
        screen: Any,
        card: EntityCard,
        x: int,
        y: int,
        w: int,
        h: int,
    ) -> None:
        import pygame

        accent = card.accent
        # Card border (2 px minimum line width per design rules).
        pygame.draw.rect(screen, accent, (x, y, w, h), 2, border_radius=8)

        pad = 10
        # Domain icon letter (first char of domain, large).
        icon = card.domain[0].upper()
        icon_surf = self._font_heading.render(icon, True, accent)
        screen.blit(icon_surf, (x + pad, y + pad))

        # Friendly name.
        name_surf = self._font_small.render(card.friendly_name, True, GREY)
        screen.blit(name_surf, (x + pad + 40, y + pad + 4))

        # State value — large and prominent.
        state_colour = self._state_colour(card)
        state_surf = self._font_body.render(card.state.upper(), True, state_colour)
        screen.blit(state_surf, (x + pad, y + h - 44))

    @staticmethod
    def _state_colour(card: EntityCard) -> tuple[int, int, int]:
        state = card.state.lower()
        if state in ("on", "open", "unlocked", "playing", "home"):
            return GREEN
        if state in ("off", "closed", "locked", "paused", "idle"):
            return GREY
        if state in ("unavailable", "unknown"):
            return RED
        return WHITE

    @staticmethod
    def _draw_text(
        screen: Any,
        text: str,
        colour: tuple[int, int, int],
        x: int,
        y: int,
        font: Any,
        max_width: Optional[int] = None,
    ) -> None:
        surf = font.render(text, True, colour)
        screen.blit(surf, (x, y))
