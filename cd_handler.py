#!/usr/bin/env python3
"""
cd_handler.py — CD drive interface.
Detects disc presence via kernel IOCTL, reads TOC via cd-discid,
and computes the MusicBrainz disc ID from the TOC data.
"""

import base64
import fcntl
import glob as _glob
import hashlib
import logging
import os
import subprocess

MOUNT_POINT  = "/mnt/cdrom"
AUDIO_EXTS   = {".mp3", ".flac", ".ogg", ".m4a", ".wav", ".aac", ".wma"}

log = logging.getLogger("cd_handler")

# CDROM IOCTL constants (linux/cdrom.h)
CDROM_DRIVE_STATUS  = 0x5326
CDS_DRIVE_NOT_READY = 3   # drive busy (reading/seeking) — disc is present
CDS_DISC_OK         = 4

# Target drive speed (1x = 150 KB/s; 4x is quiet enough for audio)
CD_SPEED = 4

# Apple USB SuperDrive (A1379). It enumerates as /dev/srN but stays in a
# low-power "Device not ready" state until it receives this vendor-specific
# SCSI wake-up command — after which it reads and ejects discs normally. The
# command is idempotent (harmless to re-send). A udev rule
# (99-apple-superdrive.rules) fires it automatically on boot/hot-plug; the
# app-side wake() below is a fallback for when the drive is asleep at startup.
APPLE_SUPERDRIVE_VID  = "05ac"
APPLE_SUPERDRIVE_PID  = "1500"
APPLE_SUPERDRIVE_WAKE = ["EA", "00", "00", "00", "00", "00", "01"]


def _find_cdrom() -> str:
    """Return the CD-ROM device path.

    Prefers /dev/cdrom (udev symlink, survives sr0→sr1 re-enumeration).
    Falls back to the first /dev/sr* found, then /dev/sr0 as last resort.
    """
    if os.path.exists("/dev/cdrom"):
        return "/dev/cdrom"
    devices = sorted(_glob.glob("/dev/sr*"))
    if devices:
        return devices[0]
    return "/dev/sr0"


def _is_apple_superdrive(device: str) -> bool:
    """True if `device` (e.g. /dev/sr0) is backed by an Apple USB SuperDrive.

    Resolves the block device to its /sys/block entry, then walks up the parent
    chain looking for the USB device's idVendor/idProduct attributes.
    """
    try:
        name   = os.path.basename(os.path.realpath(device))   # sr0
        path   = os.path.realpath(f"/sys/block/{name}")
        while path and path != "/":
            vfile = os.path.join(path, "idVendor")
            pfile = os.path.join(path, "idProduct")
            if os.path.exists(vfile) and os.path.exists(pfile):
                with open(vfile) as f:
                    vid = f.read().strip().lower()
                with open(pfile) as f:
                    pid = f.read().strip().lower()
                return vid == APPLE_SUPERDRIVE_VID and pid == APPLE_SUPERDRIVE_PID
            path = os.path.dirname(path)
    except Exception as e:
        log.debug("SuperDrive detection failed: %s", e)
    return False


