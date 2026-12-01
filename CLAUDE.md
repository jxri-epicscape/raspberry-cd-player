# Raspberry Pi Bit-Perfect CD Player — Project Guide

A HiFiBerry-based CD player for a Raspberry Pi 4 with a small portrait touchscreen-less
UI driven by a retro joystick. Plays audio CDs bit-perfectly through MPV, with metadata
lookup, album art, play statistics, a Bluetooth sink, and a **CD Vault** (rip-to-disk)
system. The code runs on the Pi; it is edited on Windows and deployed over SSH.

> **Before adding a feature, check whether it already exists.** This project already has:
> ripping (CD Vault + web editor), library browsing, Bluetooth playback, metadata editing,
> play stats / "Music Wrapped", and power/eject menus. Grep first; don't rebuild.

## Hardware (physical device)
- **Raspberry Pi 4 Model B Rev 1.5**, hostname `PinkZombie`, Debian 13 (Trixie), kernel 6.12 (arm64).
- **Audio:** HiFiBerry DAC2 HD (`dtoverlay=hifiberry-dacplushd`), ALSA card `sndrpihifiberry`.
- **Display:** runs **headless** (no monitor) but the UI is viewed remotely. A **`labwc` Wayland
  session** on a **forced HDMI-A-1 output** (480×800@60) hosts the UI; SDL uses `SDL_VIDEODRIVER=wayland`.
  This replaced the old `kmsdrm` path (needed a connected display). See **Display / headless UI**.
  (A 480×800 portrait HDMI panel + `display_rotate=1` + `kmsdrm` was the earlier setup.)
- **CD drive:** currently an **Apple USB SuperDrive** (05ac:1500) at `/dev/sr0` → `/dev/cdrom`.
  (An ASUS SDRW-08D2S-U was the earlier drive.) See **Known quirks** — the SuperDrive is finicky.
- **Input:** STMicroelectronics "e4you Retro Fun" (TAC-2) USB joystick (2 axes, 2 buttons).
  **The two fire buttons are wired together and send the SAME signal — electrically there is
  only ONE button.** Actions are therefore distinguished by tap count / hold, not by which
  button (see **Joystick input scheme**). (The device even enumerates twice as `index=0`.)

## Where the code lives
- On the Pi: **`/opt/musicplayer/`** (owned `jxri:jxri`, runs as user `jxri`).
- Data: `~/cd_vault/` (ripped albums), `~/.cache/musicplayer/art/` (album art),
  `~/.local/share/musicplayer/stats.db` (SQLite play stats), `~/musicplayer.log`.

### Python modules
| File | Role |
|------|------|
| `main.py` | Core state machine (`class State`), event loop, CD-insert monitor thread, menus, playback orchestration. |
| `player.py` | Talks to MPV over a Unix IPC socket (JSON). Loads the CD **once** as `cdda:///dev/cdrom`; tracks = chapters. |
| `cd_handler.py` | Drive I/O: disc presence (`CDROM_DRIVE_STATUS` ioctl), TOC/disc-id, eject, speed, **SuperDrive `wake()`** (`sg_raw EA…`). |
| `ui.py` | pygame rendering (pixel UI, album art, progress bar, play/pause). |
| `input_handler.py` | Joystick → `InputEvent`. One logical button, distinguished by tap count: **1 tap=FIRE, 2 taps=EJECT, 3 taps=SHUTDOWN, long-hold=BACK** (see **Joystick input scheme**). Axis lock + debounce; keyboard map for VNC. |
| `metadata_manager.py` | MusicBrainz (no key) + Discogs (`DISCOGS_TOKEN`) lookup, SQLite cache, art fetch. |
| `library_manager.py` | Browse the on-disk music library (`/home/music/music`). |
| `stats_manager.py` | Logs plays to SQLite; powers "Music Wrapped". |
| `production_info.py` | Extra album/production metadata. |
| `bluetooth_handler.py` | Bluetooth sink (pairing via joystick, `bluetoothctl`). |
| `meta_editor.py` | **Standalone web server (port 8080)** for metadata editing AND **ripping CDs into the vault**. |

### Playback sources (`self.source` in main.py)
`cd` (live disc) · `vault` (ripped copy from `~/cd_vault/`) · `library` (files) ·
`data_cd` (mounted MP3/data disc) · `vault`/`bluetooth`. Live-CD auto-advance is detected by
polling MPV's chapter; file sources auto-advance on MPV idle.

