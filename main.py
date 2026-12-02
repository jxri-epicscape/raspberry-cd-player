#!/usr/bin/env python3
"""
main.py - Core state machine for the HiFiBerry Music Player
"""

import re
import sys
import time
import threading
import logging
import logging.handlers
import os

CD_VAULT = os.path.expanduser("~/cd_vault")
VAULT_AUDIO_EXTS = {".flac", ".wav", ".mp3", ".ogg", ".m4a"}
LOG_FILE = os.path.expanduser("~/musicplayer.log")

import pygame

from player import Player
from ui import UI
from metadata_manager import MetadataManager
from production_info import ProductionInfo
from stats_manager import StatsManager
from cd_handler import CDHandler
from input_handler import InputHandler, InputEvent
from library_manager import LibraryManager
from bluetooth_handler import BluetoothHandler
import web_ui

# ── Logging ──────────────────────────────────────────────────────────────────
_fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
_file_handler = logging.handlers.RotatingFileHandler(
    LOG_FILE, maxBytes=2 * 1024 * 1024, backupCount=3
)
_file_handler.setFormatter(_fmt)
_stream_handler = logging.StreamHandler(sys.stdout)
_stream_handler.setFormatter(_fmt)

logging.basicConfig(level=logging.INFO, handlers=[_stream_handler, _file_handler])
log = logging.getLogger("main")

def _log_unhandled(exc_type, exc_value, exc_tb):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_tb)
        return
    log.critical("Unhandled exception", exc_info=(exc_type, exc_value, exc_tb))

