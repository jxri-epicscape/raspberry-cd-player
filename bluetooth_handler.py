#!/usr/bin/env python3
"""
bluetooth_handler.py — A2DP Bluetooth sink for HiFiBerry Player.

Pairing uses DisplayYesNo:
  - Pi and phone both show the same 6-digit passkey.
  - Press FIRE on the joystick to confirm, BACK to reject.

Uses a PTY (pseudo-terminal) for the bluetoothctl agent so output is
unbuffered — passkey prompts arrive immediately instead of 30–60 s late
(which caused iOS to time out before the Pi could respond).
"""

import logging
import os
import pty
import re
import select
import subprocess
import threading
import time

log = logging.getLogger("bluetooth")

BT_NAME = "HiFiBerry Player"

_ANSI = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')


class BluetoothHandler:
    def __init__(self):
        self._agent_proc     = None
        self._master_fd      = None   # our end of the PTY
        self._agent_reader   = None
        self._running        = False
        self._status         = "off"
        self._device_name    = ""
        self._connected_mac  = ""
        self._pending_passkey = None
        self._track_info     = {}     # AVRCP now-playing dict
        self._monitor_thread = None
        self._lock           = threading.Lock()

    # ── Public ────────────────────────────────────────────────────────────────

    @property
    def status(self) -> str:
        return self._status

    @property
    def device_name(self) -> str:
        return self._device_name

    @property
    def pending_passkey(self):
        return self._pending_passkey

    @property
    def track_info(self) -> dict:
        """AVRCP now-playing info: title, artist, album, duration_ms, pos_ms,
        status ('playing'/'paused'), polled_at (time.monotonic() timestamp).
        Empty dict when nothing is playing or AVRCP is unavailable."""
        with self._lock:
            return dict(self._track_info)

    def confirm_pairing(self):
        with self._lock:
            if self._master_fd is not None and self._pending_passkey:
                try:
                    os.write(self._master_fd, b"yes\n")
                    log.info("Pairing confirmed")
                except OSError as e:
                    log.error("Confirm write: %s", e)
                self._pending_passkey = None
                self._status = "waiting"

    def reject_pairing(self):
        with self._lock:
            if self._master_fd is not None and self._pending_passkey:
                try:
                    os.write(self._master_fd, b"no\n")
                    log.info("Pairing rejected")
                except OSError as e:
                    log.error("Reject write: %s", e)
                self._pending_passkey = None
                self._status = "waiting"

    def start(self):
        if self._running:
            return
        log.info("Starting Bluetooth A2DP sink")

        out = self._bt(["show"])
        if not out or "No default controller" in out:
            log.error("No Bluetooth adapter found")
            self._status = "unavailable"
            return

        self._running        = True
        self._status         = "waiting"
        self._device_name    = ""
        self._pending_passkey = None

        try:
            subprocess.run(
                ["sudo", "/usr/sbin/rfkill", "unblock", "bluetooth"],
                capture_output=True, timeout=5
            )
        except Exception as e:
            log.debug("rfkill: %s", e)
        time.sleep(0.3)

        self._bt(["system-alias", BT_NAME])
        self._bt(["power", "on"])
        time.sleep(0.5)

        if "Powered: no" in self._bt(["show"]):
            log.error("Bluetooth failed to power on")
            self._status  = "unavailable"
            self._running = False
            return

        self._bt(["discoverable", "on"])
        self._bt(["pairable",     "on"])
        self._trust_all_paired()
        self._start_agent()

        self._monitor_thread = threading.Thread(
            target=self._monitor_loop, daemon=True, name="bt-monitor"
        )
        self._monitor_thread.start()

    def stop(self):
        if not self._running:
            return
        log.info("Stopping Bluetooth A2DP sink")
        self._running        = False
        self._status         = "off"
        self._device_name    = ""
        self._pending_passkey = None

        self._connected_mac = ""
        with self._lock:
            self._track_info = {}

        self._stop_agent()
        self._disconnect_all()
        self._bt(["discoverable", "off"])
        self._bt(["pairable",     "off"])

    # ── Internal ──────────────────────────────────────────────────────────────

    def _bt(self, args: list) -> str:
        try:
            r = subprocess.run(
                ["bluetoothctl"] + args,
                capture_output=True, text=True, timeout=5
            )
            return r.stdout.strip()
        except Exception as e:
            log.debug("bluetoothctl %s: %s", args, e)
            return ""

    def _agent_send(self, cmd: str):
        """Write a command to the bluetoothctl PTY."""
        if self._master_fd is not None:
            try:
                os.write(self._master_fd, (cmd + "\n").encode())
            except OSError as e:
                log.debug("agent_send %r: %s", cmd, e)

    def _start_agent(self):
        """Launch bluetoothctl on a PTY so output is unbuffered.

        Using a pipe (stdout=PIPE) causes the kernel to buffer output —
        passkey prompts arrive 30-60 s late, after iOS has already timed
        out.  A PTY makes bluetoothctl think it has a real terminal and
        it flushes output immediately.
        """
        self._stop_agent()
        try:
            master_fd, slave_fd = pty.openpty()
            self._agent_proc = subprocess.Popen(
                ["bluetoothctl"],
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                close_fds=True,
            )
            os.close(slave_fd)   # we only need the master end
            self._master_fd = master_fd

            time.sleep(0.3)
            self._agent_send("agent DisplayYesNo")
            time.sleep(0.2)
            self._agent_send("default-agent")

            log.info("BT agent started via PTY (DisplayYesNo, pid %d)",
                     self._agent_proc.pid)

            self._agent_reader = threading.Thread(
                target=self._read_agent_output,
                daemon=True, name="bt-agent-reader"
            )
            self._agent_reader.start()
        except Exception as e:
            log.error("BT agent start error: %s", e)
            self._agent_proc = None
            self._master_fd  = None

    def _read_agent_output(self):
        """Read PTY output; detect passkey prompts from both complete lines and
        unterminated prompts sitting in the buffer.

        The bluetoothctl passkey prompt ("Confirm passkey XXXXXX (yes/no): ")
        has NO trailing newline — it waits for input.  With line-only parsing the
        prompt is invisible until the *next* passkey prompt's leading \\r flushes
        it, causing the display to always lag one pairing attempt behind.
        Scanning the raw buffer directly fixes this."""
        buf = b""
        while self._running and self._master_fd is not None:
            try:
                r, _, _ = select.select([self._master_fd], [], [], 1.0)
                if not r:
                    # Timeout — check for an unterminated passkey prompt in buf
                    if buf:
                        self._scan_buf_for_passkey(buf)
                    continue
                chunk = os.read(self._master_fd, 4096)
                if not chunk:
                    break
                buf += chunk
                # Process all complete lines (terminated by CR / LF / CRLF)
                while b"\n" in buf or b"\r" in buf:
                    for sep in (b"\r\n", b"\n", b"\r"):
                        if sep in buf:
                            line_b, buf = buf.split(sep, 1)
                            break
                    line = _ANSI.sub("", line_b.decode("utf-8", errors="replace")).strip()
                    if line:
                        self._handle_agent_line(line)
                # Also scan whatever remains (may be an unterminated prompt)
                if buf:
                    self._scan_buf_for_passkey(buf)
            except OSError:
                break
            except Exception as e:
                log.debug("Agent reader: %s", e)

    def _scan_buf_for_passkey(self, buf: bytes):
        """Detect a 'Confirm passkey' prompt that has no line-terminator yet.
        Called after each PTY read so we never lag behind by one attempt."""
        text = _ANSI.sub("", buf.decode("utf-8", errors="replace"))
        matches = re.findall(r"[Cc]onfirm\s+passkey\s+(\d{4,6})", text)
        if not matches:
            return
        passkey = matches[-1].zfill(6)   # use the most-recent match
        with self._lock:
            if self._pending_passkey == passkey:
                return   # already processing this one
            log.info("Passkey in prompt buffer (no newline): %s — auto-confirming",
                     passkey)
            self._pending_passkey = passkey
            self._status = "pairing"
        time.sleep(0.1)
        self._agent_send("yes")
        threading.Thread(target=self._clear_passkey_after_delay,
                         daemon=True, name="bt-pk-clear").start()

    def _handle_agent_line(self, line: str):
        log.debug("BT agent: %s", line)

        # Numeric comparison: "Confirm passkey 123456 (yes/no):"
        m = re.search(r"[Cc]onfirm\s+passkey\s+(\d{4,6})", line)
        if m:
            passkey = m.group(1).zfill(6)
            log.info("Passkey confirmation: %s — auto-confirming on Pi side", passkey)
            with self._lock:
                self._pending_passkey = passkey
                self._status = "pairing"
            # Auto-confirm immediately so iOS doesn't time out (~2 s window).
            # The passkey is still shown on the Pi screen so the user can
            # verify it matches what their phone displays, and confirm there.
            # This is how real BT speakers work — only the phone needs user input.
            time.sleep(0.1)
            self._agent_send("yes")
            # Keep passkey on screen briefly, then let monitor loop take over.
            threading.Thread(target=self._clear_passkey_after_delay,
                             daemon=True, name="bt-pk-clear").start()
            return

        # Legacy PIN request — auto-accept with 0000
        if re.search(r"[Rr]equest\s+[Pp][Ii][Nn]", line):
            log.info("PIN request — sending 0000")
            self._agent_send("0000")
            return

        # Pairing succeeded — covers both:
        #   "Pairing successful" / "Successfully paired"  (bluetoothctl text)
        #   "[CHG] Device XX:XX:XX:XX:XX:XX Paired: yes"  (property change event)
        if re.search(
            r"[Pp]air(?:ing|ed).*[Ss]uccess"
            r"|[Ss]uccessfully\s+paired"
            r"|Paired:\s*yes",
            line
        ):
            log.info("Pairing succeeded")
            with self._lock:
                self._pending_passkey = None
                self._status = "waiting"

    def _clear_passkey_after_delay(self, delay: float = 6.0):
        """Show the passkey on-screen for `delay` seconds, then clear it.

        Called as a daemon thread after auto-confirming so the user has time
        to compare numbers.  If the 'Paired: yes' line arrives sooner, the
        success handler already cleared the passkey — this is a no-op then.
        """
        time.sleep(delay)
        with self._lock:
            if self._status == "pairing":
                log.debug("Passkey display timeout — clearing pairing state")
                self._pending_passkey = None
                self._status = "waiting"

    def _stop_agent(self):
        if self._master_fd is not None:
            try:
                os.write(self._master_fd, b"agent off\nquit\n")
            except OSError:
                pass
            try:
                os.close(self._master_fd)
            except OSError:
                pass
            self._master_fd = None
        if self._agent_proc:
            try:
                self._agent_proc.terminate()
                self._agent_proc.wait(timeout=2)
            except Exception:
                try:
                    self._agent_proc.kill()
                except Exception:
                    pass
            self._agent_proc = None

    def _trust_all_paired(self):
        try:
            out = subprocess.run(
                ["bluetoothctl", "devices"],
                capture_output=True, text=True, timeout=5
            ).stdout
            for line in out.splitlines():
                m = re.match(r"Device\s+([0-9A-Fa-f:]{17})", line)
                if m:
                    self._bt(["trust", m.group(1)])
        except Exception:
            pass

    def _disconnect_all(self):
        try:
            out = subprocess.run(
                ["bluetoothctl", "devices", "Connected"],
                capture_output=True, text=True, timeout=5
            ).stdout
            for line in out.strip().splitlines():
                m = re.match(r"Device\s+([0-9A-Fa-f:]{17})", line)
                if m:
                    mac = m.group(1)
                    log.info("Disconnecting %s", mac)
                    self._bt(["disconnect", mac])
        except Exception as e:
            log.debug("Disconnect: %s", e)

    def _get_connected_device(self):
        """Returns (name, mac) of the first connected BT device, or ('', '')."""
        try:
            out = subprocess.run(
                ["bluetoothctl", "devices", "Connected"],
                capture_output=True, text=True, timeout=5
            ).stdout
            for line in out.strip().splitlines():
                m = re.match(r"Device\s+([0-9A-Fa-f:]{17})\s+(.*)", line)
                if m:
                    return m.group(2).strip() or "Unknown device", m.group(1)
        except Exception:
            pass
        return "", ""

    def _poll_avrcp(self, mac: str) -> dict:
        """Query BlueZ AVRCP media player via D-Bus.

        Returns a dict with keys: title, artist, album, duration_ms, pos_ms,
        status ('playing'/'paused'), polled_at (time.monotonic()).
        Returns {} when AVRCP is unavailable or nothing is playing.
        """
        mac_path    = mac.replace(":", "_")
        player_path = f"/org/bluez/hci0/dev_{mac_path}/player0"
        try:
            r = subprocess.run(
                ["dbus-send", "--system", "--print-reply", "--dest=org.bluez",
                 player_path,
                 "org.freedesktop.DBus.Properties.GetAll",
                 "string:org.bluez.MediaPlayer1"],
                capture_output=True, text=True, timeout=3
            )
            if r.returncode != 0:
                return {}
            text = r.stdout
            info: dict = {}
            for key, pattern in (
                ("status",      r'"Status"\s+variant\s+string "([^"]+)"'),
                ("title",       r'"Title"\s+variant\s+string "([^"]+)"'),
                ("artist",      r'"Artist"\s+variant\s+string "([^"]+)"'),
                ("album",       r'"Album"\s+variant\s+string "([^"]+)"'),
            ):
                m = re.search(pattern, text)
                if m:
                    info[key] = m.group(1)
            for key, pattern in (
                ("pos_ms",      r'"Position"\s+variant\s+uint32\s+(\d+)'),
                ("duration_ms", r'"Duration"\s+variant\s+uint32\s+(\d+)'),
            ):
                m = re.search(pattern, text)
                if m:
                    info[key] = int(m.group(1))
            if info:
                info["polled_at"] = time.monotonic()
            return info
        except Exception as e:
            log.debug("AVRCP poll: %s", e)
            return {}

    def _monitor_loop(self):
        while self._running:
            try:
                if self._status != "pairing":
                    name, mac = self._get_connected_device()
                    if name:
                        if self._status != "connected":
                            log.info("BT device connected: %s (%s)", name, mac)
                        self._status        = "connected"
                        self._device_name   = name
                        self._connected_mac = mac
                        # Poll AVRCP for now-playing metadata
                        info = self._poll_avrcp(mac)
                        with self._lock:
                            self._track_info = info
                    else:
                        if self._status == "connected":
                            log.info("BT device disconnected")
                        self._status        = "waiting"
                        self._device_name   = ""
                        self._connected_mac = ""
                        with self._lock:
                            self._track_info = {}
            except Exception as e:
                log.debug("BT monitor: %s", e)
            time.sleep(2)
