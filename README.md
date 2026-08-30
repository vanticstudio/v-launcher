# Vantic Video Launcher

A small PC that boots straight into one video, full screen, on loop, at full
volume, and stays that way for years. You manage it from a browser on your
phone or laptop.

Open source digital signage playback for small business, from **Vantic
Professional Services**. It runs on any PC or mini PC, new or old.

* No desktop, no login, no keyboard, no mouse.
* Boots to playback in seconds and recovers on its own after a power cut.
* Works with no internet at all once it is installed.
* A full management console on port 7777: media, playback, audio, network,
  storage and system.

---

## 1. What you need

**The computer.** Any 64 bit PC or mini PC with an HDMI output. An old office
desktop or a second hand Intel NUC is ideal. 2 GB of memory and 32 GB of disk is
plenty. Nothing fancy is required, and there is no graphics card requirement
beyond whatever is already on the board.

**The operating system.** Ubuntu Server, one of these two:

| Version | Notes |
| --- | --- |
| **Ubuntu Server 24.04 LTS** | Recommended. Supported until 2029. |
| Ubuntu Server 22.04 LTS | Also supported. |

Download the **Server** image from `ubuntu.com/download/server`. Not the Desktop
image. During the Ubuntu installer, choose the **minimized** installation when
it offers, tick **Install OpenSSH server**, and do not install any snaps. You
want a machine with no graphical desktop on it at all.

**On install day only:** an Ethernet cable. After that the box never needs a
network connection again, although keeping it on the network is what lets you
change the video without walking over to it.

---

## 2. Install

Three commands. Run them over SSH from another machine, or on the box itself at
a second console (press Ctrl+Alt+F2 and log in there).

```sh
sudo apt update && sudo apt install -y git
git clone <this repository> video-launcher
sudo ./video-launcher/install.sh
```

Replace `<this repository>` with the clone URL you were given. If you already
have the files on a USB stick, copy the folder onto the box and run
`sudo ./install.sh` from inside it instead.

The installer prints the console address in a large block at the end. Reboot
once and check the box comes back on its own.

> The installer refuses to run on `tty1`, because the player takes that console
> over and would kill the installer halfway through. Use SSH or Ctrl+Alt+F2.

Running `install.sh` again later is safe. It never touches your videos or your
settings.

### First run

1. Plug the HDMI cable into the television and turn the television on.
2. The screen shows the hostname and the console address in large type.
3. Open that address from a phone or laptop on the same network.
4. Drag a video onto the page, press **Set active**, and it starts playing.

---

## 3. The console

Seven sections down the left, and a scrolling tab strip on a phone.

**Overview** is the diagnostic page. The signal chain across the top shows all
four stages of playback at once: the file, the decoder, the display, and the
audio output, each with its own status lamp and live values. When a screen goes
quiet, this tells you which stage is at fault without a site visit. Below it,
**Capture** pulls the frame the television is showing right now, so you can see
what is on screen from anywhere.

**Media** takes a drag and drop or a file picker upload with a live progress bar
and transfer rate. Every clip gets a poster frame so the library is recognisable
at a glance. Select several at once to delete them together. Per clip you can
set it active, rename it, boost its audio, or delete it.

**Playback** sets how the video repeats:

| Mode | What happens |
| --- | --- |
| Loop forever | Restarts the moment it ends. The normal setting. |
| Repeat a set number of times | Plays through the given number of times, then holds the last frame. |
| Play once and hold | Runs once and freezes on the last frame. Never a black screen. |

The same page holds start muted, the idle address screen, and the hardware
decoding setting.

**Audio** lists every output the box can find, marks the ones that will not
open, and says whether an HDMI output actually has a display attached. Pick one
by hand or leave it automatic. The test tone offers to pause playback for a
moment if the video is holding the output.

**Network** switches between DHCP and a static address, sets the gateway, the
DNS servers and the hostname, and changes the port the console listens on. It
checks the settings before applying them, so a gateway on the wrong subnet is
caught before it takes the box off the network.

**Storage** shows where the space has gone, lists the drives, and can move the
whole media library onto a USB drive so a big library is not limited by a small
internal disk.

**System** holds the console name and access token, the service controls, the
journal, settings export and import, and a reset.

---

## 4. What the app is allowed to do to the box

This matters, so here it is in full.

The console runs as **`vlaunch`**, a system user with no login shell and no
password. The player runs as root, because taking the display on a bare console
needs it, but the player has no network connection of any kind. The part that is
exposed to your network is the unprivileged one.

### Things that need no privileges at all

`vlaunch` owns `/opt/vlaunch/media` and `/var/lib/vlaunch/config.json`, so
uploading, renaming, deleting and reorganising videos, reading disk usage, and
saving every setting all happen as an ordinary user. There is no privilege
escalation anywhere in the media path.

