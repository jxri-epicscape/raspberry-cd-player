#!/usr/bin/env python3
"""
input_handler.py — e4you Retro Fun (TAC-2) USB joystick driver.

Physical layout
───────────────
  BTN_SOUTH (button 0)  — main action button
  BTN_EAST  (button 1)  — secondary / back button
  ABS_X / ABS_Y         — joystick axes, range -127..127, flat ≈ 15

Event mapping
─────────────
  Joystick  UP    → InputEvent.UP
  Joystick  DOWN  → InputEvent.DOWN
  Joystick  LEFT  → InputEvent.LEFT
  Joystick  RIGHT → InputEvent.RIGHT

  BTN_SOUTH short press  → InputEvent.FIRE
  BTN_SOUTH long  press  → InputEvent.BACK
  BTN_EAST  press        → InputEvent.BACK   (shortcut, no long-press needed)

Hat-motion (D-pad style) is also supported as a fallback.
"""

import logging
import time
from enum import Enum, auto
from typing import Optional

import pygame

log = logging.getLogger("input")

# ── Tuning ────────────────────────────────────────────────────────────────────
LONG_PRESS_THRESHOLD = 0.8   # seconds to trigger BACK from BTN_SOUTH
AXIS_THRESHOLD       = 0.35  # normalised, device range is -1.0..1.0
AXIS_RELEASE_ZONE    = 0.15  # below this the axis is considered centred
AXIS_DEBOUNCE        = 0.25  # minimum seconds between two events on the same axis


class InputEvent(Enum):
    UP    = auto()
    DOWN  = auto()
    LEFT  = auto()
    RIGHT = auto()
    FIRE  = auto()
    BACK  = auto()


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

        # Button 0 long-press tracking
        self._btn0_down_at: Optional[float] = None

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

        # ── Buttons ───────────────────────────────────────────────────────────
        if et == pygame.JOYBUTTONDOWN:
            if event.button == 0:
                self._btn0_down_at = time.monotonic()
            elif event.button == 1:
                # BTN_EAST fires BACK immediately on press
                return InputEvent.BACK
            return None

        if et == pygame.JOYBUTTONUP:
            if event.button == 0:
                return self._resolve_btn0()
            return None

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

    def _resolve_btn0(self) -> InputEvent:
        held = 0.0
        if self._btn0_down_at is not None:
            held = time.monotonic() - self._btn0_down_at
        self._btn0_down_at = None
        return InputEvent.BACK if held >= LONG_PRESS_THRESHOLD else InputEvent.FIRE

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
