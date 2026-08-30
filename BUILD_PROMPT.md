# BUILD PROMPT: Headless Video Launcher Appliance

Read `CLAUDE.md` in this folder first. It holds the standing rules. This file is the build spec.

Build the whole thing in this repo. Do not stub things out and tell me to finish them later. If something genuinely cannot be verified without target hardware, implement it properly and add it to the acceptance checklist at the bottom for me to test on the box.

---

## 1. WHAT THIS IS

A single purpose appliance. A cheap PC runs Ubuntu Server with no desktop. It boots, and within seconds it is playing one video file, full screen, on the HDMI output, at maximum volume, on loop. No login, no desktop, no mouse, no keyboard needed.

To change the video, you browse to `http://<box-ip>:7777` from any device on the same network, drag a file in, and it starts playing.

Once it is set up it must run with no network at all. Ethernet is used for install day only.

Think digital signage / kiosk / trade show loop player, not a media centre.

---

## 2. TARGET ENVIRONMENT

- Ubuntu Server 24.04 LTS, minimal install, no desktop environment, no X, no Wayland
- x86_64, typically a small form factor PC or old office box with an Intel iGPU
- Single HDMI display, sometimes an HDMI receiver or soundbar, sometimes a USB audio interface
- Wired Ethernet on install day only, then possibly no network forever
- Install method: `git clone` the repo onto the box, `sudo ./install.sh`, done

Video output is via DRM/KMS straight to the GPU. There is no display server. Anything that assumes X or Wayland is wrong for this build.

---

## 3. NON NEGOTIABLE CONSTRAINTS

1. **No display server.** Playback uses `mpv` with `--vo=gpu --gpu-context=drm`. If mpv fails to grab DRM, fall back to `--vo=drm`, then log clearly.
2. **Fully offline after install.** No CDN links, no Google Fonts, no external JS or CSS, no telemetry, no update checks, no cloud anything. Every asset is vendored in the repo.
3. **Boot must not wait on the network.** The player service must never depend on network being up. Mask the network wait units in the installer.
4. **Starts on boot with zero interaction.** No login, no manual command.
5. **Idempotent installer.** Running `install.sh` twice must not break anything.
6. **Python 3 plus bash only.** No Node, no Docker, no database. Config is a JSON file on disk.
7. **Every dependency comes from apt or pip during install while Ethernet is up.** Nothing is fetched at runtime.

---

## 4. REPO LAYOUT

```
video-launcher/
  README.md
  CLAUDE.md
  install.sh
  uninstall.sh
  requirements.txt
  bin/
    player.sh              # entry point for the player service
    infoscreen.sh          # builds the "no media yet" screen
  app/
    __init__.py
    web.py                 # FastAPI app, all routes
    config.py              # load, validate, atomic save of config.json
    audio.py               # device discovery, probing, mixer control
    player.py              # mpv IPC client, status, control, restart
    media.py               # upload handling, ffprobe validation, listing
    templates/
      index.html
    static/
      app.css
      app.js
  systemd/
    vlaunch-player.service
    vlaunch-web.service
  udev/
    99-vlaunch-hdmi.rules
  config/
    default.json
```

Installed to `/opt/vlaunch`. Media lives in `/opt/vlaunch/media`. Live config at `/opt/vlaunch/config.json`. Runtime socket at `/run/vlaunch/mpv.sock`.

---

## 5. CONFIG SCHEMA

`/opt/vlaunch/config.json`

```json
{
  "brand_name": "SET_ME",
  "active_media": null,
  "loop": true,
  "volume": 100,
  "audio_mode": "auto",
  "audio_device": null,
  "audio_priority": ["hdmi", "usb", "analog"],
  "hwdec": "auto",
  "mute_on_boot": false,
  "web_port": 7777,
  "auth_token": null,
  "show_info_screen_when_idle": true
}
```

- `audio_mode` is `auto` or `manual`. On `auto`, the player picks the best device at every start using `audio_priority`. On `manual`, it uses `audio_device` verbatim and does not second guess it.
- `auth_token` null means the web UI is open on the LAN. If set, every request needs the token via a cookie set from a simple login box.
- Writes must be atomic: temp file in the same directory, then `os.replace`. A half written config that kills the player on next boot is unacceptable.

