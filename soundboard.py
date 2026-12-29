#!/usr/bin/env python3
"""On-demand clip playback and focused application capture for Hyprland."""

import json
import os
from pathlib import Path
import subprocess as sp
import sys
import time
import socket
import threading
import shutil
import argparse
import fcntl
import tempfile
import re
import select
import shlex
from collections import Counter
import signal
import wave
import uuid
from datetime import datetime
from contextlib import contextmanager

MIC = ""  # Resolved before routing and persisted for service cleanup.
VIRTUAL = "sb_virtual_mic"
MIX = "sb_mixer"
MODULES = [
    (
        "module-null-sink",
        "sink_name=sb_mixer",
        "sink_properties=device.description=SB_Mixer",
        "rate=48000",
        "channels=2",
    ),
    (
        "module-loopback",
        "source=" + MIC,
        "sink=sb_mixer",
        "latency_msec=20",
        "source_dont_move=true",
        "sink_dont_move=true",
        "sink_input_properties=sb.role=mic",
    ),
    (
        "module-remap-source",
        "master=sb_mixer.monitor",
        "source_name=" + VIRTUAL,
        "source_properties=device.description=Mic_Plus_Soundboard",
    ),
]
HOME = Path.home()
BIN = HOME / ".local/bin/soundboard"
UNIT = HOME / ".config/systemd/user/soundboard.service"
STATE = (
    Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    / "soundboard-routing.json"
)
SERVICE = """[Unit]
Description=PipeWire soundboard audio routing
After=pipewire-pulse.service wireplumber.service
PartOf=graphical-session.target

[Service]
Type=notify
NotifyAccess=all
KillMode=control-group
ExecStart=%h/.local/bin/soundboard _start
ExecStopPost=%h/.local/bin/soundboard _clean
TimeoutStartSec=40
TimeoutStopSec=40
UMask=0077
"""


SOCK = STATE.with_name("soundboard-control.sock")
CLIPS = "sb_clips"
MODULES += [
    (
        "module-null-sink",
        "sink_name=sb_clips",
        "sink_properties=device.description=SB_Clips",
        "rate=48000",
        "channels=2",
    ),
    (
        "module-loopback",
        "source=sb_clips.monitor",
        "sink=sb_mixer",
        "sink_input_properties=sb.role=send",
        "latency_msec=20",
        "source_dont_move=true",
        "sink_dont_move=true",
    ),
    (
        "module-loopback",
        "source=sb_clips.monitor",
        "sink_input_properties=sb.role=local",
        "latency_msec=30",
        "source_dont_move=true",
    ),
]


def route(role):
    inputs = json.loads(pa("--format=json", "list", "sink-inputs"))
    matches = [
        str(x["index"]) for x in inputs if x.get("properties", {}).get("sb.role") == role
    ]
    if len(matches) == 1:
        return matches[0]


VOLUMES = HOME / ".config/soundboard/volumes.json"
DEFAULTS = {"send": 60, "local": 30}


