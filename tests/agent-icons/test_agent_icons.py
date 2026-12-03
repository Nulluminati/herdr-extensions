import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from support.paths import PLUGINS, ROOT
from support.scripts import load_script

agent_icons = load_script("agent-icons", "agent_icons")
FIXTURES = ROOT / "tests/agent-icons/fixtures"


class AgentIconsTests(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ, {}, clear=False)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        os.environ.pop("HERDR_BIN_PATH", None)
        os.environ.pop("HERDR_PLUGIN_EVENT_JSON", None)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.state = Path(self.directory.name)
        os.environ["HERDR_PLUGIN_STATE_DIR"] = str(self.state)
        self.calls = []
        self.font = "Herdr Agent Icons Max"
        self.agents = [
            {"pane_id": "w1:p1", "agent": "claude"},
            {"pane_id": "w1:p2", "agent": "pi"},
        ]
        self.panes = {"w1:p1": {"pane_id": "w1:p1", "agent": "claude"}}
        self.failing_pane = None
        self.stderr = io.StringIO()
        replacement = patch.object(agent_icons, "command", self.fake_command)
        replacement.start()
        self.addCleanup(replacement.stop)

    def fake_command(self, argv):
        self.calls.append(argv)
        if argv[0] == "fc-match":
            if self.font is None:
                raise FileNotFoundError("fc-match")
            return subprocess.CompletedProcess(argv, 0, self.font + "\n", "")
        if argv[1:3] == ["agent", "list"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"agents": self.agents}}), "")
        if argv[1:3] == ["pane", "get"]:
            pane = self.panes[argv[3]]
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": pane}}), "")
        if argv[1:3] == ["pane", "report-metadata"]:
            if argv[3] == self.failing_pane:
                raise subprocess.CalledProcessError(1, argv, "", "pane not found")
            return subprocess.CompletedProcess(argv, 0, "{}", "")
        raise AssertionError(f"unexpected command {argv}")

    def run_main(self):
        with contextlib.redirect_stderr(self.stderr):
            agent_icons.main()

    def reports(self):
        result = {}
        for argv in self.calls:
            if argv[1:3] == ["pane", "report-metadata"]:
                self.assertEqual(argv[4:6], ["--source", "nulluminati.agent-icons"])
                result[argv[3]] = argv[-2:]
        return result

    def test_font_found_writes_vendor_logo(self):
        self.run_main()
        self.assertEqual(
            self.reports(),
            {
                "w1:p1": ["--token", "agent_icon="],
                "w1:p2": ["--token", "agent_icon="],
            },
        )

    def test_agents_that_report_their_own_label_get_their_font_mark(self):
        # A pane can report any label itself with `pane report-agent`, so these
        # five need no Herdr detector. The font has a mark for each label.
        self.agents = [
            {"pane_id": "w1:p1", "agent": "crush"},
            {"pane_id": "w1:p2", "agent": "kimchi"},
            {"pane_id": "w1:p3", "agent": "glm"},
            {"pane_id": "w1:p4", "agent": "deepseek"},
            {"pane_id": "w1:p5", "agent": "gpt"},
        ]
        self.run_main()
        self.assertEqual(
            self.reports(),
            {
                "w1:p1": ["--token", "agent_icon=\ue1ba"],
                "w1:p2": ["--token", "agent_icon=\ue1b8"],
                "w1:p3": ["--token", "agent_icon=\ue1b7"],
                "w1:p4": ["--token", "agent_icon=\ue1ad"],
                "w1:p5": ["--token", "agent_icon=\ue1af"],
            },
        )

    def test_logos_cover_every_mark_the_font_carries(self):
        fixtures = tomllib.loads((FIXTURES / "codepoints.toml").read_text(encoding="utf-8"))
        written = {agent: f"{ord(glyph):04X}" for agent, glyph in agent_icons.LOGOS.items()}
        self.assertEqual(written, fixtures["glyphs"])

    def test_font_missing_clears_every_token(self):
        self.font = "DejaVu Sans"
        self.run_main()
        self.assertEqual(
            self.reports(),
            {
                "w1:p1": ["--clear-token", "agent_icon"],
                "w1:p2": ["--clear-token", "agent_icon"],
            },
        )

    def test_fc_match_not_installed_counts_as_missing(self):
        self.font = None
        self.run_main()
        self.assertEqual(self.reports()["w1:p1"], ["--clear-token", "agent_icon"])

    def test_family_match_is_exact(self):
        self.font = "Herdr Agent Icons Max Extra"
        self.assertFalse(agent_icons.font_installed())
        self.font = "Foo,Herdr Agent Icons Max"
        self.assertTrue(agent_icons.font_installed())

    def test_unknown_or_missing_agent_clears_token(self):
        self.agents = [{"pane_id": "w1:p1", "agent": "zzz"}, {"pane_id": "w1:p2"}]
        self.run_main()
        self.assertEqual(
            self.reports(),
            {
                "w1:p1": ["--clear-token", "agent_icon"],
                "w1:p2": ["--clear-token", "agent_icon"],
            },
        )

    def test_event_reports_only_the_event_pane(self):
        os.environ["HERDR_PLUGIN_EVENT_JSON"] = json.dumps(
            {"event": "pane.agent_detected", "data": {"pane": {"pane_id": "w1:p1"}}}
        )
        self.run_main()
        self.assertEqual(self.reports(), {"w1:p1": ["--token", "agent_icon="]})
        self.assertFalse(any(argv[1:3] == ["agent", "list"] for argv in self.calls))

    def test_event_without_pane_reports_nothing(self):
        os.environ["HERDR_PLUGIN_EVENT_JSON"] = json.dumps({"event": "pane.agent_detected", "data": {}})
        self.run_main()
        self.assertEqual(self.reports(), {})

    def test_herdr_bin_path_is_used(self):
        os.environ["HERDR_BIN_PATH"] = "/opt/herdr"
        self.run_main()
        herdr_calls = [argv for argv in self.calls if argv[0] != "fc-match"]
        self.assertTrue(herdr_calls)
        self.assertTrue(all(argv[0] == "/opt/herdr" for argv in herdr_calls))

    def test_failed_report_does_not_stop_other_panes(self):
        self.failing_pane = "w1:p1"
        self.run_main()
        self.assertIn("w1:p2", self.reports())
        self.assertIn("pane not found", self.stderr.getvalue())

    def sequences(self):
        return [int(argv[argv.index("--seq") + 1]) for argv in self.calls if argv[1:3] == ["pane", "report-metadata"]]

    def test_report_carries_a_sequence(self):
        agent_icons.report("w1:p1", "a")
        (argv,) = self.calls
        self.assertIn("--seq", argv)

    def test_sequence_rises_after_the_clock_steps_back(self):
        # Herdr ignores a report whose --seq is not above the last one it took.
        now = 2_000_000_000_000_000_000
        with patch.object(agent_icons.time, "time_ns", return_value=now):
            agent_icons.report("w1:p1", "a")
        with patch.object(agent_icons.time, "time_ns", return_value=now - 3600 * 10**9):
            agent_icons.report("w1:p1", None)
        first, second = self.sequences()
        self.assertLess(first, second)

    def test_sequence_follows_the_clock_when_it_is_ahead(self):
        with patch.object(agent_icons.time, "time_ns", return_value=1000):
            agent_icons.report("w1:p1", "a")
        with patch.object(agent_icons.time, "time_ns", return_value=5000):
            agent_icons.report("w1:p1", "a")
        self.assertEqual(self.sequences(), [1000, 5000])

    def test_sequence_rises_across_a_restart(self):
        # A later hook run reads the last sequence from the state folder.
        (self.state / "sequence.json").write_text(json.dumps({"last": 9000}))
        with patch.object(agent_icons.time, "time_ns", return_value=1000):
            agent_icons.report("w1:p1", "a")
        self.assertEqual(self.sequences(), [9001])
        self.assertEqual(json.loads((self.state / "sequence.json").read_text()), {"last": 9001})

    def test_unreadable_sequence_file_falls_back_to_the_clock(self):
        for content in ("not json", "[]", '{"last": "x"}'):
            (self.state / "sequence.json").write_text(content)
            with patch.object(agent_icons.time, "time_ns", return_value=1000):
                agent_icons.report("w1:p1", "a")
        self.assertEqual(self.sequences(), [1000, 1000, 1000])

    def test_missing_state_dir_reports_with_the_clock(self):
        os.environ.pop("HERDR_PLUGIN_STATE_DIR")
        with patch.object(agent_icons.time, "time_ns", return_value=1000):
            agent_icons.report("w1:p1", "a")
        self.assertEqual(self.sequences(), [1000])

    def test_missing_state_folder_is_created(self):
        os.environ["HERDR_PLUGIN_STATE_DIR"] = str(self.state / "made" / "later")
        with patch.object(agent_icons.time, "time_ns", return_value=1000):
            agent_icons.report("w1:p1", "a")
        self.assertEqual(self.sequences(), [1000])
        self.assertTrue((self.state / "made" / "later" / "sequence.json").exists())

    def test_main_keeps_sequences_rising_when_the_clock_steps_back(self):
        # Every report of a run must land, also after the wall clock steps back.
        now = 2_000_000_000_000_000_000
        with patch.object(agent_icons.time, "time_ns", return_value=now):
            self.run_main()
        with patch.object(agent_icons.time, "time_ns", return_value=now - 3600 * 10**9):
            self.run_main()
        first, second, third, fourth = self.sequences()
        self.assertLess(first, second)
        self.assertLess(second, third)
        self.assertLess(third, fourth)


