# PipeWire Soundboard

Play clips in voice chat, keep a separate listening volume and save the last few seconds of application audio. The soundboard runs on demand in a Hyprland session. It uses a systemd user service and a click-through Quickshell overlay.

**Compatibility** · Linux with PipeWire, pipewire-pulse, WirePlumber, a stereo microphone and a stereo output. The original implementation was used on CachyOS with a HyperX QuadCast 2. This portable revision has offline tests. Live testing on different devices is still needed.

## How it works

The service sends your current microphone to a virtual mixer. Clips from mpv go to a second sink with two independent routes. One sends audio to the mixer and the other to your headphones. Voice chat sees the mix as `sb_virtual_mic`. The service checks both stereo channels before changing your default input.

The recorder follows the focused application while idle, keeping up to five seconds of audio in memory. Starting a recording locks onto that application until you stop. It matches playback streams by process and child processes, so tabs or windows sharing a process can be captured together. It does not record the microphone directly.

## First run

Use a normal user account in a Hyprland terminal. You need Python 3.10+, Hyprland with Lua bindings and `hyprctl eval`, Quickshell (`qs`), mpv, systemd user services, `pactl`, `pacat`, `pw-dump`, `pw-link`, `pw-record` and `stdbuf`. No Python packages are required.

**Already using an earlier soundboard?** Run the offline tests from the checkout. The installer refuses to overwrite an existing executable, editor or unit. Do not remove a working installation just to test this release. Use a separate Linux user session for live testing.

Select your intended stereo microphone and headphones as defaults, then run these commands from the repository root.

```bash
python3 -m unittest discover -s tests -b
python3 soundboard.py doctor
python3 soundboard.py install
```

The installer creates `~/.local/bin/soundboard`, its `sbedit` symlink and `~/.config/systemd/user/soundboard.service`. It reloads the systemd user manager. It does not enable autostart. Make sure `~/.local/bin` is on your PATH.

```bash
soundboard on
soundboard status
sbedit 1 ~/Music/example.wav --bank 1
soundboard play 1
soundboard off
```

Substitute a real audio file. Test before joining a call. While the board is on, clips go to the virtual microphone and may be heard by anyone using that input. Use `sbedit 1 --play` for a local preview.

## Controls

| Keypad | Command | Action |
| --- | --- | --- |
| 1–9 | `soundboard play 1` through `9` | Play a slot from the active bank |
| Enter / + | `soundboard bank 1` or `2` | Select a bank |
| 0 | `soundboard stop` | Stop clips |
| Decimal | `soundboard pause` | Pause or resume playback |
| Multiply | `soundboard mic` | Toggle the voice route while clips keep playing |
| Minus | `soundboard record` | Start or finish a recording |
| Divide | `soundboard latest` | Play the latest recording |

Each key is bound with all 16 combinations of Shift, Ctrl, Alt and Super. Those shortcuts can conflict with existing bindings while active. Run `soundboard off` to release them. The service uses fixed keypad codes.

- `sbedit` lists both nine-slot banks. Use `sbedit 3 --bank 2 --clear` to clear one assignment.
- `soundboard volume 60` sets the clip level in the mix. `soundboard local 30` sets the listening level. Both accept 0–100.
- `soundboard record-stop` finishes a take without starting another. Recordings use 48 kHz stereo 16-bit WAV. The archive is in `~/Music/recordings`. A successful take replaces `~/Music/bin/latest.wav`. Empty or silent takes leave the previous clip intact.
- The microphone shortcut controls the loopback. Muting the virtual microphone instead silences the entire mix. If the physical input was muted at startup, the first master unmute can release that inherited mute. Shutting down with the master muted can leave the physical input muted.

## Device settings

By default the service uses the default input and the display focused at startup. To keep the overlay on a particular screen, create `~/.config/soundboard/devices.json` with the output name from `hyprctl monitors`.

```json
{"monitor": "DP-1"}
```

Optionally add a `microphone` string with the exact source name from `pactl get-default-source`. This pins the expected input. Startup refuses a different default. Apply changes with `soundboard restart`. Keep device names and clip assignments private.

## Troubleshooting and removal

- Run `soundboard doctor` while off to check binaries, input and display. Run `soundboard status` while on to check routes and bindings.
- If stereo verification fails, check `pw-link -l`. The routing check expects FL/FR capture and playback ports. Mono microphones or renamed ports may fail.
- For capture, start audio in the focused application first. Some applications send audio from unrelated processes and cannot be matched.
- Inspect `journalctl --user -u soundboard.service -n 60` locally. Redact device names, window titles and paths before sharing logs.
- `soundboard reset` stops the service and retries cleanup. Cleanup checks saved module IDs and arguments before unloading them.
- `soundboard uninstall` stops the service and removes the executable, matching symlink and service. Settings and audio files are retained.

## Development

The single Python entry point embeds the service and QML so the installed program needs no source checkout. The command-line client communicates with the service over a Unix socket. File locks and atomic replacement protect clip assignments and volume settings.

Run `python3 -m unittest discover -s tests -v` for offline tests. See [live checks](TESTING.md) for the hardware checklist. This project was developed with AI assistance.
