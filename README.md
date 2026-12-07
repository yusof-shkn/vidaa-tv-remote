# vidaa-tv-remote

Control a Hisense VIDAA TV from a Linux computer over your home network. Press keys, open apps, change
input and volume, and type into YouTube, Netflix and VIDAA search with your real keyboard. It works the
way the official VIDAA phone app does: no casting, no screen mirroring, no root on the TV.

- **`tv` command**: `tv key up ok`, `tv app youtube`, `tv input hdmi1`, `tv vol 15`, `tv type real madrid`.
- **Full-screen keyboard remote**: one key opens it. Letters you type appear in the TV's search box;
  arrows, Enter and Esc move around; Ctrl shortcuts open apps, change volume and more.
- **Always connected**: a small background service keeps one paired connection open. Key presses are
  instant, it finds the TV again when its IP address changes, and it renews the login on its own.
- **Waybar button** (optional): shows whether the TV is on. Click it for the remote, scroll for volume,
  right-click for power.
- **TV eyes** (optional): a phone camera pointed at the TV sends pictures to the computer, so you (or an
  AI assistant) can see the screen while driving the TV from the keyboard.

There is a companion [Claude Code skill](https://github.com/yusof-shkn/vidaa-tv-skill) that teaches
Claude to check and drive the TV with this tool.

## How it works

VIDAA TVs run an MQTT server on port 36669 (TLS) for the phone app. `tv pair` connects the way the
phone app does: the TV shows a 4-digit code and you type it in. The TV then issues a login token.

```
 tv key / tv type / remote window ──Unix socket──▶ tvremote service ──MQTT over TLS──▶ TV :36669
                                                   (systemd, user)
```

The service (`tv daemon`) holds the connection. Every other `tv` command talks to it through a Unix
socket in `$XDG_RUNTIME_DIR`, so nothing reconnects per key press.

## Requirements

- Linux with systemd (user services), Python 3.10 or newer, `curl`, `openssl`, `ping` and `ip`.
- The computer and the TV on the same network.
- Optional: `kitty` (remote window), `rofi` (app and input pickers in the remote), Waybar, Hyprland.

## Install

```sh
git clone https://github.com/yusof-shkn/vidaa-tv-remote ~/Projects/vidaa-tv-remote
~/Projects/vidaa-tv-remote/install.sh
```

The installer:
- makes a Python environment in `~/.local/share/tvremote` (with `paho-mqtt`);
- downloads the VIDAA client certificate from [vidaa-control](https://github.com/tombabolewski/vidaa-control)
  (the TV only talks to clients that present it);
- links `tv` and `tv-remote-window` into `~/.local/bin`;
- installs the two systemd user services.

It links rather than copies, so keep the folder where it is. Running it again is safe.

Then connect to the TV:

1. On the TV, open Settings > Connection > Network Information and note the IP address.
2. Run `tv setup 192.168.1.50` with that address. It saves the TV's address and MAC.
3. Run `tv pair`. Type the 4-digit code the TV shows (you have about 30 seconds).

After pairing, the service starts and runs at every login. Check it with `tv status`.

## Commands

| Command | What it does |
| --- | --- |
| `tv status` | Connected or not, what the TV shows, the volume |
| `tv key up up ok` | Press remote keys: `up down left right ok back home menu exit info power mute volup voldown chup chdown play pause stop ff rew red green yellow blue 0`–`9` |
| `tv type lion king` | Type into the TV's focused search box. `--enter` presses Enter after; `--delete N` deletes N letters first |
| `tv app youtube` / `tv apps` | Open an app by name / list the apps |
| `tv input hdmi1` / `tv inputs` | Switch input / list inputs |
| `tv vol up`, `tv vol 15`, `tv mute` | Volume |
| `tv power` | Standby on/off. If the TV is unreachable it sends a Wake-on-LAN packet |
| `tv info` | Model, software version, network |
| `tv remote` | The full-screen keyboard remote (in the current terminal) |
| `tv setup <ip>` | First run, or when the TV got a new address (keeps the pairing) |
| `tv pair` | Pair again (needed if the TV forgets this computer) |
| `tv watch --wait 5` | Print what the TV sends (for debugging) |
| `tv raw <topic> [payload]` | Publish a raw MQTT message (`{c}` is replaced by the client id) |

## The keyboard remote

`tv-remote-window` opens `tv remote` in a full-screen kitty window. Bind it to a key (see
[extras/hyprland.lua](extras/hyprland.lua)).

| Key | Action |
| --- | --- |
| letters, digits, space | type into the TV's search box |
| Backspace / Ctrl+U | delete a letter / delete everything you typed |
| Enter | submit a VIDAA search; with nothing typed, OK |
| arrows, Esc | move, back |
| Ctrl+H, End, Ctrl+G | home, close a menu, settings |
| Ctrl+Y / N / S / T | YouTube, Netflix, Spotify, TV channels |
| Ctrl+A, Ctrl+E | pick any app, pick an input (needs rofi) |
| Ctrl+↑ / Ctrl+↓, Ctrl+X | volume up / down, mute |
| PgUp / PgDn | channel up / down |
| Ctrl+Space, Ctrl+← / → | play/pause, rewind / forward |
| Ctrl+P | power |
| Ctrl+Q | close the remote |

## Typing into apps

The phone app types by sending one message per character, `Lit_<character>`, to
`/remoteapp/tv/remote_service/<client>/actions/input`. Space, delete and Enter are the words `Lit_SPACE`,
`Lit_BACKSPACE` and `Lit_ENTER`. The text goes into whatever search box has the focus, including inside
YouTube and Netflix.

Things to know:
- Select the search box on the TV first. In YouTube and Netflix, open their search screen.
- YouTube and Netflix show results while you type. Pick one with the arrows. Enter there would press
  the focused on-screen key and add a letter, so the remote doesn't send it.
- In YouTube, deleting in an empty box acts as Back. Ctrl+U in the remote deletes exactly what you typed,
  no more, so it never backs out of the app.
- `txtinputdata` and `bwsinputdata`, which most open-source VIDAA projects use, do nothing on the firmware
  tested here. Neither do `KEY_A`-style key presses.

## Seeing the TV screen (TV eyes)

The TV can't send screenshots over this protocol, so a phone camera does the seeing:

1. Run `systemctl --user start tveyes`. It serves a page on port 8081 (HTTPS, self-signed certificate).
   Your firewall must allow that port from the phone, for example `sudo firewall-cmd --add-port=8081/tcp`.
2. On the phone, open `https://<computer-ip>:8081` and accept the certificate warning. Tap
   **Start camera** and stand the phone facing the TV.
3. The newest picture is always at `$XDG_RUNTIME_DIR/tvcam/latest.jpg`.
   `~/.local/share/tvremote/look.sh [keys…]` presses the keys and waits for the screen to settle. It then
   saves a fresh, smaller picture and prints its path.

With an Android phone you can use `tools/tvcam.sh start` instead. It streams the camera over adb with
scrcpy.

## Desktop extras

- Waybar: [extras/waybar-module.jsonc](extras/waybar-module.jsonc). Add `custom/tv` to a module list and
  style `#custom-tv.off` as you like.
- Hyprland: [extras/hyprland.lua](extras/hyprland.lua) (Lua config; a note for older `.conf` setups).

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `tv status` says not connected | Is the TV on? The service retries on its own. In standby, `tv power` sends Wake-on-LAN. Logs: `journalctl --user -u tvremote -n 30` |
| Log says "TV refused the login" | Run `tv pair` again |
| TV got a new IP address | The service finds it again by MAC. If it doesn't, run `tv setup <new-ip>` |
| Typing does nothing | Make sure a search box has the focus on the TV. In YouTube and Netflix, open their search screen first |
| Remote window isn't full screen | Add the window rule for class `tv-remote` |

## Tested on

A Hisense 43A6 series (43A60LEVS), VIDAA, software V0000.09.60A.Q0707. Other VIDAA TVs that work with
the phone app should work too; the typing method may differ on other firmware.

## Credits

- Login, topics and certificates: [tombabolewski/vidaa-control](https://github.com/tombabolewski/vidaa-control)
  and [Empi9245/Sidee](https://github.com/Empi9245/Sidee) (both MIT).
- The `Lit_` typing method comes from the Hisense RemoteNOW phone app's behaviour.

Not affiliated with Hisense or VIDAA. Use it on your own TV.

## License

[MIT](LICENSE)
