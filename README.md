<p align="center"><img src="docs/banner.png" alt="MeshTerm" width="100%"></p>

# MeshTerm: a desktop-monitor MeshCore terminal for Raspberry Pi + ESP32 or NRF Node via USB

The Pi boots straight into a full-screen MeshCore chat app on a standard HDMI monitor. The boot skips any services the app doesn't need. The Node does the radio work, and the Pi gives you the monitor and keyboard.

MeshTerm has three interfaces. The **dashboard** is a modern graphical screen for keyboard and mouse, and new installs start in it. **Classic** (MeshTerm Lite) is a small, fast graphical screen for slow, low-memory Pis such as the Pi Zero. The **text** interface is the original compact chat screen. Type `/ui dashboard`, `/ui classic` (or `/ui lite`) or `/ui text` in the message box to switch; the Pi remembers your choice.

![MeshTerm dashboard, Home screen](docs/dashboard.png)

## Dashboard
The dashboard draws straight to the monitor with pygame, with no desktop. It has six screens, each opened with a key or from the icon rail on the left:

| Key | Screen |
|---|---|
| F1 | **Home**: tiles for the clock, battery, signal, messages, a node radar, nodes, radio, traffic and the Pi |
| F2 | **Chat**: conversation list, message bubbles with SNR and hop count, delivery marks, message box |
| F3 | **Nodes**: every known node in a table. Click a column to sort; click a node to message it, reset its route, share it or remove it. **+ Add contact** and **My contact card** are at the top |
| F4 | **Map**: full-size OpenStreetMap with every node that shares a location. Drag to pan, wheel to zoom |
| F5 | **Radio**: settings, signal and packet counts. **Edit node settings** changes the name, region/frequency, bandwidth, SF, CR, TX power, location (and whether adverts share it), auto-add, path hash size and ACKs |
| F6 | **System**: Pi status, switch to classic, reboot, shut down, exit to a shell |

Other keys: Ctrl+A sends an advert, F12 saves a screenshot, and the mouse works on everything.

**Contacts.** By default the radio adds every node it hears. To pick them yourself, open Nodes > **+ Add contact** and turn **Auto-add** off: nodes you hear then wait in "Heard nearby" until you click **Add**. To swap contacts in person, open **My contact card**: the MeshCore phone app can scan its QR code (⋮ > Add Contact > Scan QR Code). Another MeshTerm can add you by typing `/add` followed by your card text.

**Settings that stick.** Name, TX power, location and auto-add are stored on the radio itself. Region/frequency, path hash and ACK choices are also saved in `/var/lib/meshterm/settings.conf` and re-applied every time the radio connects (delete that file to go back to `/etc/meshterm.conf`).

**Offline maps:** on the Map screen, click **Offline maps**. Pick a region (the area on screen, a whole state, the West Coast, Western US or the whole USA) and a detail level, see the estimated size and free space, then click **Download**. Downloads run in the background, can be paused, and resume after a restart. A small world overview map is added with your first region. Rough sizes at street level: a city 50-300 MB, California about 2 GB, the lower 48 states about 27 GB; "Town level" is about 7× smaller. The exact size is measured before anything is downloaded. Downloaded areas show crisp street maps with place names and need no internet. Map data © OpenStreetMap contributors, tiles from Protomaps.

If the dashboard can't start (for example no monitor at boot), the Pi falls back to a lighter interface by itself.

## Classic interface (MeshTerm Lite)
Classic is a small, fast screen in the style of an early-90s desktop, built for slow, low-memory Pis (Pi Zero and similar). It uses the same radio core as the dashboard (messaging, contacts, updates), but draws a fixed 640x400 picture that is stretched to the monitor, with one bitmap font, no map tiles, blur or animation, and it redraws only when something changes. Mouse and keyboard both work. Switch with `/ui classic` (or `/ui lite`), and back with `/ui dashboard`.

![MeshTerm Lite, Home screen](docs/lite.png)

## Text interface
The text screen has three panes: conversations on the left, the chat in the middle, and node and contact details on the right. Senders are color-coded, timestamps and names line up in columns, and each new day gets a divider. A function-key bar stays at the bottom. The right pane hides itself when the screen is under 140 columns wide.

```
  MeshTerm   My T-Term   [RADIO LINKED]                                      Sat Dec 05  11:11
 CHANNELS (2)            │ @Example Node 2   - direct message, 2 messages     │ THIS NODE
  #Public                │                                                    │ Name      My T-Term
  #Local                 │                                                    │ Radio     linked
                         │                                                    │ Battery   4.11V
 DIRECT (3)              │                                                    │ Contacts  3
  @Example Node 2        │                                                    │
  @Ai Bot                │                                                    │ SELECTED
  @Local Room            │ ------------- Sat Dec 05 2026 -------------        │ Name      Example Node 2 
                         │ 11:10  Example Node 2   you on tonight?            │ Route     2 hop(s)
                         │ 11:11               me  yep, heading out [ok]      │ Heard     4 min ago
─ Connected ─────────────────────────────────────────────────────── To: @Example Node 2  ─
 Message > _                                                                         0/140
──────────────────────────────────────────────────────────────────────────────────────────
 Enter Send   Tab Next   S-Tab Prev   PgUp/Dn Scroll   Esc Clear   F1 Help   F2 Advert   F10 Power
```