**The application directory belongs to root.** `/opt/vlaunch` is `root:root`
mode `0755` and the console user cannot create anything in it. That is load
bearing, not tidiness: the privileged helpers run Python from that directory,
which puts it first on the module search path, so any file the console could
drop there would be imported as root ahead of the standard library and every
allowlisted command would become a root shell. The console's own writable state
lives in `/var/lib/vlaunch` instead, with a symlink at `/opt/vlaunch/config.json`
so the documented path still works. The symlink sits in a directory only root
can write, so the console cannot repoint it.

**The runtime directory is split for the same reason.** `/run/vlaunch` is
`0750 root:vlaunch`: the console can read the player's state and connect to its
control socket, but it cannot create entries there. A directory it could write
would be a directory where it could replace a filename root writes to with a
symlink and have root truncate whatever it pointed at. Everything the console
writes goes in `/run/vlaunch/panel`, which it owns and root only ever reads,
and root opens those files with `O_NOFOLLOW`.

`vlaunch` is also a member of `video`, `render`, `audio`, `tty` and
`systemd-journal`, which is what lets it read the journal, drive the ALSA mixer
and play a test tone without any escalation.

### The exact root privileges, all nine of them

`/etc/sudoers.d/vlaunch` names nine exact commands with no wildcards and no
arguments the console can influence:

| Command | Why |
| --- | --- |
| `systemctl restart vlaunch-player.service` | apply a new video or setting |
| `systemctl start vlaunch-player.service` | resume after a test tone |
| `systemctl stop vlaunch-player.service` | free the audio output for a test tone |
| `systemctl --no-block restart vlaunch-web.service` | move the console to a new port |
| `systemctl reboot` | the Reboot button |
| `systemctl poweroff` | the Shut down button |
| `alsactl store` | keep the mixer levels across a reboot |
| `/opt/vlaunch/bin/apply-network.sh` | network settings |
| `/opt/vlaunch/bin/storage-helper.sh` | external drive management |

Run `sudo cat /etc/sudoers.d/vlaunch` on the box to check this for yourself.

### How the two helper scripts stay safe

Both take **no arguments**. That is deliberate: an argument is something the
network facing console could influence, so there are none.

The console writes what it wants into a request file in `/run/vlaunch`, then
runs the helper with an empty command line. The helper, running as root, reads
that request and validates every field again from scratch before acting on it.
Nothing the console sends can widen what the helper is able to do.

The helper scripts live in `/opt/vlaunch/bin`, owned by root inside a directory
owned by root, so the console user cannot modify them, move them aside, or put
its own script in their place.

### What the storage helper will and will not do

It **will** format a removable drive as ext4, move the media library onto one,
and move it back to internal storage.

It **will not** touch the disk the box boots from, ever. It refuses anything
that is not removable, anything mounted at `/`, `/boot` or `/boot/efi`, and
anything write protected. Partition tables are not editable from the console at
all, by design: an appliance on a shelf is the wrong place for a partition
editor. If you need to repartition a drive, do it with `fdisk` over SSH.

Every destructive action needs the device path typed out in full before it runs,
and the check is repeated as root inside the helper.

### Network safety

Applying a static address is checked before it is written. The console refuses a
gateway outside the subnet you gave, an address with no prefix, a prefix with no
usable addresses, and a setup with no DNS server. If `netplan` rejects the
generated file, the helper deletes it and puts the previous settings back.

The console writes exactly one file, `/etc/netplan/99-vlaunch.yaml`, and never
edits the ones the Ubuntu image shipped with. `install.sh` keeps a copy of the
original `/etc/netplan` in `/opt/vlaunch/.netplan-backup`, and `uninstall.sh`
removes the file the console wrote.

If you ever lock yourself out, the television always shows the current address
in large type on the idle screen. Failing that, SSH in and run
`sudo rm /etc/netplan/99-vlaunch.yaml && sudo netplan apply`.

### Access to the console itself

There is no HTTPS and no user accounts. By default anyone who can reach port
7777 can change the video, change the network settings, and shut the box down.
That is fine on a private wired network and not fine anywhere else.

Set an access token in **System** to require one. The token is stored in plain
text and sent in a cookie over plain HTTP, so treat it as a barrier against
accidents rather than against somebody already on the same wire. If the box is
somewhere it should not be trusted, put it on its own VLAN.

Separately from the token, the console refuses any write request a browser
labels as coming from another site. That stops a page somebody opens on the shop
network from quietly posting a shutdown at the box, which is possible even when
the attacker cannot reach port 7777 themselves. Scripts and `curl` on the LAN
are unaffected, because they do not send those headers at all.

---

## 5. Video formats

Accepted uploads: `.mp4 .mkv .mov .webm .avi .m4v`

**1080p H.264 is the safe choice** and plays on the widest range of hardware. A
weak Intel graphics chip will stutter on 4K, and on a box with a broken video
driver the player drops to software decoding, which is slower still. The
Overview page shows which decoder is actually in use, and the journal records it
at every start.