# Fake programs for a plugin run as its own process. The fake Herdr writes raw
# UTF-8 and records the raw bytes it receives, so a test sees what a real
# Herdr would get.
FAKE_HERDR = """#!{python}
import os, sys
from pathlib import Path
record = Path(os.environ["FAKE_RECORD"])
arguments = [os.fsencode(argument) for argument in sys.argv[1:]]
if arguments[:2] == [b"agent", b"list"]:
    # Herdr writes raw UTF-8 whatever the locale is; labels need not be ASCII.
    sys.stdout.buffer.write(
        b'{{"result": {{"agents": [{{"pane_id": "w1:p1", "agent": "claude", "label": "caf\\xc3\\xa9"}}]}}}}'
    )
elif arguments[:2] == [b"pane", b"get"]:
    # The pane that the event names, with a label that is not ASCII.
    sys.stdout.buffer.write(
        b'{{"result": {{"pane": {{"pane_id": "w1:p1", "agent": "claude", "label": "caf\\xc3\\xa9"}}}}}}'
    )
elif arguments[:2] == [b"pane", b"report-metadata"]:
    (record / "report").write_bytes(b"\\0".join(arguments))
    sys.stdout.buffer.write(b"{{}}")
else:
    sys.exit("unexpected herdr command")
"""

