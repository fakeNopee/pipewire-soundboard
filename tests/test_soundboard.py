"""Offline checks. All writes go to a temporary directory."""

import io
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import wave
import soundboard as sb


class BoardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for key in (
            "BANKS",
            "VOLUMES",
            "STATE",
            "SOCK",
            "LATEST",
            "SETTINGS",
            "BIN",
            "UNIT",
            "EDIT",
        ):
            self.swap(sb, key, self.root / getattr(sb, key).name)
        self.swap(sb, "ARCHIVE", self.root)
        self.swap(sb, "MODULES", sb.MODULES.copy())
        self.swap(sb, "MIC", "")
        self.swap(
            sb,
            "run",
            unittest.mock.Mock(side_effect=AssertionError("unexpected external call")),
        )

    def swap(self, obj, key, value):
        handle = patch.object(obj, key, value)
        handle.start()
        self.addCleanup(handle.stop)

    def test_device_selection(self):
        with patch.object(sb, "pa", return_value="alsa_input.test"):
            self.assertEqual(sb.select_mic(), "alsa_input.test")
            sb.SETTINGS.write_text('{"microphone":"other"}')
            with self.assertRaises(RuntimeError):
                sb.select_mic()

    def test_invalid_sources(self):
        for name in (sb.VIRTUAL, "sink.monitor", "", "name extra=1"):
            with patch.object(sb, "pa", return_value=name), self.assertRaises(RuntimeError):
                sb.select_mic()

    def test_monitor_selection(self):
        with patch.object(
            sb, "hypr", return_value='[{"name":"A"},{"name":"B","focused":true}]'
        ):
            self.assertEqual(sb.screen_name("test"), "B")
            sb.SETTINGS.write_text('{"monitor":"A"}')
            self.assertEqual(sb.screen_name("test"), "A")
            sb.SETTINGS.write_text('{"monitor":"X"}')
            with self.assertRaises(RuntimeError):
                sb.screen_name("test")

    def test_keymap(self):
        combos = {m + k for m in sb.MODIFIERS for k in sb.KEYS.values()}
        self.assertEqual(len(combos), 256)
        self.assertIn("SHIFT + play 1", combos)
        self.assertIn("SHIFT + CTRL + ALT + SUPER + mic", combos)
        self.assertIn("SHIFT + ", sb.lua_bind())

    def test_bad_assignments(self):
        sb.BANKS.write_text('{"1":{"1":"relative"},"2":{}}')
        with self.assertRaises(ValueError):
            sb.read_banks()

    def test_edit_and_clear(self):
        clip = self.root / "clip with space.wav"
        clip.touch()
        with patch("sys.argv", ["sbedit", "1", str(clip), "--bank", "2"]):
            sb.edit()
        self.assertEqual(sb.clip("2", "1"), str(clip))
        with patch("sys.argv", ["sbedit", "1", "--bank", "2", "--clear"]):
            sb.edit()
        self.assertEqual(sb.read_banks(), {"1": {}, "2": {}})

    def test_levels(self):
        for bad in ("101", "-1", "1.2", ""):
            with self.assertRaises(ValueError):
                sb.volume_command("local", bad)
        sb.volume_command("local", "0")
        sb.volume_command("send", "100")
        self.assertEqual(sb.read_levels(), {"send": 100, "local": 0})

    def test_preroll(self):
        line = sb.Timeline()
        line.audio(b"1234" + bytes(sb.LIMIT), 10)
        self.assertEqual(line.snapshot(10), bytes(sb.LIMIT))
        self.assertEqual(line.snapshot(15), b"")

    def test_suspend_gap(self):
        line = sb.Timeline()
        line.output = io.BytesIO()
        line.end = 1
        line.gap(90)
        self.assertTrue(line.failure)
        self.assertEqual(line.output.getvalue(), b"")
        self.assertEqual(len(line.data), sb.LIMIT)

    def test_silence_preserves_previous_clip(self):
        sb.LATEST.write_bytes(b"previous")
        raw = self.root / "take.pcm"
        for data in (b"", b"xx", bytes(16)):
            raw.write_bytes(data)
            with self.assertRaises(RuntimeError):
                sb.publish(raw)
            self.assertEqual(sb.LATEST.read_bytes(), b"previous")

    def test_wav_gain_and_archive(self):
        raw = self.root / "take.pcm"
        raw.write_bytes(struct.pack("hh", 1000, -2000))
        result = sb.publish(raw)
        self.assertEqual(result.read_bytes(), sb.LATEST.read_bytes())
        with wave.open(str(result)) as w:
            self.assertEqual(w.getparams()[:3], (2, 2, 48000))
            self.assertEqual(struct.unpack("<hh", w.readframes(1)), (2000, -4000))

    def test_stream_filter(self):
        def node(i, role):
            return {
                "type": "PipeWire:Interface:Node",
                "id": i,
                "info": {
                    "state": "running",
                    "props": {
                        "application.process.id": 42,
                        "media.class": "Stream/Output/Audio",
                        "sb.role": role,
                        "object.serial": 82,
                    },
                },
            }

        self.assertEqual(sb.select_audio([node(1, "mic"), node(2, "")], {"pid": 42}), [(2, 82)])

    def test_inherited_mute_only_once(self):
        h = sb.Handoff()
        h.inherited = "7"
        h.was_muted = True
        with patch.object(sb, "input_index", return_value="7"), patch.object(
            sb, "pa", return_value=sb.VIRTUAL
        ), patch.object(sb, "source_mute", side_effect=lambda n: n != sb.VIRTUAL), patch.object(
            sb, "set_source"
        ) as change:
            h.update()
            h.update()
            change.assert_called_once_with("7", False)

    def test_cleanup_rechecks_ownership(self):
        sb.use_mic("old")
        sb.save(["1", "2"])
        sb.use_mic("new")
        modules = (
            "1 module-null-sink sink_name=unrelated\n2 module-loopback source=old sink=sb_mixer"
        )
        with patch.object(sb, "pa", side_effect=[modules, "", "", ""]) as pa:
            sb.cleanup_audio()
            self.assertEqual(sb.MIC, "old")
            self.assertEqual(
                [x.args for x in pa.call_args_list if x.args[0] == "unload-module"],
                [("unload-module", "2")],
            )

    def test_install_uninstall(self):
        with patch.object(sb.os, "getuid", return_value=1000), patch.object(
            sb, "check_tools"
        ), patch.object(sb, "run"), patch.object(sb, "ctl"), patch.object(
            sb, "cleanup"
        ), patch.object(
            sb, "SESSION", self.root / "session"
        ), patch.object(
            sb, "DISPLAY", self.root / "display"
        ):
            sb.install()
            self.assertEqual(sb.EDIT.resolve(), sb.BIN)
            with self.assertRaises(RuntimeError):
                sb.install()
            sb.BANKS.write_text("{}")
            sb.main("uninstall")
            self.assertTrue(sb.BANKS.exists())
            self.assertFalse(sb.EDIT.is_symlink())
            self.assertFalse(sb.UNIT.exists())
            self.assertFalse(sb.BIN.exists())
