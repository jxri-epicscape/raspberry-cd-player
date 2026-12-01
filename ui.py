#!/usr/bin/env python3
"""
ui.py - Pygame UI for 480×800 portrait display (DRM/KMS).

Layout (playback screen)
------------------------
┌──────────────────────────────┐  ← 480 wide
│  Artist (big)                │  0–44 px
│  Album  (big)                │  44–88 px
│  Year   (small)              │  88–100 px
│    Album Art  400×400        │  100–500 px
│  ── Now Playing title ──     │  508–545 px
│  Scrollable tracklist        │  548–800 px
└──────────────────────────────┘
"""

import logging
import math
import os
import io
import time
from typing import List, Dict, Optional

import pygame

log = logging.getLogger("ui")

WIDTH  = 480
HEIGHT = 800

# Colour palette — Megadesk "Obsidian Jet Black" (no pure black, no amber/blue).
# Primary = platinum; selection = pink→lilac pulsing border (never a fill).
C_BG        = (10,  10,  13)   # #0A0A0D  surface
C_ACCENT    = (234, 234, 239)  # #EAEAEF  platinum (primary emphasis, knob, timeline)
C_TEXT      = (240, 240, 244)  # #F0F0F4  on-surface
C_SUBTEXT   = (166, 166, 178)  # #A6A6B2  muted
C_HIGHLIGHT = (30,  30,  38)   # #1E1E26  hover / selected fill
C_PLAYING   = (240, 240, 244)  # current track text = bright
C_WHITE     = (255, 255, 255)
C_PROGRESS  = (36,  36,  46)   # #24242E  timeline track bg

C_PANEL     = (13,  13,  17)   # #0D0D11  raised card fill
C_PANEL2    = (30,  30,  38)   # #1E1E26  inset / selected row
C_LINE      = (36,  36,  46)   # #24242E  hairline
C_PULSE1    = (255,  95, 168)  # #ff5fa8  selection pulse (pink)
C_PULSE2    = (180, 140, 255)  # #b48cff  selection pulse (lilac)

FONT_TITLE_SIZE    = 40   # artist name
FONT_SUBTITLE_SIZE = 32   # album name
FONT_BOLD_SIZE     = 22
FONT_NORMAL_SIZE   = 18
FONT_SMALL_SIZE    = 15

ART_SIZE        = (340, 340)     # trimmed from 400 to open room for now-playing + timeline
ART_Y           = 92             # two-line header: artist + album(year)
BT_DISPLAY_NAME = "HiFiBerry Player"   # matches bluetooth_handler.BT_NAME

TRACK_LIST_Y       = 548
TRACK_LIST_HEIGHT  = HEIGHT - TRACK_LIST_Y
VISIBLE_TRACKS     = 8