FAKE_FC_MATCH = """#!/bin/sh
echo "Herdr Agent Icons Max"
"""


class LocaleTests(unittest.TestCase):
    """Every agent pane gets its logo whatever the locale is."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.record = base / "record"
        self.record.mkdir()
        bin_directory = base / "bin"
        bin_directory.mkdir()
        for path, source in (
            (bin_directory / "herdr", FAKE_HERDR),
            (bin_directory / "fc-match", FAKE_FC_MATCH),
        ):
            path.write_text(source.format(python=sys.executable))
            path.chmod(0o755)
        self.environment = {
            "PATH": f"{bin_directory}:{os.environ['PATH']}",
            "HOME": str(base / "home"),
            "FAKE_RECORD": str(self.record),
        }

    def run_plugin(self, locale: dict[str, str]) -> subprocess.CompletedProcess:
        script = PLUGINS / "agent-icons" / "bin" / "agent_icons.py"
        return subprocess.run(
            [os.fsencode(sys.executable), os.fsencode(script)],
            env={key.encode(): value.encode() for key, value in {**self.environment, **locale}.items()},
            capture_output=True,
        )

    def assert_logo(self, locale: dict[str, str]) -> None:
        result = self.run_plugin(locale)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = (self.record / "report").read_bytes().split(b"\0")
        self.assertEqual(report[-2:], [b"--token", b"agent_icon=" + "\ue1a0".encode()])

    def test_utf8_locale(self):
        self.assert_logo({"LC_ALL": "C.UTF-8"})

    def test_ascii_locale(self):
        self.assert_logo({"LC_ALL": "C", "PYTHONCOERCECLOCALE": "0", "PYTHONUTF8": "0"})

    def test_latin1_locale(self):
        if "de_DE.iso88591" not in subprocess.run(["locale", "-a"], capture_output=True, text=True).stdout.split():
            self.skipTest("No Latin-1 locale is installed")
        self.assert_logo({"LC_ALL": "de_DE.iso88591"})

    def test_ascii_locale_event_path(self):
        # The pane get reply for a detected agent must decode under a locale
        # that is not UTF-8 too.
        event = json.dumps({"event": "pane.agent_detected", "data": {"pane": {"pane_id": "w1:p1"}}})
        self.assert_logo(
            {"LC_ALL": "C", "PYTHONCOERCECLOCALE": "0", "PYTHONUTF8": "0", "HERDR_PLUGIN_EVENT_JSON": event}
        )


class CommandTests(unittest.TestCase):
    def test_reply_the_locale_cannot_decode_does_not_raise(self):
        # Herdr replies in UTF-8, which a locale that is not UTF-8 cannot decode.
        # 0xff is not UTF-8 either, so it stands for such a byte under any locale.
        script = r"""import sys; sys.stdout.buffer.write(b'{"label": "\xff - build"}')"""
        reply = json.loads(agent_icons.command([sys.executable, "-c", script]).stdout)
        self.assertEqual(reply["label"].encode(errors="surrogateescape"), b"\xff - build")


if __name__ == "__main__":
    unittest.main()