---

## 6. PLAYER SERVICE

`bin/player.sh` is the ExecStart target. Logic:

1. Read config with `jq`.
2. Ensure `/run/vlaunch` exists.
3. Call the audio setup step (`python3 -m app.audio apply`) which selects the device, unmutes every playback control it can find, and pushes every playback volume to 100 percent.
4. If `active_media` is set and the file exists, play it. Otherwise build and show the info screen.
5. Exec mpv in the foreground. systemd restarts it if it dies.

Reference mpv invocation:

```
mpv --no-config \
    --vo=gpu --gpu-context=drm --drm-connector=auto \
    --hwdec="$HWDEC" \
    --ao=alsa --audio-device="alsa/$ALSA_DEV" \
    --volume="$VOLUME" --volume-max=100 \
    --loop-file=inf \
    --no-osc --no-osd-bar --osd-level=0 \
    --no-input-default-bindings --input-vo-keyboard=no \
    --cursor-autohide=always \
    --input-ipc-server=/run/vlaunch/mpv.sock \
    --msg-level=all=warn \
    --term-status-msg= \
    "$MEDIA"
```

Notes to get right:

- `--volume-max=100` on purpose. Software gain above 100 clips and sounds like arse. If it is not loud enough at 100 the fix is hardware, not software. See section 12.
- `--loop-file=inf` only when `loop` is true, otherwise `--keep-open=yes` so the last frame holds instead of dropping to a black console.
- If mpv exits non zero three times in a row, log the mpv stderr tail and fall back to `--vo=drm --hwdec=no` before giving up. Cheap boxes with broken VA drivers are the common failure here.

**TTY handling.** The service owns tty1. The installer disables `getty@tty1` so the login prompt does not draw over the video. Unit gets `StandardInput=tty`, `TTYPath=/dev/tty1`, `TTYReset=yes`, `TTYVHangup=yes`, `TTYVTDisallocate=yes`.

**Info screen.** When there is no active media, generate a PNG with ffmpeg `drawtext` showing the hostname, every non loopback IPv4 address, and `http://<ip>:7777`, then display it with mpv `--image-display-duration=inf`. Regenerate and reload through the IPC socket if the IP changes, checked every 30 seconds. Font is `/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf` from `fonts-dejavu-core`, which the installer adds. This screen is what tells whoever plugged the box in where to go, so make it big and readable from across a room.

---

## 7. AUDIO DISCOVERY

`app/audio.py`. This is the part most likely to be done badly, so be thorough.

**Discovery**

- Parse `aplay -l` and `/proc/asound/cards` into a list of candidates: card index, card id, card name, device index, device name.
- Classify each one: `hdmi` if the card or device name matches HDMI, DisplayPort, or the device is a known HDMI PCM index on Intel; `usb` if the card is a USB device; `analog` otherwise. Do not hard code card 0 as anything.
- Probe each candidate by writing silence to it and checking the exit code:
  `aplay -D hw:X,Y -f cd -d 1 /dev/zero` with stdout and stderr discarded and a timeout. Non zero means the device exists but cannot be opened, so mark it unavailable rather than hiding it.
- For HDMI candidates, also check `/sys/class/drm/*/status` for a connected connector. An HDMI PCM that reports `ELD` data is genuinely attached. A disconnected HDMI output that still enumerates is the classic silent failure, so rank connected ones above unconnected ones.

**Selection on auto**

Walk `audio_priority` in order, take the first available candidate in that class, prefer connected HDMI over unconnected, prefer lower card and device index for ties. Write the resolved device back into runtime state so the web UI can show what is actually in use versus what is configured.

**Max volume**

For the chosen card, enumerate `amixer -c <card> scontrols` and for every playback control:

- set volume to 100 percent where the control has a volume
- unmute where the control has a switch
- turn on `IEC958` style switches

