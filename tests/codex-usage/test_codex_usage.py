import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from support.paths import ROOT
from support.scripts import load_script

FIXTURES = ROOT / "tests/codex-usage/fixtures"
codex_usage = load_script("codex-usage", "codex_usage")


def codex(pane_id, session="s-1"):
    return {"pane_id": pane_id, "agent": "codex", "agent_session": {"agent": "codex", "kind": "id", "value": session}}


class CodexUsageTests(unittest.TestCase):
    def setUp(self):
        state = self.enterContext(tempfile.TemporaryDirectory())
        self.environment = patch.dict(
            os.environ,
            {
                "HERDR_PLUGIN_STATE_DIR": state,
                "CODEX_HOME": str(FIXTURES / "codex"),
                "PI_CODING_AGENT_DIR": str(FIXTURES / "pi"),
            },
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        os.environ.pop("HERDR_BIN_PATH", None)
        os.environ.pop("HERDR_PLUGIN_EVENT_JSON", None)
        self.calls = []
        self.panes = [codex("w1:p1"), {"pane_id": "w1:p2", "agent": "claude"}]
        self.failing_pane = None
        self.stderr = io.StringIO()
        replacement = patch.object(codex_usage, "command", self.fake_command)
        replacement.start()
        self.addCleanup(replacement.stop)

    def fake_command(self, argv):
        self.calls.append(argv)
        if argv[1:3] == ["pane", "list"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": self.panes}}), "")
        if argv[1:3] == ["pane", "report-metadata"]:
            if argv[3] == self.failing_pane:
                raise subprocess.CalledProcessError(1, argv, "", "pane not found")
            return subprocess.CompletedProcess(argv, 0, "{}", "")
        raise AssertionError(f"unexpected command {argv}")

    def run_main(self):
        with contextlib.redirect_stderr(self.stderr):
            codex_usage.main()

    def reports(self):
        result = {}
        for argv in self.calls:
            if argv[1:3] == ["pane", "report-metadata"]:
                self.assertEqual(argv[4:6], ["--source", "nulluminati.codex-usage"])
                result[argv[3]] = argv[8:]
        return result

    def test_update_and_clear_advance_the_sequence_when_the_clock_steps_back(self):
        with patch.object(codex_usage.time, "time_ns", side_effect=[100, 50, 50]):
            codex_usage.report("w1:p1", "ctx 10%", "$0.100")
            codex_usage.report("w1:p1", "ctx 99%", "$9.999")
            codex_usage.report("w1:p1", None, None)
        self.assertEqual([int(argv[argv.index("--seq") + 1]) for argv in self.calls], [100, 101, 102])

    def test_codex_pane_gets_context_and_estimated_cost(self):
        self.run_main()
        # Call 1: 600 input, 400 cached, 100 output at the base price. A repeated count is not
        # charged twice. Call 2: 300000 input tokens pass 272000, so the tier price applies.
        self.assertEqual(
            self.reports(),
            {
                "w1:p1": ["--token", "codex_context=ctx 60%", "--token", "codex_cost=$0.457"],
            },
        )

    def test_utf8_pane_title_in_ascii_locale(self):
        state = Path(os.environ["HERDR_PLUGIN_STATE_DIR"])
        pane = {**codex("w1:p1"), "title": "café"}
        reply = json.dumps({"result": {"panes": [pane]}}, ensure_ascii=False)
        herdr = state / "herdr"
        herdr.write_text(
            '#!/bin/sh\ncase "$1 $2" in\n'
            f"  \"pane list\") echo '{reply}' ;;\n"
            '  "pane report-metadata") printf "%s\\n" "$@" > "$HERDR_PLUGIN_STATE_DIR/report" ;;\n'
            "  *) exit 1 ;;\nesac\n",
            encoding="utf-8",
        )
        herdr.chmod(0o755)
        result = subprocess.run(
            [sys.executable, codex_usage.__file__],
            env={
                **os.environ,
                "HERDR_BIN_PATH": str(herdr),
                "LC_ALL": "C",
                "PYTHONCOERCECLOCALE": "0",
                "PYTHONUTF8": "0",
            },
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        report = (state / "report").read_text().splitlines()
        self.assertEqual(report[2], "w1:p1")
        self.assertEqual(report[7:], ["--token", "codex_context=ctx 60%", "--token", "codex_cost=$0.457"])

    def test_unknown_model_shows_context_only(self):
        os.environ["PI_CODING_AGENT_DIR"] = str(FIXTURES / "missing")
        self.run_main()
        self.assertEqual(self.reports()["w1:p1"], ["--token", "codex_context=ctx 60%", "--clear-token", "codex_cost"])

    def test_a_model_change_prices_each_call_at_its_own_model(self):
        self.panes = [codex("w1:p1", session="s-model-change")]
        self.run_main()
        # 100000 input and 10000 output tokens at gpt-6.1-sol ($0.300), then at gpt-6.1-mini ($0.140).
        self.assertEqual(self.reports()["w1:p1"], ["--token", "codex_context=ctx 22%", "--token", "codex_cost=$0.440"])

    def test_calls_of_an_unpriced_model_do_not_hide_the_cost_of_priced_calls(self):
        self.panes = [codex("w1:p1", session="s-unknown-model")]
        self.run_main()
        self.assertEqual(self.reports()["w1:p1"], ["--token", "codex_context=ctx 22%", "--token", "codex_cost=$0.300"])

    def test_the_cost_adds_the_calls_of_subagents_in_their_own_logs(self):
        # The subagent log, a day later, shares the session id: one gpt-6.1-mini call ($0.140).
        # Another session's log on that day is not counted. The context comes from the pane's own log.
        self.panes = [codex("w1:p1", session="s-parent")]
        self.run_main()
        self.assertEqual(self.reports()["w1:p1"], ["--token", "codex_context=ctx 22%", "--token", "codex_cost=$0.440"])

    def test_a_subagent_does_not_add_to_another_session(self):
        self.panes = [codex("w1:p1", session="s-other")]
        self.run_main()
        self.assertEqual(self.reports()["w1:p1"], ["--token", "codex_context=ctx 22%", "--token", "codex_cost=$0.300"])

    def test_a_torn_utf8_line_costs_one_line_not_the_run(self):
        # A Codex process killed mid-write leaves a last line that stops inside a multi-byte character.
        self.panes = [codex("w1:p1", session="s-torn"), codex("w1:p3", session="s-1")]
        self.run_main()
        self.assertEqual(
            self.reports(),
            {
                "w1:p1": ["--token", "codex_context=ctx 60%", "--token", "codex_cost=$0.457"],
                "w1:p3": ["--token", "codex_context=ctx 60%", "--token", "codex_cost=$0.457"],
            },
        )
        self.assertNotIn("UnicodeDecodeError", self.stderr.getvalue())
        self.assertIn("s-torn.jsonl", self.stderr.getvalue())
        self.assertIn("skipped 1 line(s) that are not valid UTF-8", self.stderr.getvalue())

    def test_missing_session_log_clears_both_tokens(self):
        self.panes = [codex("w1:p1", session="unknown")]
        self.run_main()
        self.assertEqual(self.reports()["w1:p1"], ["--clear-token", "codex_context", "--clear-token", "codex_cost"])

    def test_codex_without_a_session_clears_both_tokens(self):
        self.panes = [{"pane_id": "w1:p1", "agent": "codex"}]
        self.run_main()
        self.assertEqual(self.reports()["w1:p1"], ["--clear-token", "codex_context", "--clear-token", "codex_cost"])

    def test_a_pane_that_no_longer_runs_codex_loses_its_codex_values(self):
        self.panes = [
            {
                "pane_id": "w1:p2",
                "agent": "claude",
                "tokens": {"codex_context": "ctx 60%", "codex_cost": "$0.457", "claude_cost": "$1.000"},
            }
        ]
        self.run_main()
        self.assertEqual(
            self.reports(),
            {
                "w1:p2": ["--clear-token", "codex_context", "--clear-token", "codex_cost"],
            },
        )

    def test_a_pane_with_no_agent_loses_its_codex_values(self):
        # After Codex exits the pane runs a shell: it is in `pane list` with no agent.
        self.panes = [{"pane_id": "w1:p2", "tokens": {"codex_context": "ctx 60%", "codex_cost": "$0.457"}}]
        self.run_main()
        self.assertEqual(
            self.reports(),
            {
                "w1:p2": ["--clear-token", "codex_context", "--clear-token", "codex_cost"],
            },
        )

    def test_a_pane_with_no_codex_work_is_left_alone(self):
        self.panes = [
            {"pane_id": "w1:p2", "agent": "claude", "tokens": {"claude_cost": "$1.000"}},
            {"pane_id": "w1:p3", "tokens": {"herdboard_card": "card"}},
            {"pane_id": "w1:p4"},
        ]
        self.run_main()
        self.assertEqual(self.reports(), {})

    def test_an_event_clears_the_codex_values_of_its_pane_after_an_agent_change(self):
        self.panes = [codex("w1:p1"), {"pane_id": "w1:p2", "agent": "pi", "tokens": {"codex_cost": "$0.457"}}]
        os.environ["HERDR_PLUGIN_EVENT_JSON"] = json.dumps(
            {"event": "pane.agent_detected", "data": {"pane_id": "w1:p2"}}
        )
        self.run_main()
        self.assertEqual(
            self.reports(),
            {
                "w1:p2": ["--clear-token", "codex_context", "--clear-token", "codex_cost"],
            },
        )

    def test_an_event_clears_the_codex_values_of_its_pane_when_the_agent_is_gone(self):
        self.panes = [codex("w1:p1"), {"pane_id": "w1:p2", "tokens": {"codex_cost": "$0.457"}}]
        os.environ["HERDR_PLUGIN_EVENT_JSON"] = json.dumps(
            {"event": "pane.agent_detected", "data": {"pane_id": "w1:p2"}}
        )
        self.run_main()
        self.assertEqual(self.reports(), {"w1:p2": ["--clear-token", "codex_context", "--clear-token", "codex_cost"]})

    def test_event_reports_only_the_event_pane(self):
        self.panes.append(codex("w1:p3"))
        os.environ["HERDR_PLUGIN_EVENT_JSON"] = json.dumps(
            {"event": "pane.agent_status_changed", "data": {"pane_id": "w1:p3"}}
        )
        self.run_main()
        self.assertEqual(list(self.reports()), ["w1:p3"])

    def test_event_without_pane_reports_nothing(self):
        os.environ["HERDR_PLUGIN_EVENT_JSON"] = json.dumps({"event": "pane.agent_status_changed", "data": {}})
        self.run_main()
        self.assertEqual(self.reports(), {})

    def test_herdr_bin_path_is_used(self):
        os.environ["HERDR_BIN_PATH"] = "/opt/herdr"
        self.run_main()
        self.assertTrue(all(argv[0] == "/opt/herdr" for argv in self.calls))

    def test_failed_report_does_not_stop_other_panes(self):
        self.panes = [codex("w1:p1"), codex("w1:p3")]
        self.failing_pane = "w1:p1"
        self.run_main()
        self.assertIn("w1:p3", self.reports())
        self.assertIn("pane not found", self.stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
