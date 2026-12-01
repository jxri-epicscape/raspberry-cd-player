#!/usr/bin/env python3
"""
input_handler.py — e4you Retro Fun (TAC-2) USB joystick driver.

Physical layout
───────────────
  The TAC-2 has two physical fire buttons, but they are wired together and
  send the SAME signal — electrically there is only ONE button. So we treat
  every button index identically and distinguish actions by *how* it is
  pressed (tap count / hold), not by *which* button.

  ABS_X / ABS_Y — joystick axes, range -127..127, flat ≈ 15

Event mapping
─────────────
  Joystick  UP / DOWN / LEFT / RIGHT → the matching InputEvent

  Button  1 short tap     → InputEvent.FIRE      (select / play-pause)
  Button  2 quick taps    → InputEvent.EJECT     (global, any screen)
  Button  3 quick taps    → InputEvent.SHUTDOWN  (global, any screen)
  Button  long press      → InputEvent.BACK

  Tap counting is blind-friendly: on a headless unit you can count taps by
  feel, unlike a timed hold whose progress you cannot see. The cost is that a
  single tap is deferred by MULTI_TAP_WINDOW (~0.3 s) while we wait to see
  whether more taps follow — imperceptible for menu/play-pause use.

  Keyboard input (VNC / noVNC viewers, who DO have the screen) stays
  immediate and still uses the on-screen menus for eject / power.

Hat-motion (D-pad style) is also supported as a fallback.
"""

import logging
import time
from enum import Enum, auto
from typing import Optional

import pygame

log = logging.getLogger("input")

# ── Tuning ────────────────────────────────────────────────────────────────────
LONG_PRESS_THRESHOLD = 0.8   # seconds held → BACK (instead of counting as a tap)
MULTI_TAP_WINDOW     = 0.30  # max gap between taps; also the single-tap resolve delay
AXIS_THRESHOLD       = 0.35  # normalised, device range is -1.0..1.0
AXIS_RELEASE_ZONE    = 0.15  # below this the axis is considered centred
AXIS_DEBOUNCE        = 0.25  # minimum seconds between two events on the same axis


class InputEvent(Enum):
    UP       = auto()
    DOWN     = auto()
    LEFT     = auto()
    RIGHT    = auto()
    FIRE     = auto()
    BACK     = auto()
    EJECT    = auto()   # 2 quick taps — global
    SHUTDOWN = auto()   # 3 quick taps — global