Wrap each control individually so one failure does not abort the rest. HDMI cards often have no volume control at all, only a switch, and that is normal and must not be treated as an error. After applying, run `alsactl store` so the state survives reboot.

**Test tone**

Expose a helper the web UI can call: `speaker-test -D hw:X,Y -c 2 -t sine -f 1000 -l 1`. Label the button in the UI with a loud warning, because it will be playing at 100 percent.

---

## 8. WEB INTERFACE

FastAPI plus uvicorn, bound `0.0.0.0:7777`. Single page, server rendered, vanilla JS for the live bits. No framework, no build step, no external requests. It has to load on a phone browser with the box offline.

**Sections**

1. **Now playing.** Filename, duration, position, whether the player service is running, which audio device is actually in use, current volume. Polls a `/api/status` endpoint every 2 seconds. Status comes from the mpv IPC socket, not from guessing.
2. **Media.** Drag and drop plus a file picker. Progress bar on upload. List of stored files with size, duration, resolution. Buttons per file: Set active, Delete. Setting active writes config and restarts the player.
3. **Audio.** List of discovered devices with class and availability, a Rescan button, a radio to pick auto or a specific device, a volume slider, a Test tone button.
4. **System.** Player service state, Restart player, Reboot, Shutdown, last 200 lines of the player journal, hostname, IP addresses, free disk space, app version.

**Upload handling**

- Accept `.mp4 .mkv .mov .webm .avi .m4v`
- Stream to a temp file in the media directory in 1 MB chunks. Never load a file into memory.
- Check free disk space before accepting and reject with a clear message if the file will not fit with 1 GB to spare.
- Validate with `ffprobe` that at least one video stream exists. Delete the temp file and return a readable error if not.
- Sanitise the filename, keep the extension, collision suffix if needed, then `os.replace` into place.
- Big files over a slow LAN are normal. No request timeout that kills a 4 GB upload.

**Control endpoints**

Restart, reboot and shutdown go through `sudo` with a tight NOPASSWD sudoers entry for the `vlaunch` user, limited to exactly those commands. No blanket sudo.

**Style**

Dark, high contrast, big touch targets, works one handed on a phone. It is a utility panel, not a marketing page. The brand name from config renders in the header. Do not invent branding or drop in any logo. See section 13.

---

## 9. SYSTEMD UNITS

`vlaunch-player.service`

- `After=local-fs.target sound.target`, `Wants=sound.target`
- No network dependency of any kind
- `Restart=always`, `RestartSec=2`
- TTY settings from section 6
- `WantedBy=multi-user.target`

`vlaunch-web.service`

- `After=local-fs.target`
- `User=vlaunch`, venv uvicorn, `Restart=always`
- `WantedBy=multi-user.target`
- Must start fine with no network so the UI is up the second a cable gets plugged in later

---

## 10. INSTALLER

`install.sh`, run as root, idempotent, no interactive prompts, `set -euo pipefail`, echoes a clear step by step log.

Steps:

1. Refuse to run if not root. Warn but continue if the OS is not Ubuntu 22.04 or 24.04.
2. `apt-get update` then install: `mpv ffmpeg alsa-utils jq python3 python3-venv python3-pip fonts-dejavu-core vainfo mesa-va-drivers intel-media-va-driver`. Missing VA packages on non Intel hardware must not abort the install.
3. Create system user `vlaunch` with groups `video render audio tty`.
4. Copy the repo to `/opt/vlaunch`, create `media/`, chown to `vlaunch`.
5. Build a venv at `/opt/vlaunch/.venv`, `pip install -r requirements.txt` (fastapi, uvicorn[standard], python-multipart, jinja2). This is the only moment the box needs internet.
6. Write `config.json` from `config/default.json` if it does not already exist. Never clobber an existing config on reinstall.
7. Install the systemd units, the sudoers drop in at `/etc/sudoers.d/vlaunch` (validate with `visudo -c` before moving it into place), and the udev rule.
8. `systemctl disable --now getty@tty1`
9. `systemctl mask systemd-networkd-wait-online.service NetworkManager-wait-online.service` and `touch /etc/cloud/cloud-init.disabled`. This is what stops the box hanging for two minutes on boot with no cable in it.
10. Set the GRUB cmdline to include `quiet loglevel=3 vt.global_cursor_default=0 consoleblank=0` then `update-grub`. Edit the existing line, do not blindly overwrite it.
11. Apply max volume and `alsactl store`.
12. Enable and start both services.
13. Print the detected IP addresses and the URL in a big obvious block at the end.