## CD Vault (rip-to-disk) — important
This is the project's answer to finicky discs/drives.
- **Rip:** open **http://192.168.100.45:8080 → "Rip CD"** with a disc inserted. `meta_editor._do_rip`
  stops the player/mpv services, rips each track with `cdparanoia -Z` (MPV fallback) → `ffmpeg` → `trackNN.mp3`
  into `~/cd_vault/<vault_key>/`, then restarts the services. Progress polls `/rip/status`.
- **Playback:** on CD insert, `main.py _load_cd` computes `vault_key` (MusicBrainz disc id) and, if
  `~/cd_vault/<vault_key>/` holds audio files, **plays those from disk** (`source="vault"`) — the optical
  drive is never used for playback.
- Manual alternative: drop files into the vault dir over Samba (`\\192.168.100.45\CDVault\<key>\`), e.g. EAC rips.

## Display / headless UI (Wayland + Pi Connect + noVNC)
The Pi is headless but the UI is viewed/controlled remotely via **Pi Connect "Screen sharing"** and a
**noVNC browser page**. Connect/VNC can only capture a Wayland session (never a raw kmsdrm app), so the
pygame UI runs as a Wayland client of **`labwc`**. Setup lives **on the Pi, not in this repo**:
- **Forced HDMI output (the crux):** `/boot/firmware/cmdline.txt` has `video=HDMI-A-1:480x800M@60D`
  appended (`D` force-enables the connector). A *software* headless compositor has **no vblank**, so
  SDL/pygame gets no frame callbacks and the screen **freezes** (logic runs, display stops updating). A
  forced real DRM output gives a real vblank → continuous rendering. Backup: `cmdline.txt.bak-before-video`.
- **labwc launched from the tty1 console**, not a user service: `~/.bash_profile` does `exec labwc` when on
  `/dev/tty1` (agetty autologin → active seat0 → DRM master). **Must NOT pre-set `WAYLAND_DISPLAY`/`DISPLAY`**
  or wlroots picks the nested wayland backend and dies ("Could not connect to remote display"). labwc →
  `~/labwc.log`; creates `/run/user/1000/wayland-0`.
- `~/.config/labwc/autostart` — `wlr-randr --output HDMI-A-1 --mode 480x800`.
- `input_handler.py` maps **keyboard** → InputEvents (arrows, Enter/Space=FIRE, Esc/Backspace=BACK) so a VNC
  viewer can drive the UI.
- User services: stock `rpi-connect-wayvnc.service` (Connect), `wayvnc-tcp.service` (`wayvnc 127.0.0.1 5900`),
  `novnc.service` (`websockify --web=/usr/share/novnc 0.0.0.0:6080 127.0.0.1:5900`). All just wait for `wayland-0`.
- **Embed/view URLs:** screen = `http://192.168.100.45:6080/vnc.html?autoconnect=true&resize=scale` (live,
  keyboard-interactive); editor/ripper = `http://192.168.100.45:8080`. noVNC/wayvnc are unauthenticated on
  the LAN. Capture over SSH: `XDG_RUNTIME_DIR=/run/user/1000 WAYLAND_DISPLAY=wayland-0 grim /tmp/x.png`.
- A physical HDMI monitor now works again too (real DRM output).

## Joystick input scheme (blind-operable, for the headless unit)
The TAC-2's two buttons share one signal, so `input_handler.py` treats every button index as
one logical button and keys actions off **tap count / hold** — countable by feel with no screen:
- **1 tap → FIRE** (select / play-pause). Deferred by `MULTI_TAP_WINDOW` (~0.30 s) while waiting
  for follow-up taps, so a single tap has a small, deliberate latency.
