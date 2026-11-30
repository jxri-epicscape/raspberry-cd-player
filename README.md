# Raspberry Pi HiFiBerry CD Player

A full-featured CD and music library player built on a Raspberry Pi 4, with a 480×800 portrait display, audiophile DAC output, joystick navigation, automatic metadata/album art fetching, and a web-based management interface. It can also run **fully headless**, with the UI viewed and controlled remotely from a browser.

---

## Photos

![Player front view](k1.jpg)

![Display close-up](k2.jpg)

---

## Features

- **CD playback** — insert a disc and it plays automatically, bit-perfectly. Metadata and album art fetched from MusicBrainz and Discogs.
- **Music library** — browse and play MP3/FLAC files organised by Artist → Album.
- **CD Vault** — store digital copies of scratched or copy-protected CDs. Player transparently plays the vault copy when that disc is inserted.
- **Bluetooth sink** — pair a phone and play to the DAC; paired via the joystick.
- **Play stats / "Music Wrapped"** — logs plays to SQLite and shows a year-in-review summary.
- **Web editor & ripper** — manage CD metadata, upload cover art, rename/delete library files, and rip CDs into the vault at `http://<pi-ip>:8080`.
- **Samba shares** — music library and CD vault accessible as network folders from Windows.
- **Audiophile output** — bit-perfect playback via HiFiBerry DAC2 HD into your amplifier.
- **Joystick + keyboard navigation** — Up/Down = track, Left/Right = volume, fire = select/back. Keyboard (arrows / Enter / Esc) works too, which drives the UI over remote screen sharing.
- **Remote viewing (headless)** — the UI runs in a Wayland session on a forced HDMI output, so with no monitor attached you can still watch and control it live via **Raspberry Pi Connect screen sharing** or a **noVNC browser page**. See [Remote viewing](#remote-viewing-headless).

---

## Hardware

| Part | Notes |
|------|-------|
| **Raspberry Pi 4 Model B** (2 GB RAM or more) | Main board. Pi 5 should also work. |
| **HiFiBerry DAC2 HD** | Audio HAT. The HiFiBerry DAC2 HD is a high-end DAC for the Raspberry Pi. |
| **480 × 800 portrait HDMI display** *(optional)* | Any small HDMI display in portrait orientation. Optional — the player can run headless and be viewed remotely (see [Remote viewing](#remote-viewing-headless)). |
| **USB CD/DVD drive** | Tested with ASUS SDRW-08D2S-U and an Apple USB SuperDrive (the SuperDrive needs a wake-up quirk — see notes). Any USB optical drive should work. |
| **Joystick / controller** (optional) | Tested with STMicroelectronics e4you Retro Fun and the legendary Commodore 64 TAC-2. |
| **MicroSD card** (16 GB+) | For the OS and code. Use a quality card (SanDisk/Samsung). |
| **USB SSD** (recommended) | Better reliability for the music library. A 250 GB USB stick or Samsung T7 works great. |
| **USB-C power supply** (3 A) | Official Pi 4 PSU recommended. |
| **Micro HDMI → HDMI cable** | Pi 4 uses micro HDMI. |

**Estimated cost:** ~€400–500 depending on display and SSD choice.

---

## Software requirements

- Raspberry Pi OS (Debian Trixie, 64-bit; Bookworm also works)
- Python 3.11+
- MPV 0.40+
- `pygame` (pip install)
- `mutagen` (pip install) — for reading MP3/FLAC tags
- `cd-discid` — for reading CD TOC (`sudo apt install cd-discid`)
- `cdparanoia` — for CD ripping (`sudo apt install cdparanoia`)
- `samba` — for network shares (`sudo apt install samba`)
- `python3-requests` — for metadata API calls
- `sg3-utils` — only for the Apple SuperDrive wake-up quirk (`sudo apt install sg3-utils`)
- For headless remote viewing: `labwc wlr-randr grim novnc websockify` and (optional) `rpi-connect`

Optional environment variable: `DISCOGS_TOKEN` enables richer Discogs metadata lookups.

---

## Installation

### 1. Flash the OS

Flash Raspberry Pi OS (64-bit, Lite or Desktop) to your SD card using [Raspberry Pi Imager](https://www.raspberrypi.com/software/). Enable SSH and set your username/password in the imager before writing.

### 2. Configure the HiFiBerry DAC

Add to `/boot/firmware/config.txt`:
```
dtoverlay=hifiberry-dacplushd
```
And disable the built-in audio:
```
dtparam=audio=off
```

### 3. Configure the display (portrait 480×800)

For a **physical** portrait panel, add to `/boot/firmware/config.txt`:
```
hdmi_cvt=480 800 60 6 0 0 0
display_rotate=1
```

To run **headless** (no monitor) and view the UI remotely instead, skip this and see
[Remote viewing](#remote-viewing-headless) — it forces an HDMI output via `cmdline.txt` and runs the
UI in a Wayland session that Raspberry Pi Connect / VNC can mirror.

### 4. Install dependencies

```bash
sudo apt update
sudo apt install -y mpv cd-discid cdparanoia samba python3-pip
pip install pygame mutagen requests
```

### 5. Deploy the player

```bash
sudo mkdir -p /opt/musicplayer
sudo chown $USER:$USER /opt/musicplayer
cp *.py /opt/musicplayer/
```

### 6. Set up the MPV service

Create `/etc/systemd/system/mpv.service`:
```ini
[Unit]
Description=MPV IPC daemon

[Service]
User=YOUR_USERNAME
ExecStart=mpv --idle=yes --no-video \
  --input-ipc-server=/tmp/mpv_ipc.sock \
  --audio-device=alsa/plughw:CARD=sndrpihifiberry,DEV=0 \
  --gapless-audio=yes --prefetch-playlist=yes
Restart=always

[Install]
WantedBy=multi-user.target
```

### 7. Set up the player service

Create `/etc/systemd/system/musicplayer.service`:
```ini
[Unit]
Description=HiFiBerry Music Player
After=mpv.service
Requires=mpv.service

[Service]
User=YOUR_USERNAME
Environment=SDL_VIDEODRIVER=kmsdrm
Environment=MUSIC_LIBRARY=/home/YOUR_USERNAME/music
WorkingDirectory=/opt/musicplayer
ExecStart=/usr/bin/python3 /opt/musicplayer/main.py
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

> **Headless setup:** use `SDL_VIDEODRIVER=wayland` (plus `XDG_RUNTIME_DIR=/run/user/1000` and
> `WAYLAND_DISPLAY=wayland-0`) instead of `kmsdrm`, so the UI renders as a Wayland client. See
> [Remote viewing](#remote-viewing-headless).

### 8. Set up the web editor service

Create `/etc/systemd/system/meta-editor.service`:
```ini
[Unit]
Description=Music Player Web Editor
After=network.target

[Service]
User=YOUR_USERNAME
Environment=MUSIC_LIBRARY=/home/YOUR_USERNAME/music
WorkingDirectory=/opt/musicplayer
ExecStart=/usr/bin/python3 /opt/musicplayer/meta_editor.py
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

### 9. Enable CD mount without password

```bash
sudo mkdir -p /mnt/cdrom
echo "YOUR_USERNAME ALL=(root) NOPASSWD: /bin/mount /dev/sr0 /mnt/cdrom, /bin/umount /dev/sr0" \
  | sudo tee /etc/sudoers.d/musicplayer-cdrom
sudo chmod 0440 /etc/sudoers.d/musicplayer-cdrom
```

### 10. Enable and start services

```bash
sudo systemctl daemon-reload
sudo systemctl enable mpv.service musicplayer.service meta-editor.service
sudo systemctl start mpv.service musicplayer.service meta-editor.service
```

---

## Music library structure

```
~/music/
  Artist Name/
    Album Title (Year)/
      01 - Track Name.flac
      02 - Track Name.flac
      cover.jpg
```

Accessible as `\\<pi-ip>\Music` from Windows.

---

## CD Vault

For CDs that have read errors or copy protection, you can store a ripped copy in the vault. When that disc is inserted, the player silently plays the vault copy instead.

Vault folder: `~/cd_vault/<disc-id>/` (disc ID shown in the web editor when a CD is inserted).

Accessible as `\\<pi-ip>\CDVault` from Windows. Rip with EAC on Windows and drop the files in the matching folder.

---

## Web interface

Open `http://<pi-ip>:8080` from any browser on the same network.

- **CD Info** — fix wrong metadata or cover art for the current disc
- **Music Library** — browse albums, upload files, rename, delete
- **Rip CD** — rip a CD to the vault (for discs that play but need a backup copy)

---

## Remote viewing (headless)

With no monitor attached, the UI runs in a **Wayland (`labwc`) session on a forced HDMI output**, so it
can be mirrored live over the network. (A software-only virtual display has no vblank, which freezes the
SDL/pygame rendering — forcing a real HDMI output gives a real refresh clock and keeps it live. A physical
monitor still works too.)

1. **Force the HDMI output on** in `/boot/firmware/cmdline.txt` (append to the single line):
   ```
   video=HDMI-A-1:480x800M@60D
   ```
2. **Launch labwc from the console.** With the user auto-logged in on tty1, add to `~/.bash_profile`:
   ```sh
   if [ -z "$WAYLAND_DISPLAY" ] && [ -z "$DISPLAY" ] && [ "$(tty)" = "/dev/tty1" ]; then
       export XDG_RUNTIME_DIR="/run/user/$(id -u)"
       exec labwc          # do NOT pre-set WAYLAND_DISPLAY, or wlroots picks the wrong backend
   fi
   ```
   Optionally pin the size in `~/.config/labwc/autostart`: `wlr-randr --output HDMI-A-1 --mode 480x800`.
3. **Run the player with `SDL_VIDEODRIVER=wayland`** (see the headless note under the service setup).
4. **View it:**
   - **Raspberry Pi Connect** — `sudo apt install rpi-connect`, sign in, then open the device's *Screen
     sharing* at [connect.raspberrypi.com](https://connect.raspberrypi.com).
   - **noVNC in a browser** — run `wayvnc 127.0.0.1 5900` and
     `websockify --web=/usr/share/novnc 0.0.0.0:6080 127.0.0.1:5900` (both as the session user, after the
     Wayland socket exists), then open `http://<pi-ip>:6080/vnc.html?autoconnect=true&resize=scale`.

Control it with the keyboard: arrows navigate (Up/Down = track, Left/Right = volume in playback),
Enter/Space = select/play-pause, Esc/Backspace = back. *Note: wayvnc/noVNC are unauthenticated — only
expose them on a trusted LAN, or add a wayvnc password.*

---

## Architecture

```
main.py          — state machine (menu → CD → library → playback)
player.py        — MPV IPC client (JSON-RPC over Unix socket)
ui.py            — pygame display (480×800 portrait)
cd_handler.py    — CD detection, TOC reading, data disc mounting, SuperDrive wake
input_handler.py — joystick + keyboard input
library_manager.py  — scan and index music library
metadata_manager.py — MusicBrainz + Discogs metadata + art fetching
stats_manager.py    — play logging (SQLite) + "Music Wrapped"
bluetooth_handler.py — Bluetooth sink (pairing via joystick)
production_info.py  — extra album/production metadata
meta_editor.py   — web management UI + CD ripper (Python HTTPServer, port 8080)
```

---

## License

MIT