`uninstall.sh` reverses all of it, restores `getty@tty1`, unmasks the network units, and asks nothing.

**HDMI hotplug.** `udev/99-vlaunch-hdmi.rules` triggers a player restart on a DRM connector change event, debounced so a receiver renegotiating does not restart it ten times. This is the fix for the box being powered on before the TV.

---

## 11. DEV MODE

The box will not be in front of you while you build. Support `VLAUNCH_DEV=1`, which:

- swaps the mpv video output to `--vo=null` and audio to `--ao=null`
- fakes the audio device list from a fixture file so `app/audio.py` logic is testable
- runs everything from the repo directory instead of `/opt/vlaunch`
- lets the web UI run with `uvicorn app.web:app --reload --port 7777`

Add `make dev`, `make lint`, `make test`. Python is checked with `ruff`, bash with `shellcheck`. Both clean before you call it done.

---

## 12. KNOWN TRAPS, HANDLE THEM EXPLICITLY

1. **Boot hang with no Ethernet.** Network wait units. Masked in the installer.
2. **Login prompt drawn over the video.** getty on tty1. Disabled in the installer.
3. **HDMI audio silent.** Wrong PCM, muted `IEC958`, or display not connected at player start. Covered by discovery, mixer sweep, and the hotplug rule.
4. **Black screen, no error.** mpv failed to get DRM master because something else holds the VT. Detect and log this specific case with a readable message instead of a stack trace.
5. **4K files stuttering.** Weak iGPU with software decode. Log the decode path at start so it is diagnosable, and mention in the README that 1080p H.264 is the safe format.
6. **Still too quiet at 100 percent.** Software cannot fix a low output level. Add an optional media preprocess helper: `ffmpeg` loudnorm applied once to an uploaded file, offered in the UI as "Boost audio", producing a new file rather than overwriting the original.
7. **Anyone on the LAN can reboot the box.** True by default. The token in config is the mitigation. Say so plainly in the README.

---

## 13. BRANDING

Do not pick branding. `brand_name` in config defaults to `SET_ME` and the header renders that string. No logo files, no colour scheme tied to any company, no footer credit line unless I give you one. I will tell you which brand goes on it and you will apply it then.

---

## 14. OUT OF SCOPE

No playlists, no scheduling, no multi zone sync, no remote management, no user accounts, no HTTPS, no auto updates, no Wi Fi setup, no transcoding pipeline. If you think one of these is essential, say why in one line and wait. Do not build it.

---

## 15. ACCEPTANCE CHECKLIST

Produce this as `README.md` too. Every line must pass on real hardware.

- [ ] Fresh Ubuntu Server install, `git clone`, `sudo ./install.sh` finishes with no errors
- [ ] Reboot with Ethernet unplugged, box reaches playback with no long boot delay
- [ ] With no media uploaded, the info screen shows hostname, IP and the port 7777 URL
- [ ] Web UI loads on a phone on the same LAN with the box otherwise offline
- [ ] Upload a 2 GB file, progress reports correctly, playback starts after Set active
- [ ] Video is full screen, no console text, no cursor, no login prompt visible
- [ ] Audio plays through HDMI at full level with no manual mixer work
- [ ] Unplug HDMI, plug into a different display, playback and audio recover
- [ ] Plug in a USB audio interface, Rescan shows it, selecting it works
- [ ] Pull the power mid playback, box boots straight back into the same video
- [ ] Reboot with no network cable at all, everything still works
- [ ] `install.sh` run a second time changes nothing and keeps the existing config
- [ ] `uninstall.sh` returns the box to a normal login prompt