- **2 quick taps → EJECT** · **3 quick taps → SHUTDOWN** — both **global** (any state), so you
  never have to navigate the menu blind. `≥4` taps do nothing (an accidental mash won't power off).
- **long-hold (≥0.8 s) → BACK.**
- **Shutdown has a ~4 s "tap to cancel" grace** (`_arm_shutdown`/`_check_shutdown` in `main.py`):
  any input within the window aborts it — the blind safety net against an accidental triple-tap
  powering off a box you'd have to physically reach to restart.
- Tap gestures are resolved by `InputHandler.poll()`, called each frame in `run()`.
- **VNC/noVNC keyboard stays immediate** (Enter=FIRE, Esc=BACK) and still uses the on-screen
  `"Eject CD"` and `"Power…"` menu items — those paths are untouched.

## Services (systemd, all enabled)
- **`mpv.service`** — headless MPV IPC daemon. HiFiBerry ALSA out, socket `/tmp/mpv_ipc.sock`, gapless.
  Reads CDs with a small demuxer cache so the drive streams continuously (see quirks).
- **`musicplayer.service`** — the pygame app (`main.py`), **system** service, runs as `jxri`. Now launches as
  a Wayland client via a drop-in `/etc/systemd/system/musicplayer.service.d/wayland.conf`
  (`SDL_VIDEODRIVER=wayland`, `XDG_RUNTIME_DIR=/run/user/1000`, `WAYLAND_DISPLAY=wayland-0`, plus an
  `ExecStartPre` that waits for the `wayland-0` socket). Kept as a system service so the `deploy_*.js`
  scripts' `sudo systemctl restart musicplayer.service` still work. Depends on mpv.
- **`labwc`** — Wayland compositor hosting the UI, launched from the **tty1 console** via `~/.bash_profile`
  (not a systemd unit). See **Display / headless UI**.
- **`wayvnc-tcp.service` / `novnc.service`** (user) — serve the live screen as a noVNC browser page on :6080.
- **`meta-editor.service`** — the web editor/ripper (`meta_editor.py`) on port 8080.
- Service unit files also live in this repo (`mpv.service`, `musicplayer.service`). Note the repo copy of
  `musicplayer.service` still has `SDL_VIDEODRIVER=kmsdrm`; the live Wayland config comes from the drop-in above.

## Deploy workflow (Windows → Pi)
There is **no `sshpass`/`expect`**, and Python isn't on PATH on Windows. Deploys use the **`ssh2` npm
module** (installed in this project dir) from small Node scripts.
- SSH target: `jxri@192.168.100.45` (password auth; the credential is hard-coded in the deploy scripts).
- Pattern: SFTP-upload the changed `.py`/`.service` file(s) to `/opt/musicplayer/`, then
  `sudo systemctl restart <service>` and check `journalctl`/status. For service files:
  copy into `/etc/systemd/system/…`, `systemctl daemon-reload`, restart.
- Many `deploy_*.js` / `diag_*.js` / `check_*.js` helpers exist; reuse their SSH boilerplate.
- Validate before restart: `python3 -m py_compile <file>`.
- Check disc state with the `CDROM_DRIVE_STATUS` ioctl (0=no_info 1=no_disc 2=tray_open 3=not_ready 4=disc_ok).

## Known quirks & fixes
- **Apple SuperDrive wake:** the drive sleeps until it gets `sg_raw /dev/cdrom EA 00 00 00 00 00 01`.
  Handled by a udev rule (`99-apple-superdrive.rules`) + `CDHandler.wake()` (needs `sg3-utils`).
- **SuperDrive idle auto-eject (disc-specific):** some discs (confirmed: Faithless *Reverence*) read fine
  linearly (`cdparanoia` reads the whole disc, 0 errors) but, under live MPV playback, the idle SuperDrive
  silently ejects the disc mid-track (no `dmesg` reset, no undervoltage). Shrinking MPV's read-ahead only
  delays it. **Reliable fix: rip the disc into the Vault and play from disk.** Other discs play fine live.
- **CD "stuck on Reading":** an orphaned root `mount` can hold `/dev/sr0`; release MPV's handle before
  cd-discid/blkid/mount. See memory `cd-drive-stuck-mount-cascade`.
- **DAC volume:** WirePlumber/pipewire-pulse masked; amixer used directly. See memory `feedback_wireplumber_volume`.
- **No TTY in services:** allocating a TTY causes SIGHUP; neither the old `kmsdrm` path nor the current
  headless-Wayland path needs one.
- **kmsdrm needs a real display:** with no monitor, `SDL_VIDEODRIVER=kmsdrm` dies with
  `pygame.error: kmsdrm not available`. That's why the UI now runs under headless `labwc`/Wayland — see
  **Display / headless UI** and memory `headless-wayland-connect`.

## Conventions
- Target the latest MPV option semantics (MPV 0.40): CD is `cdda:///dev/sr0`, navigate with
  `set_property chapter N` (0-based). `cdda:///dev/sr0:N` and `--cdrom-device` are **invalid** in 0.40.
- Keep edits deployable as single files; don't assume a build step. Run commands likely to exceed ~2 min
  in the background.
