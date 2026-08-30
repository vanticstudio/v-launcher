# CLAUDE.md

Standing rules for this repo. Read this before touching anything. The build spec is in `BUILD_PROMPT.md`.

---

## PROJECT

A headless video launcher appliance. Ubuntu Server with no desktop boots straight into full screen looping video playback at maximum volume, with a small web panel on port 7777 for uploading the file and picking the audio output. Installed by cloning this repo onto the box and running `install.sh`. Runs offline forever after install day.

Single purpose. Boring. Reliable. It gets plugged in and forgotten about.

---

## HOW I WANT YOU TO WORK

- Build the thing. Do not narrate what you are about to do at length, do not hand back scaffolding with TODOs in it.
- If a decision point comes up and the spec covers it, follow the spec. If the spec does not cover it, pick the simpler option, implement it, and note the choice in one line at the end.
- If something in the spec is wrong or will not work on the target, say so before building it. Do not silently work around it.
- Ask only when a wrong guess would waste real work. Otherwise assume and state the assumption.
- No praise, no filler, no summaries of code I can already read.

---

## TARGET ENVIRONMENT, ASSUME NOTHING ELSE

- Ubuntu Server 24.04 LTS, minimal, no X, no Wayland, no desktop
- x86_64, usually an Intel iGPU
- Video output through DRM/KMS only
- Audio through ALSA only. There is no PulseAudio and no PipeWire on this box. Do not write code that expects them.
- Ethernet on install day, then possibly no network for the rest of its life

---

## HARD RULES

1. **Nothing external at runtime.** No CDN, no web fonts, no remote API, no update check, no analytics. Every asset is in this repo. The box may never see the internet again after install.
2. **No display server assumptions.** If a solution needs X, Wayland, a session bus, or a logged in user, it is the wrong solution.
3. **Boot never waits on network.** Nothing in the player path may depend on a network target.
4. **Python 3 and bash only.** No Node, no Docker, no database, no message broker. State lives in a JSON file.
5. **Config writes are atomic.** Temp file in the same directory, then `os.replace`. A corrupt config bricks the appliance.
6. **The installer is idempotent** and never destroys an existing `config.json` or the media directory.
7. **Least privilege.** The web service runs as `vlaunch`, not root. Privileged actions go through a tight sudoers allowlist naming exact commands. No blanket sudo, ever.
8. **Fail loud in logs, fail quiet on screen.** Errors go to the journal with readable messages. The display shows video or the info screen, never a stack trace.

---

## STACK

- `mpv` for playback, DRM/KMS video output, ALSA audio output, IPC control socket at `/run/vlaunch/mpv.sock`
- `ffmpeg` and `ffprobe` for validation, the info screen, and optional loudness boost
- `alsa-utils` for discovery, mixer control and test tones
- FastAPI plus uvicorn for the web panel, Jinja2 templates, vanilla JS
- systemd for both services
- `jq` for config reads inside bash

---

## LAYOUT

Installed at `/opt/vlaunch`. Media at `/opt/vlaunch/media`. Config at `/opt/vlaunch/config.json`. Venv at `/opt/vlaunch/.venv`. Runtime at `/run/vlaunch`.

Two services: `vlaunch-player.service` and `vlaunch-web.service`. They are independent. Killing the web panel must never stop playback.

---

## CODE STANDARDS

**Python**

- Type hints on every function signature
- Standard library first, reach for a dependency only when it earns its place
- No bare `except`. Catch what you expect, log the rest with context
- Subprocess calls always get a timeout and always have stderr captured for logging
- `ruff` clean

**Bash**

- `set -euo pipefail` at the top of every script
- Quote every variable expansion
- `shellcheck` clean, no suppressions without a comment explaining why

**General**

- Small functions, obvious names, no cleverness
- Comments explain why, not what
- Any hardware quirk you work around gets a comment naming the quirk

---

## TESTING BEFORE YOU SAY IT IS DONE

- `ruff` and `shellcheck` pass
- The web app starts under `VLAUNCH_DEV=1` and every page and endpoint responds
- Audio discovery logic has unit tests against fixture output from `aplay -l` and `/proc/asound/cards`, including an HDMI only box, a USB interface box, and a box with no working audio at all
- Config load, save and recovery from a corrupt file are tested
- `install.sh` is checked for idempotence by reading it carefully, since it cannot be run here

Do not claim hardware behaviour is verified. Anything needing the real box goes in the acceptance checklist in `README.md` for me to run.

---

## COMMITS

Small, one concern each, plain message describing the change. No emoji, no co author trailers, no marketing language in commit bodies.

---

## BRANDING

The brand is **Vantic Professional Services**. `brand_name` ships as that string and stays customer settable, so a site can put its own name in the header. The product identity, the About panel and the README credit line are Vantic and do not change.

Beyond that, still never invent branding. No other company names, no invented logos, no invented URLs, no colour scheme tied to any other business.

---

## WRITING STYLE IN DOCS AND UI COPY

No hyphens or dashes in prose. Rephrase instead. This applies to the README, code comments, commit messages and every string shown in the web panel. Hyphens inside code are fine and expected, since flags, package names and filenames need them.

Keep documentation short and practical. Assume the reader is competent and in a hurry.

---

## OUT OF SCOPE

Playlists, scheduling, multi screen sync, remote fleet management, user accounts, HTTPS, auto updates, Wi Fi configuration, transcoding pipelines. If you believe one of these is genuinely required, say why in one line and stop. Do not build it.

Wired network configuration and external storage management were later asked for explicitly and are in scope. Wi Fi is still out: wireless adapters are shown in the console and never configured. Partition table editing is also out: the console formats a removable drive but never repartitions anything, and never touches the disk the box boots from.