class UI:
    def __init__(self):
        # Alustetaan pygame display-moduuli erikseen
        if not pygame.display.get_init():
            pygame.display.init()
            
        # Trixie/Python 3.13 saattaa vaatia, että SDL tietää mikä DRM-kortti on käytössä
        # Jos kmsdrm ei toimi, kokeillaan poistaa FULLSCREEN ja käyttää tavallista modea
        log.info("Yritetään avata näyttö...")
        
        try:
            # Kokeillaan ensin ilman FULLSCREEN-lippua, jos se aiheuttaa ongelmia DRM:n kanssa
            self.screen = pygame.display.set_mode(
                (WIDTH, HEIGHT),
                pygame.NOFRAME
            )
        except pygame.error as e:
            log.error(f"Näytön avaaminen epäonnistui: {e}")
            # Viimeinen yritys täysin perusasetuksilla
            self.screen = pygame.display.set_mode((WIDTH, HEIGHT))

        pygame.display.set_caption("HiFiBerry Player")
        pygame.mouse.set_visible(False) # Piilotetaan kursori kerralla
        self._load_fonts()
        # ... loput ennallaan ...
        self._art_cache: Dict[str, pygame.Surface] = {}
        self._placeholder = self._make_placeholder()
        self._message_until = 0.0
        self._message_text  = ""
        self._loading_text  = ""
        self._is_loading    = False

        # tracklist scroll offset
        self._track_scroll  = 0

    # ── Fonts ──────────────────────────────────────────────────────────────────
    def _load_fonts(self):
        # Megadesk typography: Wix Madefor Display (headings) + Instrument Sans (body).
        # Loads the TTFs from FONT_DIR if present; otherwise falls back to the SDL
        # default so the UI always renders. Variable TTFs load at regular weight, so
        # headings emulate bold via set_bold().
        font_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")

        def load(fname, size, bold=False):
            p = os.path.join(font_dir, fname)
            try:
                f = pygame.font.Font(p if os.path.exists(p) else None, size)
                if bold and os.path.exists(p):
                    f.set_bold(True)
                return f
            except Exception as e:
                log.debug("font %s failed: %s", fname, e)
                return pygame.font.Font(None, size)

        try:
            self.font_title    = load("WixMadeforDisplay.ttf", FONT_TITLE_SIZE,    bold=True)
            self.font_subtitle = load("WixMadeforDisplay.ttf", FONT_SUBTITLE_SIZE, bold=True)
            self.font_bold     = load("WixMadeforDisplay.ttf", FONT_BOLD_SIZE + 10, bold=True)
            self.font_normal   = load("InstrumentSans.ttf",    FONT_NORMAL_SIZE + 8)
            self.font_small    = load("InstrumentSans.ttf",    FONT_SMALL_SIZE + 6)
        except Exception:
            self.font_title = self.font_subtitle = self.font_bold = \
                self.font_normal = self.font_small = pygame.font.Font(None, 24)

    # ── Helpers ───────────────────────────────────────────────────────────────
    def _make_placeholder(self) -> pygame.Surface:
        surf = pygame.Surface(ART_SIZE)
        surf.fill((40, 40, 50))
        txt = self.font_bold.render("♪", True, C_ACCENT)
        rect = txt.get_rect(center=(ART_SIZE[0] // 2, ART_SIZE[1] // 2))
        surf.blit(txt, rect)
        return surf

    def _render_text(self, text: str, font, color=C_TEXT, max_width=WIDTH - 20) -> pygame.Surface:
        """Render text, truncating with ellipsis if too wide."""
        surf = font.render(text, True, color)
        if surf.get_width() > max_width:
            while text and font.render(text + "…", True, color).get_width() > max_width:
                text = text[:-1]
            surf = font.render(text + "…", True, color)
        return surf

    def _draw_text_centered(self, text: str, font, y: int, color=C_TEXT):
        surf = self._render_text(text, font, color)
        rect = surf.get_rect(centerx=WIDTH // 2, y=y)
        self.screen.blit(surf, rect)

    def _draw_text_left(self, text: str, font, x: int, y: int, color=C_TEXT, max_width: int = WIDTH - 20):
        surf = self._render_text(text, font, color, max_width)
        self.screen.blit(surf, (x, y))

    def _draw_progress_bar(self, x, y, w, h, fraction: float, bg=C_PROGRESS, fg=C_ACCENT):
        pygame.draw.rect(self.screen, bg, (x, y, w, h), border_radius=4)
        if fraction > 0:
            pygame.draw.rect(self.screen, fg, (x, y, int(w * fraction), h), border_radius=4)

    def _load_art(self, path: Optional[str]) -> pygame.Surface:
        if not path:
            return self._placeholder
        if path in self._art_cache:
            return self._art_cache[path]
        try:
            surf = pygame.image.load(path).convert()
            surf = pygame.transform.smoothscale(surf, ART_SIZE)
            self._art_cache[path] = surf
            return surf
        except Exception:
            log.debug("Could not load art: %s", path)
            return self._placeholder

    def _format_seconds(self, secs: float) -> str:
        secs = max(0, int(secs))
        return f"{secs // 60}:{secs % 60:02d}"

    def _sel_pulse(self, lo=C_PULSE1, hi=C_PULSE2, speed=2.4) -> tuple:
        """Selection frame colour — shifts pink↔lilac (the Megadesk pulse)."""
        p = 0.5 + 0.5 * math.sin(time.time() * speed)
        return tuple(int(lo[i] + (hi[i] - lo[i]) * p) for i in range(3))

    def _draw_eq_bars(self, x: int, baseline_y: int, active: bool = True):
        """Four little equaliser bars (bottoms sit on baseline_y)."""
        for i in range(4):
            if active:
                h = 3 + int(10 * (0.5 + 0.5 * math.sin(time.time() * 6.0 + i * 1.1)))
            else:
                h = 3
            pygame.draw.rect(self.screen, C_PULSE2,
                             (x + i * 5, baseline_y - h, 3, h), border_radius=1)

    # ── Loading / message overlays ────────────────────────────────────────────
    def show_loading(self, text: str = "Loading…"):
        self._is_loading    = True
        self._loading_text  = text
        self.screen.fill(C_BG)
        self._draw_text_centered(text, self.font_bold, HEIGHT // 2 - 20, C_ACCENT)
        pygame.display.flip()

    def show_message(self, text: str, duration: float = 2.0):
        self._message_text  = text
        self._message_until = time.time() + duration

    def _draw_message_overlay(self):
        if time.time() < self._message_until:
            overlay = pygame.Surface((WIDTH, 60), pygame.SRCALPHA)
            overlay.fill((0, 0, 0, 180))
            self.screen.blit(overlay, (0, HEIGHT // 2 - 30))
            self._draw_text_centered(self._message_text, self.font_bold, HEIGHT // 2 - 12, C_WHITE)

    # ── Screens ───────────────────────────────────────────────────────────────
    def draw_main_menu(self, items: List[str], selected: int):
        self.screen.fill(C_BG)
        # Brand: lilac dot + wordmark
        pygame.draw.circle(self.screen, C_PULSE2, (150, 52), 7)
        self._draw_text_left("HiFiBerry", self.font_bold, 166, 36, C_TEXT)
        pygame.draw.line(self.screen, C_LINE, (20, 80), (WIDTH - 20, 80), 1)

        item_h    = 70
        start_y   = 130
        pulse_col = self._sel_pulse()
        for i, item in enumerate(items):
            y = start_y + i * item_h
            if i == selected:
                # Selected = subtle fill + pulsing pink→lilac border (Megadesk)
                pygame.draw.rect(self.screen, C_PANEL2,
                                 (10, y - 8, WIDTH - 20, item_h - 10), border_radius=12)
                pygame.draw.rect(self.screen, pulse_col,
                                 (10, y - 8, WIDTH - 20, item_h - 10), width=2, border_radius=12)
                color = C_TEXT
            else:
                color = C_SUBTEXT
            self._draw_text_centered(item, self.font_bold, y + 14, color)

        self._draw_message_overlay()

    def draw_library(self, albums: List[Dict], selected: int):
        self.screen.fill(C_BG)
        self._draw_text_centered("Library", self.font_bold, 15, C_ACCENT)
        pygame.draw.line(self.screen, C_LINE, (20, 50), (WIDTH - 20, 50), 1)

        if not albums:
            self._draw_text_centered("No albums found", self.font_normal, HEIGHT // 2, C_SUBTEXT)
            return

        item_h  = 60
        vis     = (HEIGHT - 60) // item_h
        start_i = max(0, selected - vis // 2)
        y       = 60
        pulse_col = self._sel_pulse()

        for i in range(start_i, min(start_i + vis, len(albums))):
            album = albums[i]
            is_sel = (i == selected)
            if is_sel:
                pygame.draw.rect(self.screen, C_PANEL2, (5, y, WIDTH - 10, item_h - 4), border_radius=8)
                pygame.draw.rect(self.screen, pulse_col, (5, y, WIDTH - 10, item_h - 4), width=2, border_radius=8)
            label  = f"{album.get('artist','?')} – {album.get('title','?')}"
            color  = C_TEXT if is_sel else C_SUBTEXT
            self._draw_text_left(label, self.font_normal, 14, y + 10, color, WIDTH - 28)
            year = album.get("year", "")
            if year:
                yr_surf = self.font_small.render(str(year), True, C_SUBTEXT)
                self.screen.blit(yr_surf, (WIDTH - yr_surf.get_width() - 14, y + 10))
            y += item_h

        self._draw_message_overlay()

    def draw_playback(
        self,
        album_info:    Dict,
        tracklist:     List[Dict],
        current_track: int,
        paused:        bool,
        position:      float = 0,
        duration:      float = 0,
        prod_line:     str   = "",
    ):
        self.screen.fill(C_BG)

        # ── Header ────────────────────────────────────────────────────────────
        artist = album_info.get("artist", "Unknown Artist")
        album  = album_info.get("album",  "Unknown Album")
        year   = str(album_info.get("year", ""))
        album_line = f"{album} · {year}" if year else album
        self._draw_text_centered(artist,     self.font_title,    8,  C_WHITE)
        self._draw_text_centered(album_line, self.font_subtitle, 54, C_SUBTEXT)

        # ── Album art with amber hairline frame ──────────────────────────────
        art   = self._load_art(album_info.get("art_path"))
        art_x = (WIDTH - ART_SIZE[0]) // 2
        pygame.draw.rect(self.screen, C_PANEL,
                         (art_x - 3, ART_Y - 3, ART_SIZE[0] + 6, ART_SIZE[1] + 6),
                         border_radius=12)
        self.screen.blit(art, (art_x, ART_Y))
        pygame.draw.rect(self.screen, C_LINE,
                         (art_x - 3, ART_Y - 3, ART_SIZE[0] + 6, ART_SIZE[1] + 6),
                         width=1, border_radius=12)

        # ── Now playing (EQ marker + title) ──────────────────────────────────
        now_y   = ART_Y + ART_SIZE[1] + 12
        title   = ""
        cur_dur = ""
        if tracklist and 0 <= current_track < len(tracklist):
            t       = tracklist[current_track]
            title   = t.get("title", f"Track {current_track + 1}")
            cur_dur = t.get("duration", "")
        title_surf = self._render_text(title, self.font_bold, C_ACCENT, WIDTH - 96)
        tx = (WIDTH - title_surf.get_width()) // 2
        th = title_surf.get_height()
        self._draw_eq_bars(tx - 27, now_y + th - 5, active=not paused)
        self.screen.blit(title_surf, (tx, now_y))

        # ── Production credit line (optional) ────────────────────────────────
        line_y = now_y + th + 4
        if prod_line:
            self._draw_text_centered(prod_line, self.font_small, line_y, C_SUBTEXT)
            line_y += 20

        # ── Timeline: amber fill + glowing knob ──────────────────────────────
        bar_x, bar_w, bar_h = 24, WIDTH - 48, 6
        bar_y = line_y + 8
        frac  = max(0.0, min(1.0, (position / duration) if duration > 0 else 0))
        pygame.draw.rect(self.screen, C_PANEL2, (bar_x, bar_y, bar_w, bar_h), border_radius=3)
        if frac > 0:
            pygame.draw.rect(self.screen, C_ACCENT,
                             (bar_x, bar_y, int(bar_w * frac), bar_h), border_radius=3)
        knob_x   = bar_x + int(bar_w * frac)
        knob_y   = bar_y + bar_h // 2
        knob_col = C_ACCENT       if not paused else (120, 120, 135)
        glow_col = (60, 48, 86)   if not paused else ( 40,  40,  50)
        pygame.draw.circle(self.screen, glow_col, (knob_x, knob_y), 9)
        pygame.draw.circle(self.screen, knob_col, (knob_x, knob_y), 5)

        # position / duration  (e.g.  1:38            4:01)
        times_y = bar_y + bar_h + 6
        self._draw_text_left(self._format_seconds(position), self.font_small,
                             bar_x, times_y, C_SUBTEXT)
        if cur_dur:
            d_surf = self.font_small.render(str(cur_dur), True, C_SUBTEXT)
            self.screen.blit(d_surf, (bar_x + bar_w - d_surf.get_width(), times_y))

        # ── Tracklist ─────────────────────────────────────────────────────────
        tl_y = max(TRACK_LIST_Y, times_y + 24)
        pygame.draw.line(self.screen, C_LINE, (20, tl_y - 6), (WIDTH - 20, tl_y - 6), 1)

        # Auto-scroll to keep current track visible
        if current_track < self._track_scroll:
            self._track_scroll = current_track
        elif current_track >= self._track_scroll + VISIBLE_TRACKS:
            self._track_scroll = current_track - VISIBLE_TRACKS + 1

        row_h     = (HEIGHT - tl_y) // VISIBLE_TRACKS
        pulse_col = self._sel_pulse()
        for row, i in enumerate(range(self._track_scroll, self._track_scroll + VISIBLE_TRACKS)):
            if i >= len(tracklist):
                break
            t      = tracklist[i]
            y      = tl_y + row * row_h
            is_cur = (i == current_track)
            if is_cur:
                # Pulsing amber selection frame (the mockup's signature)
                pygame.draw.rect(self.screen, C_PANEL2, (6, y, WIDTH - 12, row_h - 3), border_radius=7)
                pygame.draw.rect(self.screen, pulse_col, (6, y, WIDTH - 12, row_h - 3), width=2, border_radius=7)
            num   = f"{t.get('num', i + 1):02d}"
            ttl   = t.get("title", f"Track {i + 1}")
            dur   = str(t.get("duration", ""))
            color = C_PLAYING if is_cur else C_TEXT
            num_s = self.font_small.render(num, True, C_ACCENT if is_cur else C_SUBTEXT)
            self.screen.blit(num_s, (16, y + (row_h - num_s.get_height()) // 2))
            dur_w = 0
            if dur:
                dur_s = self.font_small.render(dur, True, C_SUBTEXT)
                dur_w = dur_s.get_width()
                self.screen.blit(dur_s, (WIDTH - 18 - dur_w, y + (row_h - dur_s.get_height()) // 2))
            self._draw_text_left(ttl, self.font_small, 44, y + (row_h - 15) // 2,
                                 color, WIDTH - 62 - dur_w)

        self._draw_message_overlay()

    def draw_bluetooth(self, status: str, device_name: str = "",
                       volume: int = 0, pending_passkey: str = None,
                       track_info: dict = None):
        """Bluetooth A2DP sink screen.

        When pending_passkey is set, shows full-screen passkey confirmation.
        """
        self.screen.fill(C_BG)

        # ── Passkey confirmation screen ────────────────────────────────────────
        if pending_passkey:
            # Title
            self._draw_text_centered("Pairing…", self.font_bold, 30, C_ACCENT)
            pygame.draw.line(self.screen, C_LINE, (20, 72), (WIDTH - 20, 72), 1)

            self._draw_text_centered(
                "Check your phone shows:", self.font_small, 95, C_SUBTEXT
            )

            # Glow box first, number on top
            blink   = int(time.time() * 2) % 2 == 0
            box_col = (95, 75, 160) if blink else (50, 40, 90)
            pygame.draw.rect(self.screen, box_col,
                             (30, 120, WIDTH - 60, 125), border_radius=14)
            pk_surf = pygame.font.Font(None, 120).render(pending_passkey, True, C_WHITE)
            self.screen.blit(pk_surf, pk_surf.get_rect(center=(WIDTH // 2, 183)))

            # Single instruction — no joystick needed
            self._draw_text_centered(
                "If it matches, confirm", self.font_normal, 270, C_TEXT
            )
            self._draw_text_centered(
                "on your phone.", self.font_normal, 305, C_TEXT
            )
            self._draw_text_centered(
                "(Pi has already confirmed)",
                self.font_small, 345, C_SUBTEXT
            )

            self._draw_message_overlay()
            return

        # ── Normal Bluetooth screen ────────────────────────────────────────────
        self._draw_text_centered("Bluetooth Play", self.font_bold, 20, C_ACCENT)
        pygame.draw.line(self.screen, C_LINE, (20, 60), (WIDTH - 20, 60), 1)

        connected  = (status == "connected")
        ti         = track_info or {}
        has_track  = connected and bool(ti.get("title") or ti.get("artist"))

        if has_track:
            # ── Now-playing layout ─────────────────────────────────────────────
            y = 82

            # Artist
            artist = ti.get("artist", "")
            if artist:
                self._draw_text_centered(artist, self.font_bold, y, C_WHITE)
            y += 58          # generous gap after artist

            # Title
            title = ti.get("title", "")
            if title:
                self._draw_text_centered(title, self.font_subtitle, y, C_TEXT)
            y += 54          # generous gap after title

            # Album
            album = ti.get("album", "")
            if album:
                self._draw_text_centered(album, self.font_normal, y, C_SUBTEXT)
            y += 46          # generous gap after album

            pygame.draw.line(self.screen, C_PROGRESS,
                             (20, y), (WIDTH - 20, y), 1)
            y += 16

            # Progress bar with live-interpolated position
            dur_ms  = ti.get("duration_ms", 0)
            pos_ms  = ti.get("pos_ms", 0)
            polled  = ti.get("polled_at", 0)
            if ti.get("status") == "playing" and polled:
                pos_ms = pos_ms + int((time.monotonic() - polled) * 1000)
            pos_ms  = max(0, min(pos_ms, dur_ms) if dur_ms else pos_ms)
            frac    = (pos_ms / dur_ms) if dur_ms > 0 else 0.0
            self._draw_progress_bar(20, y, WIDTH - 40, 8, frac)
            y += 16
            pos_s = self._format_seconds(pos_ms / 1000)
            dur_s = self._format_seconds(dur_ms / 1000)
            self._draw_text_left(pos_s, self.font_small, 20, y, C_SUBTEXT)
            dur_surf = self.font_small.render(dur_s, True, C_SUBTEXT)
            self.screen.blit(dur_surf, (WIDTH - dur_surf.get_width() - 20, y))
            y += 38

            # Small BT symbol — spine offset left so barbs centre on cx
            cx, cy   = WIDTH // 2, y + 55
            ring_col = (180, 140, 255)
            glow_col = (50, 38, 86)
            is_playing = (ti.get("status") == "playing")
            if is_playing:
                pulse    = 0.5 + 0.5 * math.sin(time.time() * 3.0)
                r_glow   = int(38 + 8 * pulse)
                glow_col = (int(55 + 25 * pulse), int(42 + 18 * pulse), int(90 + 35 * pulse))
            else:
                r_glow = 40
            pygame.draw.circle(self.screen, glow_col, (cx, cy), r_glow)
            pygame.draw.circle(self.screen, ring_col, (cx, cy), 36, 3)
            bt_h = 26
            bx   = cx - 6          # shift spine left by half barb-width (12/2)
            by   = cy - bt_h // 2
            col_bt = (210, 190, 255)
            pygame.draw.line(self.screen, col_bt, (bx, by), (bx, by + bt_h), 2)
            tr = (bx + 12, by + 8);  br = (bx + 12, cy + 8)
            pygame.draw.line(self.screen, col_bt, (bx, by), tr, 2)
            pygame.draw.line(self.screen, col_bt, tr, (bx, cy), 2)
            pygame.draw.line(self.screen, col_bt, (bx, cy), br, 2)
            pygame.draw.line(self.screen, col_bt, br, (bx, by + bt_h), 2)
            y = cy + 52

            # Device dot + name
            dot_col = (80, 200, 80)
            pygame.draw.circle(self.screen, dot_col, (28, y + 10), 6)
            self._draw_text_left(device_name or "Connected", self.font_small,
                                 44, y, C_SUBTEXT)
            y += 34

        else:
            # ── Waiting / connected-no-track layout ────────────────────────────
            cx, cy   = WIDTH // 2, 210
            ring_col = (180, 140, 255) if connected else (110, 90, 160)
            glow_col = (50, 38,  86)   if connected else (34, 26,  60)
            pygame.draw.circle(self.screen, glow_col, (cx, cy), 78)
            pygame.draw.circle(self.screen, ring_col, (cx, cy), 72, 4)
            bt_h = 50
            bx   = cx - 11         # shift spine left by half barb-width (22/2)
            by   = cy - bt_h // 2
            col_bt = (210, 190, 255)
            pygame.draw.line(self.screen, col_bt, (bx, by), (bx, by + bt_h), 3)
            tr = (bx + 22, by + 15);  br = (bx + 22, cy + 15)
            pygame.draw.line(self.screen, col_bt, (bx, by), tr, 3)
            pygame.draw.line(self.screen, col_bt, tr, (bx, cy), 3)
            pygame.draw.line(self.screen, col_bt, (bx, cy), br, 3)
            pygame.draw.line(self.screen, col_bt, br, (bx, by + bt_h), 3)

            if status == "unavailable":
                dot_color   = (200, 60, 60)
                status_text = "No Bluetooth adapter found"
            elif connected:
                dot_color   = (80, 200, 80)
                status_text = device_name or "Connected"
            else:
                blink       = int(time.time() * 1.5) % 2 == 0
                dot_color   = (170, 140, 230) if blink else (80, 65, 120)
                status_text = "Waiting for connection…"

            dot_y = 330
            pygame.draw.circle(self.screen, dot_color, (30, dot_y + 9), 7)
            self._draw_text_left(status_text, self.font_normal, 48, dot_y, C_TEXT)
            self._draw_text_centered(
                f'This device: "{BT_DISPLAY_NAME}"',
                self.font_small, 370, C_SUBTEXT
            )
            y = 415

        # ── Volume bar — inline "Vol ████░░░ 45%" ─────────────────────────────
        if volume > 0:
            lbl  = self.font_small.render("Vol", True, C_SUBTEXT)
            pct  = self.font_small.render(f"{volume}%", True, C_SUBTEXT)
            th   = lbl.get_height()
            row_y = max(y + 10, 422)
            lx   = 20
            rx   = WIDTH - 20 - pct.get_width()
            bx   = lx + lbl.get_width() + 6
            bw   = rx - bx - 6
            by   = row_y + (th - 6) // 2   # vertically centre the 6 px bar
            frac = max(0.0, min(1.0, volume / 100))
            self.screen.blit(lbl, (lx, row_y))
            self.screen.blit(pct, (rx, row_y))
            self._draw_progress_bar(bx, by, bw, 6, frac)

        self._draw_message_overlay()

    def draw_power_menu(self, items: List[str], selected: int):
        """Power submenu: Restart / Shut Down / Cancel.  BACK also cancels."""
        self.screen.fill(C_BG)

        # Power icon — circle with a line notch at the top (coral = Megadesk danger)
        cx, cy = WIDTH // 2, 170
        pygame.draw.circle(self.screen, (70, 42, 40), (cx, cy), 60)
        pygame.draw.circle(self.screen, (255, 120, 110), (cx, cy), 53, 4)
        pygame.draw.rect(self.screen, C_BG, (cx - 5, cy - 58, 10, 36))
        pygame.draw.rect(self.screen, (255, 180, 171), (cx - 3, cy - 55, 6, 30))

        self._draw_text_centered("Power", self.font_bold, 255, (255, 180, 171))
        pygame.draw.line(self.screen, C_LINE, (60, 300), (WIDTH - 60, 300), 1)

        item_h    = 66
        start_y   = 330
        pulse_col = self._sel_pulse()
        for i, item in enumerate(items):
            y = start_y + i * item_h
            if i == selected:
                pygame.draw.rect(self.screen, C_PANEL2,
                                 (40, y - 8, WIDTH - 80, item_h - 12), border_radius=10)
                pygame.draw.rect(self.screen, pulse_col,
                                 (40, y - 8, WIDTH - 80, item_h - 12), width=2, border_radius=10)
                color = C_TEXT
            else:
                color = C_SUBTEXT if item == "Cancel" else C_TEXT
            self._draw_text_centered(item, self.font_bold, y + 8, color)

        self._draw_message_overlay()

    def draw_wrapped(self, summary: Dict):
        self.screen.fill(C_BG)
        self._draw_text_centered("Music Wrapped", self.font_bold, 20, C_ACCENT)
        pygame.draw.line(self.screen, C_LINE, (20, 65), (WIDTH - 20, 65), 1)

        y = 85
        dy = 28

        def row(label, value, color=C_TEXT):
            nonlocal y
            self._draw_text_left(label, self.font_small, 20, y, C_SUBTEXT)
            val_s = self.font_small.render(str(value), True, color)
            self.screen.blit(val_s, (WIDTH - val_s.get_width() - 20, y))
            y += dy

        row("Total plays", summary.get("total_plays", 0), C_WHITE)
        row("Top artist",  summary.get("top_artist",  "—"), C_ACCENT)
        row("Top album",   summary.get("top_album",   "—"), C_WHITE)
        row("Top track",   summary.get("top_track",   "—"), C_ACCENT)

        y += 10
        self._draw_text_centered("Recent plays", self.font_bold, y, C_WHITE)
        y += dy + 5
        for entry in summary.get("recent", [])[:8]:
            self._draw_text_left(
                f"  {entry.get('artist','')} – {entry.get('title','')}",
                self.font_small, 20, y, C_TEXT
            )
            y += dy
            if y > HEIGHT - 30:
                break

        self._draw_text_centered("↑↓ BACK", self.font_small, HEIGHT - 24, C_SUBTEXT)