def read_levels():
    try:
        values = json.loads(VOLUMES.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return DEFAULTS.copy()
    if (
        not isinstance(values, dict)
        or values.keys() != DEFAULTS.keys()
        or any(type(n) is not int or not 0 <= n <= 100 for n in values.values())
    ):
        raise ValueError(
            f"Invalid volume settings in {VOLUMES}. Expected send and local integers 0–100."
        )
    return values


def level_text(values):
    return f"Clip levels | Send {values['send']}% | Local {values['local']}%"


def level_lock():
    VOLUMES.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return VOLUMES.with_suffix(".lock").open("a")


def apply_level(role, level):
    index = route(role)
    if index is None:
        raise RuntimeError(f"No unique {role} clip route. Try soundboard restart.")
    pa("set-sink-input-volume", index, f"{level}%")


def levels():
    for role in DEFAULTS:
        wait_until(lambda: route(role), "Cannot identify clip route: " + role)
    with level_lock() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for role, level in read_levels().items():
            apply_level(role, level)


def volume_command(role, arg):
    if arg is None:
        print(level_text(read_levels()))
        return
    if not arg.isascii() or not arg.isdecimal() or int(arg) > 100:
        raise ValueError("Use a whole percentage from 0 to 100.")
    with level_lock() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        values = read_levels()
        old = values[role]
        values[role] = int(arg)
        live = SOCK.exists()
        if STATE.exists() and not live:
            raise RuntimeError(
                "Audio routing is changing. Retry once startup or shutdown finishes."
            )
        if live:
            apply_level(role, values[role])
        try:
            atomic(VOLUMES, (json.dumps(values, indent=2) + "\n").encode(), 0o600)
        except OSError:
            if live:
                apply_level(role, old)
            raise
        print(
            level_text(values) + (" (applied and saved)" if live else " (saved for next start)")
        )


EDIT = BIN.with_name("sbedit")
BANKS = HOME / ".config/soundboard/banks.json"
NUMBERS = tuple("123456789")
BOARDS = ("1", "2")


def read_banks():
    try:
        data = json.loads(BANKS.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"1": {}, "2": {}}
    if not (
        isinstance(data, dict)
        and set(data) == set(BOARDS)
        and all(
            isinstance(slots, dict)
            and all(
                k in NUMBERS and isinstance(v, str) and os.path.isabs(v) and chr(0) not in v
                for k, v in slots.items()
            )
            for slots in data.values()
        )
    ):
        raise ValueError(f"Unexpected format in {BANKS}. Original file retained.")
    return data


def atomic(path, content, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(content)
            handle.flush()
            os.fchmod(handle.fileno(), mode)
            os.fsync(handle.fileno())
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def clip(bank, slot):
    path = read_banks()[bank].get(slot)
    if not path:
        raise ValueError(
            f"Bank {bank} slot {slot} is empty. Assign with sbedit {slot} FILE --bank {bank}"
        )
    if not Path(path).is_file():
        raise ValueError("Missing clip: " + path)
    return path


def edit():
    parser = argparse.ArgumentParser(
        prog="sbedit", description="List or change soundboard assignments."
    )
    parser.add_argument("slot", nargs="?", choices=NUMBERS)
    parser.add_argument("file", nargs="?")
    parser.add_argument("--bank", choices=BOARDS)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--clear", action="store_true")
    group.add_argument(
        "--play", action="store_true", help="Preview on the current listening device"
    )
    a = parser.parse_intermixed_args()
    if (a.clear or a.play) and (not a.slot or a.file is not None):
        parser.error("--clear and --play require a slot without a file")
    current = ask("current") if SOCK.exists() else "1"
    if current not in BOARDS:
        raise RuntimeError("Unknown bank from running controller")
    bank = a.bank or current
    if a.play:
        path = clip(bank, a.slot)
        sink = pa("get-default-sink")
        if not sink or sink in (MIX, CLIPS):
            raise RuntimeError("Select headphones or speakers before previewing.")
        sp.run(
            [
                "mpv",
                "--no-config",
                "--no-video",
                "--audio-device=pulse/" + sink,
                "--volume=30",
                "--",
                path,
            ],
            check=True,
        )
        return
    if a.clear or a.file is not None:
        if not a.clear:
            path = Path(a.file).expanduser().absolute()
            if not path.is_file() or not os.access(path, os.R_OK):
                raise ValueError(f"Cannot read clip: {path}")
        BANKS.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with BANKS.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = read_banks()
            if a.clear:
                data[bank].pop(a.slot, None)
            else:
                data[bank][a.slot] = str(path)
            atomic(
                BANKS,
                (
                    json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
                ).encode(),
                0o600,
            )
    data = read_banks()
    for b in ((bank,) if a.bank or a.slot else BOARDS):
        print(f"Bank {b}" + (" (active)" if b == current and SOCK.exists() else ""))
        for slot in ((a.slot,) if a.slot else NUMBERS):
            value = data[b].get(slot)
            flag = " [missing]" if value and not Path(value).is_file() else ""
            print(f"  {slot}  {value or '[empty]'}{flag}")


SESSION = STATE.with_name("soundboard-hypr-session")
BOUND = STATE.with_name("soundboard-bound-session")
KEYS = {
    code: "play " + str(n) for n, code in enumerate((87, 88, 89, 83, 84, 85, 79, 80, 81), 1)
}
KEYS.update(
    {
        82: "record",
        106: "latest",
        90: "stop",
        91: "pause",
        104: "bank 1",
        86: "bank 2",
        63: "mic",
    }
)
TAG = "PipeWire Soundboard "
REMOVE = """if _pipewire_soundboard_keys then for _,b in ipairs(_pipewire_soundboard_keys) do b:unbind() end end _pipewire_soundboard_keys=nil"""

MODIFIERS = tuple(
    "".join(
        name + " + "
        for i, name in enumerate(("SHIFT", "CTRL", "ALT", "SUPER"))
        if mask & (1 << i)
    )
    for mask in range(16)
)


def lua_bind():
    entries = ",".join('{%d,"%s"}' % (code, action) for code, action in KEYS.items())
    exe = json.dumps(shlex.quote(str(BIN)) + " ", ensure_ascii=False)
    prefixes = "{" + ",".join(map(json.dumps, MODIFIERS)) + "}"
    return (
        REMOVE
        + " _pipewire_soundboard_keys={} for _,m in ipairs("
        + prefixes
        + ") do for _,k in ipairs({"
        + entries
        + "}) do "
        'local b=hl.bind(m.."code:"..k[1],hl.dsp.exec_cmd(' + exe + "..k[2]),"
        '{description="PipeWire Soundboard "..m..k[2]}) '
        "table.insert(_pipewire_soundboard_keys,b) end end"
    )


calls = Counter()


def session_path(sig):
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", sig):
        raise RuntimeError("Run soundboard on in your Hyprland terminal.")
    return STATE.parent / "hypr" / sig / ".socket2.sock"


def hypr(sig, *args):
    calls["hyprctl"] += 1
    session_path(sig)
    return sp.check_output(
        ["hyprctl", *args],
        env=dict(os.environ, HYPRLAND_INSTANCE_SIGNATURE=sig),
        timeout=5,
        text=True,
    ).strip()


def owned_keys(sig):
    return [
        b
        for b in json.loads(hypr(sig, "-j", "binds"))
        if (b.get("description") or "").startswith(TAG)
    ]


def bind_keys(sig):
    BOUND.write_text(sig)
    response = hypr(sig, "eval", lua_bind())
    bindings = owned_keys(sig)
    if len(bindings) != len(MODIFIERS) * len(KEYS) or {b["description"] for b in bindings} != {
        TAG + m + x for m in MODIFIERS for x in KEYS.values()
    }:
        raise RuntimeError(
            "Could not verify 256 keypad bindings. Hyprland returned: " + response
        )
    print("Hyprland: 16 numpad keys active with 16 modifier combinations", flush=True)


def release_keys():
    if not BOUND.exists():
        return
    sig = BOUND.read_text()
    if session_path(sig).exists():
        hypr(sig, "eval", REMOVE)
        if owned_keys(sig):
            raise RuntimeError(
                "Key bindings remain. Run hyprctl reload to reset temporary bindings."
            )
    BOUND.unlink(missing_ok=True)


def mic_info():
    streams = json.loads(pa("--format=json", "list", "sink-inputs"))
    matches = [s for s in streams if s.get("properties", {}).get("sb.role") == "mic"]
    if len(matches) != 1:
        raise RuntimeError("Cannot identify the microphone loopback. Run soundboard restart.")
    return str(matches[0]["index"]), matches[0]["mute"]


def mic_status():
    return "Voice route: " + ("muted" if mic_info()[1] else "on")


def session_events(events, server, sig, rec=None):
    partial = b""
    while True:
        readable, _, _ = select.select([events, server], [], [])
        if events in readable:
            chunk = events.recv(65536)
            if not chunk:
                return
            *lines, partial = (partial + chunk).split(b"\n")
            if rec is not None and any(line.startswith(b"activewindowv2>>") for line in lines):
                rec.focus_changed()
            if any(line.startswith(b"configreloaded>>") for line in lines):
                bind_keys(sig)
        if server in readable:
            yield


OVER_DIR = STATE.parent / "soundboard-overlay"
FEED = OVER_DIR / "feed.sock"
DISPLAY = STATE.with_name("soundboard-wayland-display")
QML = """import QtQuick
import Quickshell
import Quickshell.Io
import Quickshell.Wayland

ShellRoot {
    id: root
    property var cards: []
    Socket {
        id: feed
        path: Quickshell.env("SB_OVERLAY_SOCKET")
        connected: true
        parser: SplitParser {
            onRead: data => {
                if (data.length > 0) root.cards = JSON.parse(data)
            }
        }
        onConnectedChanged: {
            if (!connected) root.cards = []
        }
    }

    Variants {
        model: Quickshell.screens
        PanelWindow {
            required property var modelData
            screen: modelData
            visible: modelData.name === Quickshell.env("SB_SCREEN") && root.cards.length > 0
            anchors { top: true; right: true }
            margins { top: 60; right: 20 }
            implicitWidth: 180
            implicitHeight: Math.max(1, root.cards.length * 52 - 8)
            color: "transparent"
            exclusionMode: ExclusionMode.Ignore
            WlrLayershell.layer: WlrLayer.Overlay
            WlrLayershell.namespace: "soundboard-overlay"
            mask: Region {}
            Column {
                spacing: 8
                Repeater {
                    model: root.cards
                    delegate: Rectangle {
                        required property var modelData
                        width: 180
                        height: 44
                        radius: 10
                        color: modelData.bg
                        border.color: modelData.edge
                        border.width: 1
                        Text {
                            anchors.centerIn: parent
                            text: parent.modelData.label
                            color: "#ffffff"
                            font.pixelSize: 17
                            font.bold: true
                            textFormat: Text.PlainText
                        }
                    }
                }
            }
        }
    }
}
"""


def clear_notices():
    FEED.unlink(missing_ok=True)
    (OVER_DIR / "shell.qml").unlink(missing_ok=True)
    try:
        OVER_DIR.rmdir()
    except OSError:
        pass


def source_mute(name):
    value = pa("get-source-mute", name).split()[-1]
    if value not in ("yes", "no"):
        raise RuntimeError("Unknown mute state for " + name)
    return value == "yes"


def input_index():
    for line in pa("list", "short", "sources").splitlines():
        fields = line.split()
        if len(fields) > 1 and fields[1] == MIC:
            return fields[0]
    return None


def set_source(name, muted):
    pa("set-source-mute", name, "1" if muted else "0")
    wait_until(lambda: source_mute(name) == muted, "Could not confirm mute state for " + name)


class Handoff:
    def __init__(self):
        self.inherited = None
        self.was_muted = False

    def activate(self):
        if pa("get-default-source") != MIC:
            raise RuntimeError("Default microphone changed during startup. Retry when settled.")
        idx = input_index()
        if not idx:
            raise RuntimeError("microphone is disconnected")
        muted = source_mute(MIC)
        # A newly recreated virtual source may carry last session's mute.
        if source_mute(VIRTUAL) != muted:
            set_source(VIRTUAL, muted)
        if input_index() != idx or source_mute(MIC) != muted:
            raise RuntimeError("microphone changed during setup. Retry soundboard on.")
        self.inherited = idx if muted else None
        self.was_muted = muted
        pa("set-default-source", VIRTUAL)
        wait_until(
            lambda: pa("get-default-source") == VIRTUAL, "Default microphone switch failed"
        )
        if muted and not source_mute(VIRTUAL):
            set_source(VIRTUAL, True)

    def update(self, full=True):
        master = source_mute(VIRTUAL)
        # Always revalidate the input, default and mute before any release.
        if self.inherited and (full or not master):
            idx = self.inherited
            if (
                input_index() != idx
                or pa("get-default-source") != VIRTUAL
                or not source_mute(MIC)
            ):
                self.inherited = None
            elif self.was_muted and not master:
                # A single release of a mute present before activation. Never
                # override a later, independent mute of the physical source.
                self.inherited = None
                if not source_mute(VIRTUAL) and input_index() == idx:
                    set_source(idx, False)
                    print("Released inherited microphone mute on master unmute", flush=True)
        self.was_muted = master
        return master


handoff = Handoff()


def restore_input():
    # Carry master mute back; do not unmute the hardware on shutdown.
    if source_mute(VIRTUAL) and not source_mute(MIC):
        set_source(MIC, True)
    pa("set-default-source", MIC)


class Notices:
    def __init__(self):
        self.lock = threading.Lock()
        self.cards = {}
        self.timers = {}
        self.client = None
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        OVER_DIR.mkdir(mode=0o700, exist_ok=True)
        atomic(OVER_DIR / "shell.qml", QML.encode(), 0o600)
        self.listener.bind(str(FEED))
        self.listener.listen(3)
        threading.Thread(target=self.accept, daemon=True).start()
        env = dict(
            os.environ,
            SB_OVERLAY_SOCKET=str(FEED),
            SB_SCREEN=screen_name(SESSION.read_text()),
            HYPRLAND_INSTANCE_SIGNATURE=SESSION.read_text(),
            QT_QPA_PLATFORM="wayland",
        )
        if DISPLAY.exists() and DISPLAY.read_text():
            env["WAYLAND_DISPLAY"] = DISPLAY.read_text()
        self.proc = sp.Popen(["qs", "-p", str(OVER_DIR)], env=env)
        print("Starting overlay", flush=True)

    def accept(self):
        while True:
            client, _ = self.listener.accept()
            client.settimeout(0.3)
            with self.lock:
                if self.client is not None:
                    self.client.close()
                self.client = client
                self.push()
            print("overlay connected", flush=True)

    def push(self):
        if self.client is None:
            return
        cards = [
            self.cards[k]
            for k in ("master", "voice", "pause", "record", "bank", "saved", "error")
            if k in self.cards
        ]
        try:
            self.client.sendall((json.dumps(cards) + "\n").encode())
        except OSError:
            self.client.close()
            self.client = None

    def expire(self, key, item):
        with self.lock:
            if self.cards.get(key) is item:
                self.cards.pop(key, None)
                self.timers.pop(key, None)
                self.push()

    def post(self, key, title="", body="", ms=0):
        red = ("#a51d2d", "#ff6475")
        label, bg, edge = {
            "voice": ("●  MIC MUTED", *red),
            "master": ("●  MASTER MUTED", "#881337", "#fb7185"),
            "pause": ("Ⅱ  PAUSED", "#984509", "#ffb65c"),
            "record": ("●  RECORDING", *red),
            "bank": (
                "BANK  " + title[-1:],
                "#2455a1" if title.endswith("1") else "#633ba5",
                "#aabfff",
            ),
            "saved": ("✓  SAVED", "#126546", "#64dcaf"),
            "error": ("CHECK LOG", *red),
        }[key]
        if key == "error":
            print("Soundboard:", body, flush=True)
        if key == "bank":
            ms = 2000
        with self.lock:
            item = dict(label=label, bg=bg, edge=edge)
            if not ms and self.cards.get(key) == (item if title else None):
                return
            old = self.timers.pop(key, None)
            if old:
                old.cancel()
            if title:
                self.cards[key] = item
                if ms:
                    timer = threading.Timer(ms / 1000, self.expire, args=(key, item))
                    timer.daemon = True
                    self.timers[key] = timer
                    timer.start()
            else:
                self.cards.pop(key, None)
            self.push()

    def voice(self):
        if mic_info()[1]:
            self.post("voice", "Microphone muted", "Voice off • Clips still enabled")
        else:
            self.post("voice")

    def master(self, full=True):
        if handoff.update(full):
            self.post("master", "Virtual microphone muted")
        else:
            self.post("master")

    def monitor(self):
        # The voice route is updated immediately by the keypad command.
        # Watch its own ID for outside changes; ignore unrelated volume events.
        mic_id = None

        def refresh(master, voice, full=True):
            nonlocal mic_id
            try:
                if master:
                    self.master(full)
                if voice:
                    mic_id, muted = mic_info()
                    self.post("voice", "Microphone muted" if muted else "")
            except (OSError, ValueError, RuntimeError, sp.SubprocessError) as e:
                print("Mute check failed:", e, flush=True)

        while True:
            try:
                with sp.Popen(
                    ["stdbuf", "-oL", "pactl", "subscribe"],
                    env=dict(os.environ, LC_ALL="C"),
                    stdout=sp.PIPE,
                    bufsize=0,
                ) as proc:
                    refresh(True, True)
                    self.stream_event.set()
                    master_due = time.monotonic() + 2
                    voice_due = time.monotonic() + 12
                    pending = b""
                    while True:
                        delay = max(0, min(master_due, voice_due) - time.monotonic())
                        readable, _, _ = select.select([proc.stdout], [], [], delay)
                        master = voice = streams = False
                        if readable:
                            chunk = os.read(proc.stdout.fileno(), 65536)
                            if not chunk:
                                break
                            *lines, pending = (pending + chunk).split(b"\n")
                            master, voice, streams = audio_events(lines, mic_id)
                        if streams:
                            self.stream_event.set()
                        now = time.monotonic()
                        # Source events always get a full handoff check.
                        # Quiet two-second watchdog only reads the virtual mute.
                        full = master or now >= voice_due
                        if master:
                            calls["source_events"] += 1
                        if streams:
                            calls["stream_events"] += 1
                        master = full or now >= master_due
                        voice = voice or now >= voice_due
                        if master or voice:
                            refresh(master, voice, full)
                            if master:
                                master_due = time.monotonic() + 2
                            if voice:
                                voice_due = time.monotonic() + 12
            except (OSError, sp.SubprocessError) as e:
                print("Mute observer:", e, flush=True)
            time.sleep(2)
            refresh(True, True)


def audio_events(lines, mic_id):
    master = voice = streams = False
    for line in lines:
        if b" on source #" in line:
            master = True
        if b" on sink-input #" in line:
            if mic_id and line.rstrip().endswith(b"#" + mic_id.encode()):
                voice = True
            else:
                streams = True
    return master, voice, streams


class Quiet:
    def post(self, *args):
        pass

    def voice(self):
        pass


notices = Quiet()


LATEST = HOME / "Music/bin/latest.wav"
ARCHIVE = HOME / "Music/recordings"


def props(obj):
    return obj.get("info", {}).get("props", {})


def objects(graph, kind):
    return [o for o in graph if o.get("type", "").endswith(":" + kind)]


def graph_now():
    return json.loads(run("pw-dump"))


def belongs(pid, root):
    # Match the focused process or a child such as a browser audio helper.
    for _ in range(32):
        if pid <= 1:
            return False
        if pid == root:
            return True
        try:
            pid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return False
    return False


def select_audio(graph, win):
    root = int(win.get("pid") or 0)
    if root <= 1:
        raise RuntimeError("No focused window with a local process ID")
    clients = {str(o["id"]): props(o) for o in objects(graph, "Client")}
    streams = []
    for o in objects(graph, "Node"):
        p = props(o)
        if p.get("media.class") != "Stream/Output/Audio" or o["info"].get("state") != "running":
            continue
        client = clients.get(str(p.get("client.id")), {})
        pid = (
            p.get("application.process.id")
            or client.get("application.process.id")
            or client.get("pipewire.sec.pid")
        )
        if not str(pid).isdigit() or not belongs(int(pid), root):
            continue
        if p.get("sb.role") or str(p.get("node.name", "")).startswith("output.loopback-"):
            continue
        streams.append((o["id"], p.get("object.serial")))
    if not streams:
        raise RuntimeError("Start audio in the focused app first. No matching active stream.")
    return streams


def ports(graph, node, direction):
    return {
        props(o).get("audio.channel"): o["id"]
        for o in objects(graph, "Port")
        if str(props(o).get("node.id")) == str(node)
        and props(o).get("port.direction") == direction
    }


def connect_plan(graph, targets, tag):
    nodes = {o["id"]: props(o) for o in objects(graph, "Node")}
    dest = next((k for k, p in nodes.items() if p.get("node.name") == tag), None)
    if dest is None:
        return
    inp = ports(graph, dest, "in")
    if not {"FL", "FR"} <= inp.keys():
        return
    plan = []
    for node, serial in targets:
        if node not in nodes or nodes[node].get("object.serial") != serial:
            raise RuntimeError("Focused stream disappeared before recording began")
        out = ports(graph, node, "out")
        for ch in ("FL", "FR"):
            src = out.get(ch, out.get("MONO"))
            if src is None:
                raise RuntimeError("Unsupported channel layout. Use stereo or mono audio.")
            plan.append((src, inp[ch]))
    return plan


def publish(raw):
    size = raw.stat().st_size
    if size < 4 or size % 4 or size > 4294967200:
        raise RuntimeError("Empty or invalid recording. Previous latest.wav kept.")
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")
    final = ARCHIVE / (stamp + "_" + uuid.uuid4().hex[:8] + ".wav")
    with tempfile.TemporaryDirectory(dir=ARCHIVE) as work:
        wav = Path(work) / "clip.wav"
        with raw.open("rb") as src, wave.open(str(wav), "wb") as w:
            w.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
            from array import array

            peak = 0
            while chunk := src.read(262144):
                samples = memoryview(chunk).cast("h")
                peak = max(peak, max(samples), -min(samples))
            if not peak:
                raise RuntimeError("Silent capture discarded. Previous latest.wav kept.")
            # Apply the same gain to both channels across the entire take.
            gain = max(1.0, min(2.0, 32767 / peak))
            src.seek(0)
            while chunk := src.read(262144):
                if gain > 1:
                    chunk = array(
                        "h", (round(s * gain) for s in memoryview(chunk).cast("h"))
                    ).tobytes()
                w.writeframesraw(chunk)
            print(f"Recording gain {gain:.3f}x, input peak {peak}", flush=True)
        os.link(wav, final)
    with tempfile.TemporaryDirectory(dir=LATEST.parent) as work:
        candidate = Path(work) / "latest.wav"
        shutil.copyfile(final, candidate)
        candidate.replace(LATEST)
    return final


# 48 kHz, stereo, 16-bit. Store a rolling window of complete PCM frames.
RATE_BYTES = 192000
LIMIT = 5 * RATE_BYTES


def focused():
    return json.loads(hypr(SESSION.read_text(), "-j", "activewindow"))


def identity(win):
    return int(win.get("pid") or 0), str(win.get("address") or "")


class Timeline:
    def __init__(self):
        self.data = bytearray()
        self.end = None
        self.output = None
        self.failure = None

    def append(self, data):
        if self.output is not None and not self.failure:
            try:
                self.output.write(data)
            except OSError as e:
                self.failure = str(e)
        self.data.extend(data)
        if len(self.data) > LIMIT:
            del self.data[:-LIMIT]

    def gap(self, now):
        if self.end is None:
            return
        frames = int((now - self.end) * 48000)
        if frames > 0:
            if self.output is None:
                frames = min(frames, 240000)
            # Avoid an unbounded allocation or write after machine suspend.
            if frames > 48000 * 60:
                self.failure = "Long capture interruption"
                frames = 240000
            self.append(bytes(frames * 4))
            self.end = now

    def audio(self, data, now):
        start = now - len(data) / RATE_BYTES
        if self.end is not None and start - self.end > 0.15:
            self.gap(start)
        self.append(data)
        self.end = now

    def snapshot(self, now):
        if self.end is None:
            return b""
        gap = now - self.end
        if gap >= 5:
            return b""
        pad = bytes(int(gap * 48000) * 4) if gap > 0.15 else b""
        return (bytes(self.data) + pad)[-LIMIT:]


def open_stream(targets, current=lambda: True):
    calls["capture_starts"] += 1
    tag = "sb_capture_" + uuid.uuid4().hex
    proc = sp.Popen(
        [
            "stdbuf",
            "-o0",
            "pw-record",
            "--target=0",
            "--raw",
            "--format=s16",
            "--rate=48000",
            "--channels=2",
            "--properties="
            + json.dumps(
                {
                    "node.name": tag,
                    "node.autoconnect": False,
                    "node.dont-fallback": True,
                    "node.dont-reconnect": True,
                }
            ),
            "-",
        ],
        stdout=sp.PIPE,
        bufsize=0,
    )
    try:
        deadline = time.monotonic() + 3
        while True:
            if proc.poll() is not None:
                raise RuntimeError("pw-record exited during setup")
            if not current():
                raise InterruptedError("Focus changed")
            plan = connect_plan(graph_now(), targets, tag)
            if plan:
                break
            if time.monotonic() > deadline:
                raise RuntimeError("No stereo capture ports appeared")
            time.sleep(0.06)
        for src, dst in plan:
            if not current():
                raise InterruptedError("Focus changed")
            run("pw-link", str(src), str(dst))
        if not current():
            raise InterruptedError("Focus changed")
        graph = graph_now()
        if connect_plan(graph, targets, tag) != plan:
            raise RuntimeError("Stream changed during setup")
        dsts = {b for a, b in plan}
        actual = {
            (o["info"]["output-port-id"], o["info"]["input-port-id"])
            for o in objects(graph, "Link")
            if o["info"]["input-port-id"] in dsts
        }
        if actual != set(plan):
            raise RuntimeError("Unexpected capture links. Recording cancelled.")
        return proc
    except BaseException:
        proc.kill()
        proc.wait()
        proc.stdout.close()
        raise


def retire(proc):
    if proc is None:
        return
    try:
        proc.terminate()
        try:
            proc.wait(timeout=0.5)
        except sp.TimeoutExpired:
            proc.kill()
            proc.wait()
    except OSError:
        pass


class Recorder:
    def __init__(self):
        self.lock = threading.RLock()
        self.refresh_lock = threading.Lock()
        self.wake = threading.Event()
        self.timeline = Timeline()
        self.proc = None
        self.targets = []
        self.win = {}
        self.generation = 0
        self.raw = None
        self.label = ""
        self.history = 0
        self.left = False

    def start_worker(self):
        threading.Thread(target=self.worker, daemon=True).start()

    def drop_stream(self):
        proc = self.proc
        self.proc = None
        self.targets = []
        if proc is not None:
            threading.Thread(target=retire, args=(proc,), daemon=True).start()

    def reset_focus(self, win):
        self.generation += 1
        self.drop_stream()
        self.timeline = Timeline()
        self.win = win
        self.label = str(win.get("class") or win.get("pid") or "no focus")[:65]

    def focus_changed(self):
        calls["focus_events"] += 1
        with self.lock:
            if self.raw is not None:
                self.left = True
                return
            self.reset_focus({})
        self.wake.set()

    def read_audio(self, proc):
        partial = b""
        try:
            while True:
                block = proc.stdout.read(16384)
                if not block:
                    break
                data = partial + block
                n = len(data) // 4 * 4
                partial = data[n:]
                with self.lock:
                    if proc is not self.proc:
                        return
                    if n:
                        self.timeline.audio(data[:n], time.monotonic())
        finally:
            proc.stdout.close()
            with self.lock:
                if proc is self.proc:
                    self.drop_stream()
                    self.wake.set()

    def sync(self, requested=None):
        with self.refresh_lock:
            with self.lock:
                gen = self.generation
                locked = self.raw is not None
                win = self.win if locked else requested
            if win is None:
                win = focused()
            with self.lock:
                if gen != self.generation:
                    return
                if identity(win) != identity(self.win):
                    self.reset_focus(win)
                    gen = self.generation
                if identity(win)[0] <= 1:
                    return
            try:
                targets = sorted(select_audio(graph_now(), win))
            except RuntimeError as err:
                if not str(err).startswith("Start audio"):
                    raise
                targets = []
            with self.lock:
                if gen != self.generation:
                    return
                if targets == self.targets and self.proc and self.proc.poll() is None:
                    return
                self.drop_stream()
                if not targets:
                    return
            try:
                proc = open_stream(targets, lambda: gen == self.generation)
            except InterruptedError:
                if gen != self.generation:
                    return
                raise
            with self.lock:
                if gen != self.generation:
                    retire(proc)
                    proc.stdout.close()
                    return
                self.proc = proc
                self.targets = targets
                threading.Thread(target=self.read_audio, args=(proc,), daemon=True).start()

    def worker(self):
        last = ""
        while True:
            self.wake.clear()
            failed = False
            try:
                calls["worker_scans"] += 1
                self.sync()
                last = ""
            except Exception as e:
                failed = True
                if str(e) != last:
                    print("Pre-roll:", e, flush=True)
                last = str(e)
            # Events wake this immediately. Use slower retries when a scan
            # failed and a low-frequency safety scan on a quiet graph.
            with self.lock:
                alive = self.proc is not None
                line = self.timeline
                if (
                    self.raw is None
                    and line.end is not None
                    and time.monotonic() - line.end >= 5
                ):
                    self.timeline = Timeline()
            delay = 1 if failed else (12 if alive else 5)
            if self.wake.wait(delay):
                # Coalesce the bursts of port/stream changes when a client starts.
                # Focus invalidation and the record key do not wait for this.
                # Wait for the last focus switch in a short burst. History
                # was already discarded synchronously at the focus event.
                end = time.monotonic() + 0.25
                while True:
                    gen = self.generation
                    time.sleep(0.065)
                    if gen == self.generation or time.monotonic() >= end:
                        break

    def begin(self):
        win = focused()
        if identity(win)[0] <= 1:
            raise RuntimeError("No focused application")
        with self.lock:
            if identity(win) != identity(self.win):
                self.reset_focus(win)
            warm = self.proc is not None and self.proc.poll() is None
        if not warm:
            self.sync(win)
        if identity(focused()) != identity(win):
            self.focus_changed()
            raise RuntimeError("Focus changed while arming. Press minus again.")
        with self.lock:
            if identity(self.win) != identity(win):
                raise RuntimeError("Focus changed while arming")
            now = time.monotonic()
            history = self.timeline.snapshot(now)
            if self.proc is None and not history:
                raise RuntimeError("No active or recent audio for this window")
            ARCHIVE.mkdir(parents=True, exist_ok=True)
            LATEST.parent.mkdir(parents=True, exist_ok=True)
            path = ARCHIVE / (".sb_capture_" + uuid.uuid4().hex + ".pcm")
            f = path.open("xb")
            try:
                f.write(history)
            except BaseException:
                f.close()
                path.unlink(missing_ok=True)
                raise
            if self.timeline.end is None or now - self.timeline.end > 0.15:
                self.timeline.data = bytearray(history)
                self.timeline.end = now
            self.timeline.output = f
            self.timeline.failure = None
            self.raw = path
            self.left = False
            self.history = len(history) / RATE_BYTES
            msg = f"Recording {self.label} with {self.history:.2f}s pre-roll"
        print(msg, flush=True)
        notices.post("record", "Recording", msg)
        return msg

    def finish(self):
        with self.lock:
            if self.raw is None:
                return "Recorder idle"
            path = self.raw
            line = self.timeline
            if line.end is not None and time.monotonic() - line.end > 0.15:
                line.gap(time.monotonic())
            f = line.output
            line.output = None
            self.raw = None
            if self.left:
                self.reset_focus({})
            self.wake.set()
        notices.post("record")
        try:
            f.close()
            if line.failure:
                raise RuntimeError(line.failure)
            saved = publish(path)
            print(
                f"Capture saved: {saved.name}, {self.history:.2f}s pre-roll, {path.stat().st_size/RATE_BYTES:.2f}s total",
                flush=True,
            )
            notices.post("saved", "Recording saved", saved.name, 2000)
            return "Saved " + str(saved)
        finally:
            path.unlink(missing_ok=True)

    def status(self):
        with self.lock:
            if self.raw is not None:
                return f"Recording {self.label} (+{self.history:.1f}s)"
            seconds = len(self.timeline.snapshot(time.monotonic())) / RATE_BYTES
            return f"Pre-roll {seconds:.1f}/5s • {self.label or 'waiting'}"


class Players:
    def __init__(self):
        self.rec = Recorder()
        self.items = {}
        self.bank = "1"
        self.lock = threading.Lock()
        self.paused = False

    def watch(self, proc, channel):
        try:
            with channel.makefile("rb") as stream:
                for line in stream:
                    event = json.loads(line)
                    if event.get("event") == "end-file" and event.get("reason") == "error":
                        print("mpv playback failed:", event, flush=True)
        except (ValueError, OSError):
            pass
        finally:
            channel.close()
            proc.wait()
            with self.lock:
                self.items.pop(proc, None)
                if not self.items:
                    self.paused = False
                    notices.post("pause")

    def play(self, path):
        if not Path(path).is_file():
            raise ValueError("Missing clip: " + path)
        if CLIPS not in names("sinks"):
            raise RuntimeError("Clip sink missing. Run soundboard restart.")
        channel, child = socket.socketpair()
        with child:
            fd = child.fileno()
            proc = sp.Popen(
                [
                    "mpv",
                    "--no-config",
                    "--no-video",
                    "--input-terminal=no",
                    "--msg-level=all=warn",
                    "--audio-device=pulse/sb_clips",
                    "--audio-fallback-to-null=no",
                    "--input-ipc-client=fd://" + str(fd),
                    "--pause=" + ("yes" if self.paused else "no"),
                    "--",
                    path,
                ],
                pass_fds=(fd,),
                stdin=sp.DEVNULL,
            )
        self.items[proc] = channel
        threading.Thread(target=self.watch, args=(proc, channel), daemon=True).start()

    def command(self, cmd, path=None):
        with self.lock:
            if cmd == "metrics":
                return json.dumps(dict(calls))
            if cmd == "record":
                return self.rec.finish() if self.rec.raw is not None else self.rec.begin()
            if cmd == "record-stop":
                return self.rec.finish()
            if cmd == "latest":
                if not LATEST.is_file():
                    raise RuntimeError("No latest.wav yet")
                self.play(str(LATEST))
                return "Playing latest.wav"
            if cmd == "mic":
                index, _ = mic_info()
                pa("set-sink-input-mute", index, "toggle")
                notices.voice()
                return mic_status()
            if cmd == "overlay":
                return "overlay: " + (
                    "connected"
                    if notices.client is not None and notices.proc.poll() is None
                    else "disconnected"
                )
            if cmd == "current":
                return self.bank
            if cmd == "bank":
                if path not in BOARDS:
                    raise ValueError("Choose bank 1 or 2")
                if self.bank != path:
                    self.bank = path
                    notices.post("bank", "Soundboard • Bank " + path, "", 1500)
            elif cmd == "slot":
                self.play(clip(self.bank, path))
            elif cmd == "play":
                self.play(path)
            elif cmd == "pause" and self.items:
                self.paused = not self.paused
                if self.paused:
                    notices.post("pause", "Soundboard paused", "Numpad . to resume")
                else:
                    notices.post("pause")
                data = json.dumps({"command": ["set_property", "pause", self.paused]}) + "\n"
                for channel in self.items.values():
                    try:
                        channel.sendall(data.encode())
                    except OSError:
                        pass
            elif cmd == "stop":
                for p in self.items:
                    p.terminate()
                self.items.clear()
                notices.post("pause")
                self.paused = False
            elif cmd not in ("status", "pause"):
                raise ValueError("Unknown command")
            rec = self.rec.status() if cmd == "status" else ""
            return (
                f"Bank {self.bank} | Clips: {len(self.items)} | "
                + ("paused" if self.paused else "idle" if not self.items else "playing")
                + (f" | Recorder: {rec}" if cmd == "status" else "")
            )


def serve():
    check_tools()
    sig = SESSION.read_text()
    session_path(sig)
    start()
    global notices
    notices = Notices()
    players = Players()
    notices.stream_event = players.rec.wake
    threading.Thread(target=notices.monitor, daemon=True).start()
    SOCK.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server, socket.socket(
        socket.AF_UNIX, socket.SOCK_STREAM
    ) as events:
        events.connect(str(session_path(sig)))
        server.bind(str(SOCK))
        server.listen(32)
        bind_keys(sig)
        run("systemd-notify", "--ready")
        players.rec.start_worker()
        for _ in session_events(events, server, sig, players.rec):
            conn, _ = server.accept()
            with conn:
                conn.settimeout(3)
                try:
                    with conn.makefile("rb") as f:
                        args = json.loads(f.readline(32768))
                    answer = players.command(*args)
                except Exception as e:
                    answer = "Error: " + str(e)
                    notices.post("error", "Soundboard", str(e)[:160], 4000)
                try:
                    conn.sendall(answer.encode())
                except OSError:
                    pass


def request(*args):
    print(ask(*args))


def ask(*args):
    if not SOCK.exists():
        raise RuntimeError("Soundboard is off. Run soundboard on.")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(45)
        conn.connect(str(SOCK))
        conn.sendall((json.dumps(args) + "\n").encode())
        answer = conn.recv(32768).decode()
        if not answer or answer.startswith("Error:"):
            raise RuntimeError(answer or "No response from soundboard")
        return answer


def run(*args):
    calls[args[0]] += 1
    return sp.check_output(args, text=True, timeout=5, env=dict(os.environ, LC_ALL="C")).strip()


def pa(*args):
    return run("pactl", *args)


def ctl(action):
    sp.run(["systemctl", "--user", action, UNIT.name], check=True)


def names(kind):
    return {line.split()[1] for line in pa("list", "short", kind).splitlines() if line.strip()}


def wait_until(check, message):
    for _ in range(30):
        if check():
            return
        time.sleep(0.1)
    raise RuntimeError(message)


SETTINGS = BANKS.with_name("devices.json")
REQUIRED = (
    "pactl",
    "pacat",
    "pw-dump",
    "pw-link",
    "pw-record",
    "mpv",
    "qs",
    "hyprctl",
    "systemctl",
    "systemd-notify",
    "stdbuf",
)


def settings():
    try:
        values = json.loads(SETTINGS.read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(values, dict) or any(
        k not in ("microphone", "monitor") or not isinstance(v, str) or not v.strip()
        for k, v in values.items()
    ):
        raise ValueError(f"Expected microphone and/or monitor names in {SETTINGS}")
    return values


def screen_name(sig):
    monitors = json.loads(hypr(sig, "-j", "monitors"))
    target = settings().get("monitor")
    if target:
        if not any(m["name"] == target for m in monitors):
            raise RuntimeError(f"Monitor {target} unavailable. Check {SETTINGS}")
        return target
    if not monitors:
        raise RuntimeError("No Hyprland display found")
    return next((m["name"] for m in monitors if m.get("focused")), monitors[0]["name"])


def select_mic():
    default = pa("get-default-source")
    selected = settings().get("microphone", default)
    if selected != default:
        raise RuntimeError("Select the configured microphone as default before starting.")
    if (
        selected == VIRTUAL
        or selected.endswith(".monitor")
        or not re.fullmatch(r"[a-zA-Z0-9._:-]+", selected)
    ):
        raise RuntimeError("Select a stereo microphone as the default input.")
    return selected


def use_mic(name):
    global MIC
    MIC = name
    MODULES[1] = (MODULES[1][0], "source=" + MIC, *MODULES[1][2:])


def check_tools():
    missing = [tool for tool in REQUIRED if shutil.which(tool) is None]
    if missing:
        raise RuntimeError("Missing commands: " + ", ".join(missing))


def doctor():
    check_tools()
    print("Required commands found.")
    if STATE.exists():
        print("Routing state present. Run soundboard status.")
        return
    print("Input:", select_mic())
    print("Output:", pa("get-default-sink"))
    print("Overlay:", screen_name(os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")))
    print("Live stereo links are checked during startup.")


def save(ids):
    temp = STATE.with_suffix(".tmp")
    temp.write_text(json.dumps({"mic": MIC, "ids": ids}))
    temp.replace(STATE)


def cleanup():
    clear_notices()
    try:
        release_keys()
    finally:
        cleanup_audio()


def cleanup_audio():
    SOCK.unlink(missing_ok=True)
    if not STATE.exists():
        return
    saved = json.loads(STATE.read_text())
    use_mic(saved["mic"])
    ids = saved["ids"]
    rows = {}
    for line in pa("list", "short", "modules").splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[0].isdigit():
            rows[fields[0]] = fields[1:]
    owned = []
    for i, index in enumerate(ids):
        row = rows.get(index, [])
        spec = MODULES[i]
        if row and row[0] == spec[0] and spec[1] in row and spec[2] in row:
            owned.append(index)
    errors = []
    if len(ids) >= 3 and ids[2] in owned and pa("get-default-source") == VIRTUAL:
        if MIC in names("sources"):
            try:
                restore_input()
            except (OSError, RuntimeError, sp.SubprocessError) as e:
                errors.append(str(e))
        else:
            print("microphone disconnected. Check your fallback microphone.", file=sys.stderr)
    for index in reversed(owned):
        try:
            pa("unload-module", index)
        except sp.SubprocessError as e:
            errors.append(str(e))
    if errors:
        raise RuntimeError("Cleanup incomplete. Run soundboard reset. " + " ".join(errors))
    if (VIRTUAL in names("sources") or {MIX, CLIPS} & names("sinks")) and ids:
        raise RuntimeError(
            "Named devices remain. Check pactl list short modules before retrying."
        )
    STATE.unlink(missing_ok=True)


def missing_links(graph, sink):
    # pw-link -l lists each edge from both endpoints. Use output sections only.
    edges = set()
    port = None
    for line in graph.splitlines():
        item = line.strip()
        if item.startswith("|->") and port:
            edges.add((port, item[3:].strip()))
        elif item and not item.startswith("|"):
            port = item
    missing = []
    for origin, target, label, prefix in (
        (MIC, MIX, "microphone to mixer", "capture"),
        (CLIPS, MIX, "clips to mixer", "monitor"),
        (CLIPS, sink, "clips to headphones", "monitor"),
    ):
        for ch in ("FL", "FR"):
            src = f"{origin}:{prefix}_{ch}"
            dst = f"{target}:playback_{ch}"
            # Pair input.loopback-<dynamic ID> with its matching output.
            if not any(
                a == src
                and b.startswith("input.loopback-")
                and ("output." + b[6:].split(":")[0] + ":output_" + ch, dst) in edges
                for a, b in edges
            ):
                missing.append(label + " " + ch)
    for ch in ("FL", "FR"):
        if (f"{MIX}:monitor_{ch}", f"input.{VIRTUAL}:input_{ch}") not in edges:
            missing.append("mixer to virtual mic " + ch)
    return missing


def ready():
    sink = pa("get-default-sink")
    if sink in (MIX, CLIPS):
        raise RuntimeError("Default playback device is a soundboard sink.")
    deadline = time.monotonic() + 5
    streak = 0
    count = 0
    while True:
        count += 1
        gaps = missing_links(run("pw-link", "-l"), sink)
        if gaps:
            if count == 1:
                print("Waiting for links:", ", ".join(gaps), flush=True)
            streak = 0
        else:
            streak += 1
            if streak >= 3:
                print(
                    f"Stereo routes verified after {count} checks. Output: {sink}", flush=True
                )
                return
        if time.monotonic() >= deadline:
            raise RuntimeError(
                "Unstable audio routing: " + (", ".join(gaps) or "links still settling")
            )
        time.sleep(0.1)


def sink_state(sink):
    for line in pa("list", "short", "sinks").splitlines():
        fields = line.split()
        if len(fields) >= 3 and fields[1] == sink:
            return fields[-1].upper()
    raise RuntimeError(f"Playback device disappeared: {sink}. Check headphones and retry.")


@contextmanager
def warm_output():
    sink = pa("get-default-sink")
    if not sink.startswith("bluez_output.") or sink_state(sink) != "SUSPENDED":
        yield
        return
    print(f"Bluetooth warm-up: waking {sink} with silence", flush=True)
    with open("/dev/zero", "rb") as silence:
        player = sp.Popen(
            [
                "pacat",
                "--playback",
                "--raw",
                "--format=s16le",
                "--rate=48000",
                "--channels=2",
                "--device=" + sink,
            ],
            stdin=silence,
        )
    try:
        # Match the successful manual test and allow slower transports to connect.
        began = time.monotonic()
        while True:
            if player.poll() is not None:
                raise RuntimeError("Bluetooth warm-up ended early. Check pacat and headphones.")
            running = sink_state(sink) == "RUNNING"
            elapsed = time.monotonic() - began
            if running and elapsed >= 2:
                break
            if elapsed >= 6:
                raise RuntimeError("Bluetooth output did not reach RUNNING within six seconds.")
            time.sleep(0.1)
        if pa("get-default-sink") != sink:
            raise RuntimeError("Output changed during Bluetooth warm-up. Retry soundboard on.")
        print("Bluetooth warm-up: output running, creating routes", flush=True)
        yield
        if (
            player.poll() is not None
            or pa("get-default-sink") != sink
            or sink_state(sink) != "RUNNING"
        ):
            raise RuntimeError(
                "Bluetooth output changed or stopped during setup. Retry soundboard on."
            )
    finally:
        if player.poll() is None:
            player.terminate()
            try:
                player.wait(timeout=1)
            except sp.TimeoutExpired:
                player.kill()
                player.wait()
        print("Bluetooth warm-up: silent stream stopped", flush=True)


def start():
    cleanup()
    use_mic(select_mic())
    if MIC not in names("sources") or pa("get-default-source") != MIC:
        raise RuntimeError("Connect your microphone and select it as default first.")
    if {MIX, CLIPS} & names("sinks") or VIRTUAL in names("sources"):
        raise RuntimeError("Existing soundboard devices detected. Refusing to duplicate them.")
    with warm_output():
        create_routes()


def create_routes():
    ids = []
    for i, spec in enumerate(MODULES):
        index = pa("load-module", *spec)
        if not index.isdigit():
            raise RuntimeError("Invalid module ID: " + index)
        ids.append(index)
        save(ids)
        if i == 3:
            wait_until(lambda: CLIPS + ".monitor" in names("sources"), "Clip sink unavailable")
        if i == 0:
            wait_until(lambda: MIX + ".monitor" in names("sources"), "Mixer unavailable")
    wait_until(lambda: VIRTUAL in names("sources"), "Virtual mic unavailable")
    ready()
    wait_until(lambda: route("mic"), "Missing microphone loopback")
    pa("set-sink-input-mute", route("mic"), "0")
    levels()
    handoff.activate()


def status():
    src = names("sources")
    default = pa("get-default-source")
    use_mic(json.loads(STATE.read_text())["mic"] if STATE.exists() else default)
    present = VIRTUAL in src and {MIX, CLIPS} <= names("sinks")
    active = sp.run(["systemctl", "--user", "is-active", "--quiet", UNIT.name]).returncode == 0
    if active and present and STATE.exists() and default == VIRTUAL:
        label = "ON"
    elif (
        not active
        and not STATE.exists()
        and VIRTUAL not in src
        and not {MIX, CLIPS} & names("sinks")
    ):
        label = "OFF"
    else:
        label = "CHECK ROUTING (try soundboard reset)"
    print("Soundboard", label)
    print(level_text(read_levels()))
    if active:
        request("status")
        request("overlay")
        print(mic_status())
        if BOUND.exists():
            print("Numpad bindings:", len(owned_keys(BOUND.read_text())), "/ 256")
        gaps = missing_links(run("pw-link", "-l"), pa("get-default-sink"))
        print("Stereo routes:", ", ".join(gaps) + " missing" if gaps else "connected")
    print("Default input ", default)
    print("Default output", pa("get-default-sink"))
    if VIRTUAL in src:
        print("Virtual mic", pa("get-source-mute", VIRTUAL))
    if MIC in src:
        print("microphone", pa("get-source-mute", MIC))
    if MIC not in src:
        print("microphone disconnected")


def install():
    data = Path(__file__).read_bytes()
    if os.getuid() == 0 or any(p.exists() or p.is_symlink() for p in (BIN, UNIT, EDIT)):
        raise RuntimeError(
            "Install as your normal user. Existing files will not be overwritten."
        )
    check_tools()
    for path, content, mode in [(BIN, data, 0o755), (UNIT, SERVICE.encode(), 0o644)]:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as file:
            file.write(content)
        path.chmod(mode)
    EDIT.symlink_to(BIN.name)
    run("systemctl", "--user", "daemon-reload")
    print("Installed. Run soundboard on to activate.")


def finish_before_shutdown():
    if SOCK.exists():
        try:
            result = ask("record-stop")
            if result != "Recorder idle":
                print(result)
        except (RuntimeError, OSError) as exc:
            print("Recorder:", exc, file=sys.stderr)


def main(cmd):
    if cmd in ("--help", "help", "-h", ""):
        print("soundboard install | doctor | on | off | status | restart | reset | uninstall")
        print("soundboard play FILE_OR_SLOT | bank 1/2 | pause | stop | mic")
        print("soundboard record | record-stop | latest | volume [0-100] | local [0-100]")
        print("sbedit --help   # manage clip assignments")
        return
    if cmd == "doctor":
        return doctor()
    if cmd in ("on", "off", "restart", "reset", "uninstall") and (
        not UNIT.is_file()
        or UNIT.read_text() != SERVICE
        or not BIN.is_file()
        or BIN.read_bytes() != Path(__file__).read_bytes()
    ):
        raise RuntimeError(
            "Install this version first. Refusing to manage a different installation."
        )
    if cmd in ("volume", "local"):
        return volume_command(
            "send" if cmd == "volume" else "local", sys.argv[2] if len(sys.argv) == 3 else None
        )

    if cmd == "bank" and len(sys.argv) == 3 and sys.argv[2] in BOARDS:
        return request("bank", sys.argv[2])
    if cmd == "play" and len(sys.argv) == 3 and sys.argv[2].isdecimal():
        if sys.argv[2] not in NUMBERS:
            raise ValueError("Choose a slot from 1 to 9")
        return request("slot", sys.argv[2])
    if cmd in ("pause", "stop", "mic", "record", "latest", "record-stop"):
        return request(cmd)
    if cmd == "play" and len(sys.argv) == 3:
        return request("play", str(Path(sys.argv[2]).expanduser().resolve()))
    if cmd == "install":
        return install()
    if cmd == "_start":
        return serve()
    if cmd == "_clean":
        return cleanup()
    if cmd == "status":
        return status()
    if cmd in ("off", "reset", "uninstall"):
        finish_before_shutdown()
        ctl("stop")
        cleanup()
        SESSION.unlink(missing_ok=True)
        DISPLAY.unlink(missing_ok=True)
        if cmd == "uninstall":
            if UNIT.read_text() != SERVICE or BIN.read_bytes() != Path(__file__).read_bytes():
                raise RuntimeError("Installation changed. Refusing to remove edited files.")
            if EDIT.is_symlink() and EDIT.readlink() == Path(BIN.name):
                EDIT.unlink()
            UNIT.unlink()
            BIN.unlink()
            run("systemctl", "--user", "daemon-reload")
            print("Removed PipeWire Soundboard. Saved assignments and volumes retained.")
            return
    elif cmd in ("on", "restart"):
        if cmd == "restart":
            finish_before_shutdown()
        sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
        if not session_path(sig).is_socket():
            raise RuntimeError("Hyprland IPC is unavailable. Use a Hyprland terminal.")
        atomic(DISPLAY, os.environ.get("WAYLAND_DISPLAY", "").encode(), 0o600)
        atomic(SESSION, sig.encode(), 0o600)
        ctl("start" if cmd == "on" else "restart")
    else:
        raise RuntimeError(
            "Usage: soundboard on|off|play FILE_OR_SLOT|bank 1/2|record|record-stop|latest|volume [0-100]|local [0-100]|mic|pause|stop|restart|reset|status|uninstall"
        )
    status()


if __name__ == "__main__":
    try:
        if Path(sys.argv[0]).name == "sbedit":
            edit()
        else:
            main(
                sys.argv[1]
                if len(sys.argv) == 2
                or (len(sys.argv) == 3 and sys.argv[1] in ("bank", "play", "volume", "local"))
                else ""
            )
    except (OSError, RuntimeError, sp.SubprocessError, ValueError) as err:
        sys.exit(Path(sys.argv[0]).name + ": " + str(err))