class CDHandler:
    def __init__(self, device: str = ""):
        self.device = device or _find_cdrom()
        log.info("CD device: %s", self.device)
        # Wake an Apple SuperDrive in case it was asleep at startup (the udev
        # rule normally handles this on boot/plug; this covers the races).
        self.wake()

    def wake(self, quiet: bool = False) -> bool:
        """Send the Apple SuperDrive vendor wake-up command so the drive leaves
        its low-power state. No-op for any non-SuperDrive drive. Idempotent —
        safe to call repeatedly. Pass quiet=True for the periodic playback
        keep-alive so it logs at DEBUG instead of flooding the log."""
        self._refresh_device()
        if not _is_apple_superdrive(self.device):
            return False
        try:
            subprocess.run(
                ["/usr/bin/sg_raw", self.device, *APPLE_SUPERDRIVE_WAKE],
                check=False, timeout=5,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            log.log(logging.DEBUG if quiet else logging.INFO,
                    "Sent Apple SuperDrive wake-up command to %s", self.device)
            return True
        except FileNotFoundError:
            log.warning("sg_raw not found — install sg3-utils to wake the SuperDrive")
            return False
        except Exception as e:
            log.debug("SuperDrive wake failed: %s", e)
            return False

    def _refresh_device(self):
        """If self.device no longer exists, locate the drive again."""
        if not os.path.exists(self.device):
            new_dev = _find_cdrom()
            if new_dev != self.device:
                log.warning("CD device moved: %s → %s", self.device, new_dev)
                self.device = new_dev

    def is_disc_present(self) -> bool:
        self._refresh_device()
        try:
            fd = os.open(self.device, os.O_RDONLY | os.O_NONBLOCK)
            try:
                status = fcntl.ioctl(fd, CDROM_DRIVE_STATUS)
                return status in (CDS_DISC_OK, CDS_DRIVE_NOT_READY)
            finally:
                os.close(fd)
        except Exception as e:
            log.debug("Disc status check failed: %s", e)
            return False

    def eject(self) -> bool:
        """Physically eject the disc. Caller must stop MPV first so the drive
        isn't locked. Unmounts a data disc, then ejects via the `eject` binary
        (wrapped in `timeout` so an unresponsive drive can't hang us)."""
        self._refresh_device()
        self.unmount()   # no-op unless a data/MP3 disc is mounted
        try:
            subprocess.run(
                ["/usr/bin/timeout", "-k", "2", "8", "/usr/bin/eject", self.device],
                check=False, timeout=12,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            log.info("Ejected %s", self.device)
            return True
        except Exception as e:
            log.error("Eject failed: %s", e)
            return False

    def set_speed(self, speed: int = CD_SPEED):
        try:
            subprocess.run(
                ["/usr/bin/eject", "-x", str(speed), self.device],
                check=False, timeout=3,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            log.info("CD drive speed set to %dx", speed)
        except Exception as e:
            log.debug("eject -x failed (non-fatal): %s", e)

    def get_disc_id(self) -> str | None:
        try:
            return subprocess.check_output(
                ["/usr/bin/cd-discid", self.device], timeout=8
            ).decode().strip()
        except Exception as e:
            log.error("cd-discid failed: %s", e)
            return None

    def get_tracks(self) -> list[dict]:
        self.set_speed()
        raw_id = self.get_disc_id()
        if not raw_id:
            return []
        parts = raw_id.split()
        if len(parts) < 3:
            return []
        num_tracks = int(parts[1])
        offsets    = [int(p) for p in parts[2 : 2 + num_tracks]]
        total_secs = int(parts[-1])
        offsets.append(total_secs * 75)
        tracks = []
        for i in range(num_tracks):
            duration_secs = (offsets[i + 1] - offsets[i]) / 75
            tracks.append({
                "num":      i + 1,
                "title":    f"Track {i + 1:02d}",
                "duration": duration_secs,
            })
        log.info("Found %d tracks on disc", len(tracks))
        return tracks

    # ── Data disc (MP3 CD) support ────────────────────────────────────────────
    def is_data_disc(self) -> bool:
        """Returns True if the disc has a filesystem (data/MP3 disc, not audio)."""
        try:
            out = subprocess.check_output(
                ["/sbin/blkid", self.device], timeout=5, stderr=subprocess.DEVNULL
            ).decode().strip()
            result = bool(out)
            log.info("blkid %s → %s (data_disc=%s)", self.device, out or "(empty)", result)
            return result
        except Exception as e:
            log.debug("blkid check: %s", e)
            return False

    def mount(self) -> str:
        """Mount /dev/sr0 to /mnt/cdrom. Returns mount point or ''."""
        # Already mounted?
        try:
            out = subprocess.check_output(
                ["findmnt", "-n", "-o", "TARGET", self.device], timeout=5
            ).decode().strip()
            if out:
                return out
        except Exception:
            pass
        try:
            # Wrap in `timeout` run as root (via sudo) so a hung mount is killed
            # by root itself. A plain subprocess timeout only kills our `sudo`
            # child — the root `mount` it spawned survives and keeps the drive
            # locked, poisoning every later read ("stuck on Reading CD").
            subprocess.run(
                ["sudo", "/usr/bin/timeout", "-k", "2", "8",
                 "/bin/mount", "-o", "ro", self.device, MOUNT_POINT],
                check=True, timeout=12,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            log.info("Mounted %s at %s", self.device, MOUNT_POINT)
            return MOUNT_POINT
        except Exception as e:
            log.error("Mount failed: %s", e)
            return ""

    def unmount(self):
        """Unmount /dev/sr0 if mounted."""
        try:
            mp = subprocess.check_output(
                ["findmnt", "-n", "-o", "TARGET", self.device], timeout=5
            ).decode().strip()
            if not mp:
                return
        except Exception:
            return
        try:
            subprocess.run(
                ["sudo", "/usr/bin/timeout", "-k", "2", "8",
                 "/bin/umount", self.device],
                check=False, timeout=12,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            log.info("Unmounted %s", self.device)
        except Exception as e:
            log.debug("Unmount failed: %s", e)

    def get_data_files(self) -> list[str]:
        """Mount disc and return sorted list of audio file paths, or []."""
        mp = self.mount()
        if not mp:
            return []
        files = []
        for root, dirs, filenames in os.walk(mp):
            dirs.sort()
            for fn in sorted(filenames):
                if os.path.splitext(fn)[1].lower() in AUDIO_EXTS:
                    files.append(os.path.join(root, fn))
        log.info("Data disc: found %d audio files", len(files))
        return files

    def parse_toc(self, raw_id: str) -> dict | None:
        if not raw_id:
            return None
        parts = raw_id.split()
        if len(parts) < 3:
            return None
        cddb_id    = parts[0]
        num_tracks = int(parts[1])
        offsets    = [int(p) for p in parts[2 : 2 + num_tracks]]
        total_secs = int(parts[-1])
        mb_id      = self.compute_mb_disc_id(num_tracks, offsets, total_secs)
        return {
            "cddb_id":    cddb_id,
            "mb_disc_id": mb_id,
            "num_tracks": num_tracks,
            "offsets":    offsets,
            "total_secs": total_secs,
        }

    @staticmethod
    def compute_mb_disc_id(num_tracks: int, offsets: list[int], total_secs: int) -> str:
        first_track = 1
        last_track  = num_tracks
        lead_out    = total_secs * 75
        parts = [f"{first_track:02X}", f"{last_track:02X}", f"{lead_out:08X}"]
        for i in range(1, 100):
            parts.append(f"{offsets[i - 1]:08X}" if i <= num_tracks else "00000000")
        digest = hashlib.sha1("".join(parts).encode("ascii")).digest()
        b64    = base64.b64encode(digest).decode("ascii")
        return b64.replace("+", ".").replace("/", "_").replace("=", "-")