**Volume.** The mixer is opened all the way at every start and every playback
switch is unmuted, including the `IEC958` switches that silence HDMI on some
boards. Software gain stops at 100 because pushing past it clips and sounds
worse, not louder. If it is still quiet, turn up the television or the
amplifier. As a last resort, **Boost audio** runs a clip once through a loudness
pass and writes a new file beside the original. The original is never touched.

---

## 6. Settings reference

`/var/lib/vlaunch/config.json`, reachable as `/opt/vlaunch/config.json`

| Key | Meaning |
| --- | --- |
| `brand_name` | name in the console header and on the idle screen |
| `active_media` | filename inside `media/`, or null for the idle screen |
| `loop_mode` | `forever`, `count` or `once` |
| `loop_count` | how many times to play in `count` mode |
| `volume` | 0 to 100, applied at player start |
| `audio_mode` | `auto` picks a device every start, `manual` uses `audio_device` |
| `audio_device` | ALSA name such as `hw:0,3` |
| `audio_priority` | class order for auto, default `hdmi usb analog` |
| `hwdec` | decoder setting, leave on `auto` |
| `mute_on_boot` | start muted |
| `web_port` | console port, 1024 or above |
| `auth_token` | null means open on the network |
| `show_info_screen_when_idle` | false gives a black screen instead |
| `network` | interface, method, address, gateway and DNS servers |

Edit it by hand if you like, then `sudo systemctl restart vlaunch-player`. A
corrupt file is moved aside on the next read and the defaults are used, so a bad
edit cannot brick the box.

---

## 7. Troubleshooting

**Black screen, nothing obviously wrong.**
Open the Overview page. The signal chain names the stage that is failing. If the
player itself will not start, `journalctl -u vlaunch-player -n 50` prints a
plain sentence when it cannot take control of the display.

**Video plays, no sound.**
Open Audio. It shows which output is in use, which ones will not open, and
whether an HDMI output has a display attached. A disconnected HDMI output that
still enumerates is the classic cause. Pick one by hand and use the test tone.

**Sound stops after switching televisions.**
The player restarts on a display change, debounced by twenty seconds. If the
receiver takes longer than that to settle, press Restart player.

**Boot takes two minutes with no cable plugged in.**
The installer masks the network wait units and disables cloud init. If the box
was imaged after install, run `install.sh` again.

**The console is unreachable but the video is playing.**
That is the design. The two services are independent and killing the console can
never stop playback. Check `systemctl status vlaunch-web` over SSH.

**Uploads fail near the end.**
Free space. The console refuses anything that would not leave a gigabyte spare
and says so before the upload starts.

---

## 8. Development

The box will not be in front of you. `VLAUNCH_DEV=1` runs everything from the
repo directory, fakes the hardware from `tests/fixtures/`, and swaps the player
outputs for null sinks.

```sh
make venv     # build .venv with the dependencies plus ruff and pytest
make dev      # console on http://127.0.0.1:7777 with reload
make lint     # ruff over app and tests, shellcheck over every script
make test     # pytest
```

Point the fakes at a different machine with `VLAUNCH_AUDIO_FIXTURE`,
`VLAUNCH_NETWORK_FIXTURE` and `VLAUNCH_STORAGE_FIXTURE`. The fixtures cover an
Intel box with HDMI and analog outputs, an HDMI only box, a box with a USB audio
interface, a box with no working audio at all, a DHCP network, a static network,
and a machine with an NVMe system disk plus two USB sticks.

Everything the browser loads is in this repository. There are no fonts, scripts,
styles or images fetched from anywhere else, and a test enforces that.

---

## 9. Uninstall

```sh
sudo ./uninstall.sh
```

Puts `getty@tty1` back, unmasks the network wait units, restores the kernel
command line, releases any external media drive, removes the netplan file the
console wrote, and removes the services. Your videos and settings are kept. Add
`--purge` to remove those and the `vlaunch` user too. Reboot afterwards.

---

## 10. Acceptance checklist

Run these on real hardware. Nothing here can be proven from a laptop.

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

Console additions:

- [ ] Overview signal chain lights green on all four stages during normal playback
- [ ] Capture returns the frame that is actually on the television
- [ ] Repeat a set number of times plays exactly that many times and holds the last frame
- [ ] Switching from DHCP to a static address moves the console and the idle screen agrees
- [ ] Handing the interface back to DHCP recovers the box
- [ ] Changing the console port moves it and the old port stops answering
- [ ] A USB drive appears under Storage, and Use for media library moves the library onto it
- [ ] Moving the library back to internal storage returns every file
- [ ] The system disk is never offered under Storage
- [ ] Poster frames appear for every clip in the library

---

Built by **Vantic Professional Services**.