def _log_thread_exception(args):
    log.critical("Unhandled exception in thread %s", args.thread.name,
                 exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

sys.excepthook = _log_unhandled
threading.excepthook = _log_thread_exception

# ── States ────────────────────────────────────────────────────────────────────
class State:
    MAIN_MENU        = "main_menu"
    LIBRARY_BROWSE   = "library_browse"
    CD_LOADING       = "cd_loading"
    PLAYBACK         = "playback"
    WRAPPED_SUMMARY  = "wrapped_summary"
    BLUETOOTH        = "bluetooth"
    POWER_MENU       = "power_menu"


class MusicPlayer:
    def __init__(self):
        pygame.init()
        pygame.display.set_caption("HiFiBerry Player")

        self.player   = Player()
        self.player.set_volume(45)   # sensible default at startup
        self.ui       = UI()
        self.metadata = MetadataManager()
        self.prod_info = ProductionInfo()
        self.stats    = StatsManager()
        self.cd       = CDHandler()
        self.library  = LibraryManager()
        self.input    = InputHandler()
        self.bt       = BluetoothHandler()

        self.state          = State.MAIN_MENU
        self.prev_state     = None
        self.album_info     = {}
        self.tracklist      = []
        self.current_track  = 0
        self.paused         = False
        self.source         = None

        self.main_menu_items = ["Play CD", "Eject CD", "Library", "Bluetooth Play", "Music Wrapped", "Power…"]
        self.main_menu_sel   = 0
        self.power_menu_items = ["Restart", "Shut Down", "Cancel"]
        self.power_menu_sel   = 0
        self.library_albums  = []
        self.library_sel     = 0
        self._bt_pair_sel    = 0   # 0=Confirm  1=Reject  (passkey screen selection)
        self._bt_volume      = 80  # ALSA hardware volume % used in BT mode

        self._running        = True
        self._shutdown_at    = None   # monotonic deadline once a shutdown is armed
        self._last_play_time = 0
        self._last_chapter_check = 0
        self._disc_id_str    = None   # stored so hot-reload can re-fetch
        self._override_mtime = 0      # mtime of disc_overrides.json at last load

        # Progress bar state
        self._playback_pos   = 0.0
        self._playback_dur   = 0.0
        self._chapter_times  = []   # CDDA: absolute start time of each chapter
        self._dur_track      = -1   # track index for which duration was last cached

        self._cd_monitor = threading.Thread(target=self._monitor_cd, daemon=True)
        self._cd_monitor.start()

        # Standalone landscape web player view (its own display, not a mirror)
        web_ui.start(self)

    def _monitor_cd(self):
        was_present = False
        last_keepalive = 0.0
        while self._running:
            # Keep-alive: the Apple SuperDrive silently auto-ejects the disc once
            # it has been idle for ~30–60 s (MPV prefetches far ahead, so the
            # drive goes idle mid-album). Re-sending the vendor wake command
            # periodically keeps it awake. wake() is a no-op for other drives and
            # is idempotent, so this is safe to call unconditionally.
            if self.state == State.PLAYBACK and self.source in ("cd", "data_cd"):
                now = time.monotonic()
                if now - last_keepalive >= 20.0:
                    last_keepalive = now
                    self.cd.wake(quiet=True)
            else:
                last_keepalive = 0.0

            present = self.cd.is_disc_present()
            if present and not was_present:
                if self.state == State.BLUETOOTH:
                    log.info("CD inserted – ignored (Bluetooth mode active)")
                else:
                    log.info("CD inserted – triggering load")
                    self._schedule(self._load_cd)
                was_present = True
            elif not present and was_present:
                if self.state != State.CD_LOADING:
                    log.info("CD removed")
                    if self.state == State.PLAYBACK and self.source in ("cd", "data_cd", "vault"):
                        self.player.stop()
                        if self.source == "data_cd":
                            self.cd.unmount()
                        self.state = State.MAIN_MENU
                    was_present = False
            was_present = present
            time.sleep(2)

    def _schedule(self, fn, *args):
        ev = pygame.event.Event(pygame.USEREVENT, {"fn": fn, "args": args})
        pygame.event.post(ev)

    def _load_cd(self):
        self.state = State.CD_LOADING
        self.ui.show_loading("Reading CD…")

        # Release any disc MPV still holds (it keeps the raw device open across
        # musicplayer restarts). Otherwise cd-discid / blkid / mount contend
        # with MPV for the drive and time out — the "stuck on Reading CD" jam.
        self.player.stop()

        # Set drive speed so disc is ready before any detection
        self.cd.set_speed()

        # Try data disc first (blkid check) — fallback is tried again below
        # in case blkid requires root and silently fails.
        if self.cd.is_data_disc():
            data_files = self.cd.get_data_files()
            if data_files:
                self._load_data_cd(data_files)
                return
            self.ui.show_message("Data disc – no audio files found", duration=3)
            self.state = State.MAIN_MENU
            return

        tracks = self.cd.get_tracks()

        if not tracks:
            # blkid may have failed (permission) — try mounting as data disc anyway
            log.info("No audio tracks — attempting data-disc fallback")
            data_files = self.cd.get_data_files()
            if data_files:
                self._load_data_cd(data_files)
                return
            log.warning("No tracks found on CD")
            self.ui.show_message("Read error or empty CD", duration=3)
            self.state = State.MAIN_MENU
            return

        disc_id = self.cd.get_disc_id()
        self._disc_id_str = disc_id

        # Write cddb_id + vault_key to temp files for meta_editor
        toc       = self.cd.parse_toc(disc_id) if disc_id else None
        vault_key = toc["mb_disc_id"] if toc else ((disc_id or "").split()[0])
        try:
            cddb_id = (disc_id or "").split()[0] if disc_id else ""
            with open("/tmp/musicplayer_current_disc", "w") as _f:
                _f.write(cddb_id)
            with open("/tmp/musicplayer_vault_key", "w") as _f:
                _f.write(vault_key)
        except Exception:
            pass

        # ── Vault check: play ripped copy if available ─────────────────────
        if vault_key:
            vault_dir = os.path.join(CD_VAULT, vault_key)
            if os.path.isdir(vault_dir):
                vault_files = sorted(
                    os.path.join(vault_dir, fn)
                    for fn in os.listdir(vault_dir)
                    if os.path.splitext(fn)[1].lower() in VAULT_AUDIO_EXTS
                )
                if vault_files:
                    log.info("Vault hit for %s — playing ripped copy", vault_key)
                    self.ui.show_loading("Loading from vault…")
                    meta = self.metadata.fetch_cd_metadata(disc_id, tracks)
                    meta_tracks = meta.get("tracks", [])
                    tracklist = []
                    for i, path in enumerate(vault_files):
                        mt = meta_tracks[i] if i < len(meta_tracks) else {}
                        d  = mt.get("duration", 0)
                        if isinstance(d, (int, float)):
                            d = f"{int(d // 60):02d}:{int(d % 60):02d}"
                        tracklist.append({
                            "num":      i + 1,
                            "title":    mt.get("title", f"Track {i+1:02d}"),
                            "duration": d,
                            "path":     path,
                        })
                    self.album_info    = {**meta, "tracks": tracklist}
                    self.tracklist     = tracklist
                    self.source        = "vault"
                    self.current_track = 0
                    self._start_playback()
                    return

        meta    = self.metadata.fetch_cd_metadata(disc_id, tracks)
        try:
            self._override_mtime = os.path.getmtime(
                "/opt/musicplayer/disc_overrides.json")
        except OSError:
            self._override_mtime = 0

        self.album_info = meta
        self.tracklist  = meta.get("tracks", tracks)

        # Normalise durations to MM:SS strings
        for t in self.tracklist:
            d = t.get("duration", 0)
            if isinstance(d, (int, float)):
                t["duration"] = f"{int(d // 60):02d}:{int(d % 60):02d}"
            else:
                t["duration"] = str(d)

        self.source        = "cd"
        self.current_track = 0
        self._start_playback()

    def _load_data_cd(self, files: list):
        """Load an MP3/data disc — read ID3 tags, fetch art, start playback."""
        self.ui.show_loading("Reading MP3 disc…")
        try:
            from mutagen import File as MutagenFile
            use_tags = True
        except ImportError:
            use_tags = False

        tracklist = []
        disc_artist = disc_album = disc_year = ""

        for i, path in enumerate(files):
            title = artist = album = year = ""
            if use_tags:
                try:
                    audio = MutagenFile(path, easy=True)
                    if audio:
                        title  = (audio.get("title")  or [""])[0]
                        artist = (audio.get("artist") or [""])[0]
                        album  = (audio.get("album")  or [""])[0]
                        year   = str((audio.get("date") or [""])[0])[:4]
                        if not disc_artist and artist:
                            disc_artist = artist
                        if not disc_album and album:
                            disc_album  = album
                        if not disc_year and year:
                            disc_year   = year
                except Exception:
                    pass
            if not title:
                # Fall back to filename, strip leading track number
                name  = os.path.splitext(os.path.basename(path))[0]
                m     = re.match(r"^\d+[\s.\-_]+(.+)$", name)
                title = m.group(1).strip() if m else name
            tracklist.append({"num": i + 1, "title": title, "path": path, "duration": ""})

        # Infer album from mount-point / disc label if tags gave nothing
        if not disc_album:
            disc_album = os.path.basename(files[0].rsplit("/", 2)[0]) if files else "MP3 Disc"
        if not disc_artist:
            disc_artist = "Unknown Artist"

        log.info("MP3 disc: %s – %s (%d tracks)", disc_artist, disc_album, len(tracklist))

        # Fetch cover art via normal metadata pipeline
        meta = self.metadata.fetch_album_metadata(disc_artist, disc_album, disc_year or None)

        self.album_info = {
            "artist":   disc_artist,
            "album":    disc_album,
            "year":     disc_year,
            "art_path": meta.get("art_path"),
            "tracks":   tracklist,
        }
        self.tracklist     = tracklist
        self.source        = "data_cd"   # file-path playback from physical disc
        self.current_track = 0
        self._start_playback()

    def _load_library_album(self, album):
        self.ui.show_loading(f"Loading {album.get('title', '?')}…")
        local_tracks = album.get("tracks", [])
        meta = self.metadata.fetch_album_metadata(
            album.get("artist", ""), album.get("title", ""), album.get("year")
        )
        # MusicBrainz tracks have no file paths — always use the local tracks
        # which come from the library scanner and contain the actual file paths.
        meta["tracks"] = local_tracks
        # Local cover.jpg always wins — the user placed it intentionally.
        # Fall back to MusicBrainz art only when no local file exists.
        meta["art_path"] = album.get("art_path") or meta.get("art_path")
        self.album_info    = meta
        self.tracklist     = local_tracks
        self.source        = "library"
        self.current_track = 0
        self._start_playback()

    def _reset_progress(self):
        """Clear cached progress state when switching to a new source/album."""
        self._playback_pos  = 0.0
        self._playback_dur  = 0.0
        self._chapter_times = []
        self._dur_track     = -1

    def _start_playback(self):
        self._reset_progress()
        self.state  = State.PLAYBACK
        self.paused = False
        self._play_track(self.current_track)
        # Background prefetch of production credits (non-blocking)
        recording_mbids = [t.get("mbid", "") for t in self.tracklist]
        release_mbid    = self.album_info.get("release_mbid", "")
        if any(recording_mbids) or release_mbid:
            self.prod_info.prefetch(recording_mbids, release_mbid)

    def _play_track(self, idx: int):
        if not self.tracklist:
            return
        idx = max(0, min(idx, len(self.tracklist) - 1))
        self.current_track = idx
        track = self.tracklist[idx]

        uri = f"cdda://{idx + 1}" if self.source == "cd" else track.get("path", "")

        self._last_play_time = time.monotonic()
        self._playback_pos   = 0.0
        self._dur_track      = -1   # force duration re-fetch for new track
        self.player.play(uri)
        self.paused = False
        self.stats.log_play(
            artist=self.album_info.get("artist", "Unknown"),
            title=track.get("title", f"Track {idx + 1}"),
            album=self.album_info.get("album", "Unknown"),
        )
        log.info("Playing track %d: %s", idx + 1, track.get("title"))

    def _web_cmd(self, action: str, index: int = -1):
        """Control command from the web UI (web_ui.py), run in the main thread
        via a posted USEREVENT. Reuses the same semantics as the joystick."""
        try:
            # Global commands — work from any screen
            if action == "play_cd":
                if self.state != State.PLAYBACK and self.cd.is_disc_present():
                    self._load_cd()
                return
            if action == "eject":
                self._eject_cd()
                return
            if action == "power":
                self._arm_shutdown()
                return
            # Playback-only commands
            if self.state != State.PLAYBACK:
                return
            if action == "track" and 0 <= index < len(self.tracklist):
                self._play_track(index)
            elif action == "play_pause":
                self._handle_input(InputEvent.FIRE)
            elif action == "next":
                self._handle_input(InputEvent.DOWN)
            elif action == "prev":
                self._handle_input(InputEvent.UP)
            elif action == "stop":
                self._handle_input(InputEvent.BACK)   # stop playback, leave screen
        except Exception as e:
            log.error("web cmd %s failed: %s", action, e)

    def _handle_input(self, event: InputEvent):
        # ── Shutdown is armed: ANY input aborts it (blind safety net) ─────────
        if self._shutdown_at is not None:
            self._shutdown_at = None
            self.ui.show_message("Shutdown cancelled", duration=2)
            log.info("Shutdown aborted by user input")
            return

        # ── Global gestures — work from any screen ────────────────────────────
        if event == InputEvent.EJECT:
            self._eject_cd()
            return
        if event == InputEvent.SHUTDOWN:
            self._arm_shutdown()
            return

        s = self.state

        # ── Main menu ─────────────────────────────────────────────────────────
        if s == State.MAIN_MENU:
            if event == InputEvent.UP:
                self.main_menu_sel = (self.main_menu_sel - 1) % len(self.main_menu_items)
            elif event == InputEvent.DOWN:
                self.main_menu_sel = (self.main_menu_sel + 1) % len(self.main_menu_items)
            elif event == InputEvent.FIRE:
                self._main_menu_select()
            elif event == InputEvent.BACK:
                pass   # nothing to go back to from main menu

        # ── Library browser ───────────────────────────────────────────────────
        elif s == State.LIBRARY_BROWSE:
            if event == InputEvent.UP:
                self.library_sel = max(0, self.library_sel - 1)
            elif event == InputEvent.DOWN:
                self.library_sel = min(len(self.library_albums) - 1, self.library_sel + 1)
            elif event == InputEvent.FIRE:
                if self.library_albums:
                    self._load_library_album(self.library_albums[self.library_sel])
            elif event == InputEvent.BACK:
                self.state = State.MAIN_MENU

        # ── Playback ──────────────────────────────────────────────────────────
        elif s == State.PLAYBACK:
            if event == InputEvent.FIRE:
                # Toggle pause / resume
                self.paused = not self.paused
                if self.paused:
                    self.player.pause()
                else:
                    self.player.resume()

            elif event == InputEvent.UP:
                self._play_track(self.current_track - 1)

            elif event == InputEvent.DOWN:
                self._play_track(self.current_track + 1)

            elif event == InputEvent.LEFT:
                self.player.volume_down()
                vol = self.player.get_volume()
                self.ui.show_message(f"Volume  {vol}%", duration=1.5)

            elif event == InputEvent.RIGHT:
                self.player.volume_up()
                vol = self.player.get_volume()
                self.ui.show_message(f"Volume  {vol}%", duration=1.5)

            elif event == InputEvent.BACK:
                self.player.stop()
                self.state = self.prev_state or State.MAIN_MENU

        # ── Wrapped summary ───────────────────────────────────────────────────
        elif s == State.WRAPPED_SUMMARY:
            if event in (InputEvent.BACK, InputEvent.FIRE):
                self.state = State.MAIN_MENU

        # ── Power submenu (Restart / Shut Down / Cancel) ──────────────────────
        elif s == State.POWER_MENU:
            if event == InputEvent.UP:
                self.power_menu_sel = (self.power_menu_sel - 1) % len(self.power_menu_items)
            elif event == InputEvent.DOWN:
                self.power_menu_sel = (self.power_menu_sel + 1) % len(self.power_menu_items)
            elif event == InputEvent.FIRE:
                self._power_menu_select()
            elif event == InputEvent.BACK:
                self.state = State.MAIN_MENU

        # ── Bluetooth ─────────────────────────────────────────────────────────
        elif s == State.BLUETOOTH:
            if self.bt.pending_passkey:
                pass   # Pi auto-confirmed; user just confirms on phone, no input needed
            else:
                if event == InputEvent.LEFT:
                    self._bt_volume = max(0, self._bt_volume - 5)
                    self.player.set_alsa_volume(self._bt_volume)
                    self.ui.show_message(f"Volume  {self._bt_volume}%", duration=1.5)
                elif event == InputEvent.RIGHT:
                    self._bt_volume = min(100, self._bt_volume + 5)
                    self.player.set_alsa_volume(self._bt_volume)
                    self.ui.show_message(f"Volume  {self._bt_volume}%", duration=1.5)
                elif event in (InputEvent.BACK, InputEvent.FIRE):
                    self.bt.stop()
                    self.player._bt_mode = False
                    self.player.restore_alsa_volume()   # back to 0 dB for MPV
                    self.state = State.MAIN_MENU
                    self.ui.show_message("Bluetooth stopped", duration=2.0)

    def _main_menu_select(self):
        item = self.main_menu_items[self.main_menu_sel]
        if item == "Play CD":
            if self.cd.is_disc_present():
                self._load_cd()
            else:
                self.ui.show_message("No CD detected", duration=2)
        elif item == "Eject CD":
            self._eject_cd()
        elif item == "Library":
            self.library_albums = self.library.get_albums()
            self.library_sel    = 0
            self.prev_state     = State.MAIN_MENU
            self.state          = State.LIBRARY_BROWSE
        elif item == "Bluetooth Play":
            # Stop any active playback before handing audio to Bluetooth
            if self.state == State.PLAYBACK:
                self.player.stop()
            self.state = State.BLUETOOTH
            self.bt.start()
            self.player._bt_mode = True
            self.player.set_alsa_volume(self._bt_volume)
        elif item == "Music Wrapped":
            self.state = State.WRAPPED_SUMMARY
        elif item == "Power…":
            self.power_menu_sel = 0
            self.state = State.POWER_MENU

    def _power_menu_select(self):
        item = self.power_menu_items[self.power_menu_sel]
        if item == "Restart":
            self._restart_player()
        elif item == "Shut Down":
            self._do_poweroff()
        else:   # Cancel
            self.state = State.MAIN_MENU

    def _restart_player(self):
        log.info("Restarting player…")
        self.player.stop()
        self.bt.stop()
        self.ui.show_loading("Restarting…")
        pygame.display.flip()
        time.sleep(1.0)
        self.player.quit()
        pygame.quit()
        sys.exit(1)   # non-zero → systemd Restart=always kicks in

    def _eject_cd(self):
        """Release the drive from MPV and physically eject the disc.
        This is the way to get a scratched/unreadable disc out — while MPV
        holds the disc it locks the drive door and the physical button is dead."""
        self.ui.show_loading("Ejecting…")
        pygame.display.flip()
        self.player.stop()          # unload disc so the drive door unlocks
        if self.source == "data_cd":
            self.cd.unmount()
        self.source = None
        ok = self.cd.eject()
        self.ui.show_message("Disc ejected" if ok else "Eject failed", duration=2)
        self.state = State.MAIN_MENU

    # Grace period before the 3-tap gesture actually powers the unit off, so an
    # accidental triple-tap on the headless box can be aborted with one more tap.
    SHUTDOWN_GRACE = 4.0

    def _arm_shutdown(self):
        """3-tap gesture: don't power off instantly — give a short window during
        which any further input cancels it. _check_shutdown() fires the poweroff
        when the window elapses untouched."""
        self._shutdown_at = time.monotonic() + self.SHUTDOWN_GRACE
        self.ui.show_message("Shutting down — tap to cancel",
                             duration=self.SHUTDOWN_GRACE)
        log.info("Shutdown armed (%.0fs grace)", self.SHUTDOWN_GRACE)

    def _check_shutdown(self):
        if self._shutdown_at is None:
            return
        if time.monotonic() >= self._shutdown_at:
            self._shutdown_at = None
            self._do_poweroff()

    def _do_poweroff(self):
        import subprocess
        try:
            self.player.stop()
        except Exception:
            pass
        try:
            self.bt.stop()
        except Exception:
            pass
        self.ui.show_loading("Shutting down…")
        pygame.display.flip()
        # Ask PID 1 (systemd) to power off. `systemctl poweroff` hands the job
        # to init, which is OUTSIDE our service cgroup — so it survives even as
        # our process exits. A bare `shutdown` child would be cgroup-killed the
        # instant we quit (that's why the Pi used to stay on). --no-block returns
        # as soon as the job is queued; we WAIT for that so it's guaranteed
        # registered before we stop the loop.
        try:
            subprocess.run(["sudo", "systemctl", "poweroff", "--no-block"], timeout=15)
        except Exception as e:
            log.error("Poweroff request failed: %s", e)
        self._running = False   # let run() exit cleanly; PID 1 takes it from here

    def _check_track_end(self):
        if self.state != State.PLAYBACK:
            return
        if self.paused:
            return
        if time.monotonic() - self._last_play_time < 3.0:
            return

        # For CD: poll MPV chapter to detect auto-advance between tracks.
        # Only poll every 2 seconds to avoid flooding the IPC socket.
        if self.source == "cd":
            now = time.monotonic()
            if now - self._last_chapter_check >= 2.0:
                self._last_chapter_check = now
                chap = self.player.get_current_chapter()
                if chap >= 0 and chap != self.current_track:
                    # MPV has moved to the next chapter (next track)
                    self.current_track = chap
                    if 0 <= chap < len(self.tracklist):
                        track = self.tracklist[chap]
                        self.stats.log_play(
                            artist=self.album_info.get("artist", "Unknown"),
                            title=track.get("title", f"Track {chap + 1}"),
                            album=self.album_info.get("album", "Unknown"),
                        )
                        log.info("CD auto-advanced to track %d: %s",
                                 chap + 1, track.get("title"))
                    self._last_play_time = now

        # File finished when MPV goes idle
        if self.player.is_idle():
            if self.source in ("library", "data_cd", "vault"):
                # Auto-advance to next track; end album when all done
                next_idx = self.current_track + 1
                if next_idx < len(self.tracklist):
                    log.info("Auto-advancing to track %d", next_idx + 1)
                    self._play_track(next_idx)
                    return
                log.info("Album finished")
                if self.source == "data_cd":
                    self.cd.unmount()
            else:
                log.info("Album finished")
            self.player.stop()
            self.state = self.prev_state or State.MAIN_MENU

    def _check_override_change(self):
        """Hot-reload metadata if disc_overrides.json was saved while playing."""
        if self.state != State.PLAYBACK or self.source != "cd":
            return
        if not self._disc_id_str:
            return
        try:
            mtime = os.path.getmtime("/opt/musicplayer/disc_overrides.json")
        except OSError:
            return
        if mtime <= self._override_mtime:
            return
        # File changed — reload
        self._override_mtime = mtime
        log.info("disc_overrides.json changed — reloading metadata")
        raw_tracks = self.tracklist  # keep current tracklist as fallback
        meta = self.metadata.fetch_cd_metadata(self._disc_id_str, raw_tracks)
        self.album_info = meta
        self.tracklist  = meta.get("tracks") or raw_tracks
        self.ui._art_cache.clear()   # flush cached artwork surface

    def run(self):
        clock = pygame.time.Clock()
        while self._running:
            for ev in pygame.event.get():
                if ev.type == pygame.QUIT:
                    self._running = False
                elif ev.type == pygame.USEREVENT and hasattr(ev, "fn"):
                    try:
                        ev.fn(*ev.args)
                    except Exception as exc:
                        log.exception("Scheduled call failed: %s", exc)
                else:
                    inp = self.input.process(ev)
                    if inp:
                        self._handle_input(inp)

            # Resolve deferred tap-gestures (1=FIRE, 2=EJECT, 3=SHUTDOWN)
            inp = self.input.poll()
            if inp:
                self._handle_input(inp)

            self._check_shutdown()
            self._check_track_end()
            self._check_override_change()

            s = self.state
            if s == State.MAIN_MENU:
                self.ui.draw_main_menu(self.main_menu_items, self.main_menu_sel)
            elif s == State.LIBRARY_BROWSE:
                self.ui.draw_library(self.library_albums, self.library_sel)
            elif s == State.CD_LOADING:
                pass   # ui.show_loading() already painted
            elif s == State.PLAYBACK:
                abs_pos = self.player.get_position()
                if self.source == "cd":
                    # CDDA: time-pos is absolute from disc start.
                    # Use chapter start times to get per-track position/duration.
                    if not self._chapter_times:
                        chapters = self.player.get_chapter_list()
                        self._chapter_times = [
                            float(ch.get("time", 0)) for ch in chapters
                        ]
                    if self._chapter_times:
                        ch = self.current_track
                        t0 = self._chapter_times[ch] if ch < len(self._chapter_times) else 0
                        t1 = (self._chapter_times[ch + 1]
                              if ch + 1 < len(self._chapter_times) else 0)
                        if t1 <= t0:
                            # Last track — fetch total disc duration once
                            if self._dur_track != ch:
                                total = self.player.get_duration()
                                self._playback_dur = max(0.0, total - t0)
                                self._dur_track = ch
                        else:
                            self._playback_dur = t1 - t0
                        self._playback_pos = max(0.0, abs_pos - t0)
                    else:
                        self._playback_pos = abs_pos
                else:
                    # Library / vault: time-pos resets to 0 per file
                    self._playback_pos = abs_pos
                    if self._dur_track != self.current_track:
                        self._playback_dur = self.player.get_duration()
                        self._dur_track    = self.current_track
                prod_line = ""
                if self.tracklist and 0 <= self.current_track < len(self.tracklist):
                    t = self.tracklist[self.current_track]
                    prod_line = self.prod_info.get(
                        t.get("mbid", ""),
                        self.album_info.get("release_mbid", "")
                    )
                self.ui.draw_playback(
                    album_info    = self.album_info,
                    tracklist     = self.tracklist,
                    current_track = self.current_track,
                    paused        = self.paused,
                    position      = self._playback_pos,
                    duration      = self._playback_dur,
                    prod_line     = prod_line,
                )
            elif s == State.WRAPPED_SUMMARY:
                summary = self.stats.get_wrapped()
                self.ui.draw_wrapped(summary)
            elif s == State.POWER_MENU:
                self.ui.draw_power_menu(self.power_menu_items, self.power_menu_sel)
            elif s == State.BLUETOOTH:
                self.ui.draw_bluetooth(
                    status          = self.bt.status,
                    device_name     = self.bt.device_name,
                    volume          = self._bt_volume,
                    pending_passkey = self.bt.pending_passkey,
                    track_info      = self.bt.track_info,
                )

            pygame.display.flip()
            clock.tick(30)

        self.player.stop()
        self.player.quit()
        self.bt.stop()
        pygame.quit()
        log.info("Goodbye.")


def main():
    app = MusicPlayer()
    app.run()


if __name__ == "__main__":
    main()