## What you need
- A Raspberry Pi 3B (or 3B+) and a good 5V 2.5A supply. When the radio transmits it draws a burst of current, and a weak supply can brown out the Pi.
- A MeshCore radio - Heltec V3/V4, RAK4631 / WisMesh, or another ESP32/nRF52 board - flashed with MeshCore **Companion Radio (USB)** firmware. That's different from the openHop modem firmware. Flash it at https://flasher.meshcore.co.uk.
- Any desktop LCD monitor on HDMI (DVI and VGA work through an adapter), plus a USB keyboard.

## Text size
The Pi has no desktop, so the monitor shows the Linux text console, and the console font sets how big everything is. The installer uses Terminus **12x24** by default. Change it with `--font`:

| Font | Grid on a 1920x1080 monitor | Grid on a 1280x1024 monitor | Feel |
|---|---|---|---|
| 8x16 | 240 x 67 | 160 x 64 | Small text, most history on screen |
| **12x24** (default) | **160 x 45** | 106 x 42 | Comfortable at desk distance |
| 16x32 | 120 x 33 | 80 x 32 | Large, readable from across a room |

To change the size after installing: `sudo dpkg-reconfigure console-setup`, or re-run `sudo ./install.sh --font 16x32`.

## One-time radio setup
MeshTerm uses whatever is stored on the radio: its name, its radio preset (frequency, SF and BW for your region), its channels and its contacts. Set these once from the MeshCore web app (app.meshcore.nz, connected over USB serial in Chrome) or with `meshcore-cli`. Then plug the Heltec into the Pi.

## Install
1. Use Raspberry Pi Imager to write **Raspberry Pi OS Lite** (Bookworm) to an SD card. In the Imager settings, set the user, Wi-Fi and SSH.
2. Copy this folder to the Pi and run:
   ```
   cd meshterm
   sudo ./install.sh
   sudo reboot
   ```

### Installer options
| Option | Effect |
|---|---|
| `--font 8x16` / `16x32` | Console font size (see the table above) |
| `--offline` | Also turns off Wi-Fi, networking and SSH. Fastest boot, fully standalone |
| `--keep-bt` | Leaves Bluetooth on. Use this for a Bluetooth keyboard |
| `--ui classic` | Start in the classic text interface instead of the dashboard |
| `--readonly` | Read-only SD card, so you can pull the power safely. Message history then resets on every reboot |
| `--uninstall` | Puts back the normal login console |

## What the installer changes
- **App**: installs to `/opt/meshterm` with its own Python venv and the `meshcore` library. It runs as a locked-down `meshterm` user.
- **Boot**: a systemd service owns tty1 in place of the login prompt and restarts on its own if it ever crashes. The default target is multi-user, so no desktop ever loads.
- **Quiet boot**: no rainbow splash, boot messages moved to tty3, no Pi logo, no boot delay, and no screen blanking, so the monitor stays on.
- **Services turned off**: Bluetooth, avahi, triggerhappy, ModemManager, CUPS, the apt/man-db timers, the swapfile, udisks, the desktop login (if present) and wait-online. Logs are kept in RAM.
- **Radio name**: a udev rule makes the radio (Heltec, RAK, Seeed...) show up as `/dev/meshradio`. If you unplug it and plug it back in, MeshTerm reconnects by itself.

## Text interface keys
| Key | Action |
|---|---|
| Enter | Send |
| Tab / ↓, Shift-Tab / ↑ | Next / previous conversation |
| PgUp / PgDn | Scroll history |
| Esc | Clear the input line |
| F1 | Help |
| F2 | Send a flood advert |
| F5 | Reload contacts and channels |
| F10 | Power menu: shut down, reboot, or exit to a login shell |

### Commands (type them in the message box)
| Command | Action |
|---|---|
| `/join #test` | Join a hashtag channel. The key comes from the name, so everyone who joins `#test` ends up on the same channel. Names are lowercased. |
| `/join name KEY` | Join a private channel with its 32-hex-digit key |
| `/leave` | Leave the channel you have open (or `/leave #test`). Public can't be removed |
| `/ui dashboard` / `/ui classic` / `/ui text` | Switch interface (remembered across reboots) |
| `/name New Name` | Rename this node |
| `/add meshcore://…` | Add a contact from a contact card or a `contact/add` link |
| `/autoadd on` / `off` | On: the radio adds every node it hears. Off: you pick them on the Nodes screen |
| `/channels` | Show which of the radio's channel slots are in use |
| `/help` | Help |

To send a message that really starts with `/`, type `//`.

Delivery marks on your DMs: `[..]` sending, `[ok]` acknowledged, `[?]` no acknowledgment, `[FAIL]` not sent. Channel messages don't get acknowledgments.

## Files
- Settings: `/etc/meshterm.conf` (interface, port, radio preset, time sync, room servers, message length)
- Offline maps: `/var/lib/meshterm/maps` (older saved tiles: `/var/lib/meshterm/tiles`)
- History: `/var/lib/meshterm/history.jsonl`
- Log: `/var/lib/meshterm/meshterm.log`
- To get back to the app from a shell: `sudo systemctl start meshterm`

## License

MeshTerm is source-available, not open source. You may read the code and run MeshTerm on your own devices, but you may not copy, redistribute, sell or make derivative versions of it. See the LICENSE file for the full terms. Versions up to 1.8.165 were published under the MIT License.