class InputHandler:
    def __init__(self):
        pygame.joystick.init()
        self._joysticks: list = []
        for i in range(pygame.joystick.get_count()):
            self._add_joystick(i)

        # Per-axis state: locked prevents re-fire until stick returns to centre
        # last_time prevents multiple events within the debounce window
        self._axis_locked:    dict[int, bool]  = {}
        self._axis_last_time: dict[int, float] = {}

        # Button press tracking (any index — the TAC-2 buttons are one signal).
        # _btn_down_at: when the current press started (for long-press → BACK).
        # _tap_count / _last_release_at: accumulate quick taps; poll() resolves
        # them into FIRE (1) / EJECT (2) / SHUTDOWN (3) once no more taps follow.
        self._btn_down_at:    Optional[float] = None
        self._tap_count:      int   = 0
        self._last_release_at: float = 0.0

    # ── Hotplug helpers ───────────────────────────────────────────────────────
    def _add_joystick(self, device_index: int):
        """Initialise a newly connected (or boot-time) joystick."""
        try:
            j = pygame.joystick.Joystick(device_index)
            j.init()
            self._joysticks.append(j)
            log.info(
                "Joystick added: %s  (index=%d  axes=%d  buttons=%d  hats=%d)",
                j.get_name(), device_index,
                j.get_numaxes(), j.get_numbuttons(), j.get_numhats(),
            )
        except Exception as e:
            log.warning("Failed to open joystick %d: %s", device_index, e)

    def _remove_joystick(self, instance_id: int):
        """Remove a disconnected joystick by its SDL instance_id."""
        for j in self._joysticks[:]:
            try:
                if j.get_instance_id() == instance_id:
                    self._joysticks.remove(j)
                    log.info("Joystick removed (instance_id=%d)", instance_id)
                    return
            except Exception:
                self._joysticks.remove(j)

    # ── Public interface ──────────────────────────────────────────────────────
    def process(self, event: pygame.event.Event) -> Optional[InputEvent]:
        """
        Call once per pygame event.
        Returns an InputEvent or None if the event should be ignored.
        """
        et = event.type

        # ── Hotplug ───────────────────────────────────────────────────────────
        if et == pygame.JOYDEVICEADDED:
            self._add_joystick(event.device_index)
            return None

        if et == pygame.JOYDEVICEREMOVED:
            self._remove_joystick(event.instance_id)
            return None

        # ── Keyboard (remote control via VNC / noVNC) ─────────────────────────
        # Lets the UI be driven from another machine over screen sharing, since
        # a VNC viewer sends key events rather than joystick events.
        if et == pygame.KEYDOWN:
            return self._handle_key(event.key)

        # ── Buttons (any index — the TAC-2's buttons share one signal) ────────
        if et == pygame.JOYBUTTONDOWN:
            self._btn_down_at = time.monotonic()
            return None

        if et == pygame.JOYBUTTONUP:
            return self._resolve_button()

        # ── Analogue axes ─────────────────────────────────────────────────────
        if et == pygame.JOYAXISMOTION:
            return self._handle_axis(event.axis, event.value)

        # ── Hat / D-pad (fallback for devices that use hat instead of axis) ──
        if et == pygame.JOYHATMOTION:
            return self._handle_hat(event.value)

        return None

    # ── Private helpers ───────────────────────────────────────────────────────
    def _handle_key(self, key: int) -> Optional[InputEvent]:
        """Map keyboard keys to InputEvents (arrow keys + Enter/Esc)."""
        if key in (pygame.K_UP, pygame.K_w, pygame.K_k):
            return InputEvent.UP
        if key in (pygame.K_DOWN, pygame.K_s, pygame.K_j):
            return InputEvent.DOWN
        if key in (pygame.K_LEFT, pygame.K_a, pygame.K_h):
            return InputEvent.LEFT
        if key in (pygame.K_RIGHT, pygame.K_d, pygame.K_l):
            return InputEvent.RIGHT
        if key in (pygame.K_RETURN, pygame.K_KP_ENTER, pygame.K_SPACE):
            return InputEvent.FIRE
        if key in (pygame.K_ESCAPE, pygame.K_BACKSPACE):
            return InputEvent.BACK
        return None

    def _resolve_button(self) -> Optional[InputEvent]:
        """Called on button release. A long hold is BACK immediately; a short
        tap is accumulated and resolved later by poll() (see below)."""
        now = time.monotonic()
        held = now - self._btn_down_at if self._btn_down_at is not None else 0.0
        self._btn_down_at = None

        if held >= LONG_PRESS_THRESHOLD:
            self._tap_count = 0          # a hold is not part of a tap sequence
            return InputEvent.BACK

        # Short tap — count it and wait (via poll) for any follow-up taps.
        self._tap_count += 1
        self._last_release_at = now
        return None

    def poll(self) -> Optional[InputEvent]:
        """Call once per frame. Resolves an accumulated tap sequence once
        MULTI_TAP_WINDOW has elapsed with no further taps:
            1 tap → FIRE   2 taps → EJECT   3 taps → SHUTDOWN
        Four or more taps resolve to nothing (treated as an accidental mash,
        so a fumbled gesture never powers the unit off)."""
        if self._tap_count == 0:
            return None
        if time.monotonic() - self._last_release_at < MULTI_TAP_WINDOW:
            return None

        count = self._tap_count
        self._tap_count = 0
        if count == 1:
            return InputEvent.FIRE
        if count == 2:
            return InputEvent.EJECT
        if count == 3:
            return InputEvent.SHUTDOWN
        log.debug("Ignoring %d-tap burst", count)
        return None

    def _handle_axis(self, axis: int, value: float) -> Optional[InputEvent]:
        now = time.monotonic()

        # Stick returned to centre → release the lock for this axis
        if abs(value) < AXIS_RELEASE_ZONE:
            self._axis_locked[axis] = False
            return None

        # Locked (waiting for stick to return to centre)
        if self._axis_locked.get(axis, False):
            return None

        # Debounce: ignore if we fired this axis too recently
        if now - self._axis_last_time.get(axis, 0.0) < AXIS_DEBOUNCE:
            return None

        # Map to event
        result: Optional[InputEvent] = None
        if axis == 1:           # Y-axis
            if value < -AXIS_THRESHOLD:
                result = InputEvent.UP
            elif value > AXIS_THRESHOLD:
                result = InputEvent.DOWN
        elif axis == 0:         # X-axis
            if value < -AXIS_THRESHOLD:
                result = InputEvent.LEFT
            elif value > AXIS_THRESHOLD:
                result = InputEvent.RIGHT

        if result is not None:
            self._axis_locked[axis]    = True
            self._axis_last_time[axis] = now
            log.debug("Axis %d → %s (value=%.2f)", axis, result.name, value)

        return result

    def _handle_hat(self, value: tuple) -> Optional[InputEvent]:
        """Convert a hat (x, y) tuple to an InputEvent."""
        x, y = value
        if y ==  1: return InputEvent.UP
        if y == -1: return InputEvent.DOWN
        if x == -1: return InputEvent.LEFT
        if x ==  1: return InputEvent.RIGHT
        return None
