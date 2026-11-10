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
- **Display:** 480×800 HDMI, portrait (`display_rotate=1`). SDL renders via `kmsdrm` (no X, no TTY).
- **CD drive:** currently an **Apple USB SuperDrive** (05ac:1500) at `/dev/sr0` → `/dev/cdrom`.
  (An ASUS SDRW-08D2S-U was the earlier drive.) See **Known quirks** — the SuperDrive is finicky.
- **Input:** STMicroelectronics "e4you Retro Fun" USB joystick (2 axes, 2 buttons).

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
| `input_handler.py` | Joystick → `InputEvent` (UP/DOWN/LEFT/RIGHT/FIRE/BACK). Axis lock + debounce. |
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

## Services (systemd, all enabled)
- **`mpv.service`** — headless MPV IPC daemon. HiFiBerry ALSA out, socket `/tmp/mpv_ipc.sock`, gapless.
  Reads CDs with a small demuxer cache so the drive streams continuously (see quirks).
- **`musicplayer.service`** — the pygame app (`main.py`), runs as `jxri`, `SDL_VIDEODRIVER=kmsdrm`. Depends on mpv.
- **`meta-editor.service`** — the web editor/ripper (`meta_editor.py`) on port 8080.
- Service unit files also live in this repo (`mpv.service`, `musicplayer.service`).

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
- **No TTY in services:** allocating a TTY causes SIGHUP; SDL `kmsdrm` needs none.

## Conventions
- Target the latest MPV option semantics (MPV 0.40): CD is `cdda:///dev/sr0`, navigate with
  `set_property chapter N` (0-based). `cdda:///dev/sr0:N` and `--cdrom-device` are **invalid** in 0.40.
- Keep edits deployable as single files; don't assume a build step. Run commands likely to exceed ~2 min
  in the background.
