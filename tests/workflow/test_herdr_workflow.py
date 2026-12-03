import io
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from support.paths import PLUGINS
from support.scripts import load_script

herdr_workflow = load_script("workflow", "herdr_workflow")

TEMPLATE = """name = "Implementation"
working_dir = "~"

[[tabs]]
label = "agent"
"""


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        # herdr-plus's config directory: the templates and prompts live there, not next to the script.
        self.config = Path(temporary.name)
        (self.config / "projects").mkdir()
        (self.config / "projects" / "implementation.toml").write_text(TEMPLATE, encoding="utf-8")
        (self.config / "prompts").mkdir()
        (self.config / "prompts" / "review.md").write_text("Review.", encoding="utf-8")
        (self.config / "prompts" / "local-review.md").write_text("Local.", encoding="utf-8")
        self.environment = patch.dict(os.environ, {"HERDR_ENV": "1"})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        os.environ.pop("HERDR_BIN_PATH", None)
        # The launcher runs from other plugins' actions too, so this must not decide the config directory.
        os.environ["HERDR_PLUGIN_CONFIG_DIR"] = str(self.config / "elsewhere")
        self.workspaces = []
        self.calls = []
        self.timeouts = {}
        self.failing_workspaces = {}
        replacement = patch.object(herdr_workflow, "command", self.fake_command)
        replacement.start()
        self.addCleanup(replacement.stop)

    def fake_command(self, argv, env=None, timeout=None):
        self.calls.append(argv)
        self.timeouts[tuple(argv)] = timeout
        if argv[1:] == ["plugin", "config-dir", "cloudmanic.herdr-plus"]:
            return subprocess.CompletedProcess(argv, 0, f"{self.config}\n", "")
        if argv[1:3] == ["workspace", "list"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"workspaces": self.workspaces}}), "")
        if argv[1:3] == ["workspace", "report-metadata"]:
            if argv[3] in self.failing_workspaces:
                raise self.failing_workspaces[argv[3]]
            return subprocess.CompletedProcess(argv, 0, "{}", "")
        raise AssertionError(f"unexpected command {argv}")

    def test_template_comes_from_the_herdr_plus_config_directory(self):
        with patch.object(herdr_workflow.shutil, "which", return_value="/usr/bin/zoxide"):
            self.assertEqual(herdr_workflow.workflow_template("implementation"), TEMPLATE)

    def test_missing_herdr_plus_config_directory_names_the_path(self):
        (self.config / "projects" / "implementation.toml").unlink()
        with self.assertRaisesRegex(herdr_workflow.WorkflowError, str(self.config / "projects")):
            herdr_workflow.workflow_template("implementation")

    def test_review_agent_gets_the_prompts_from_the_herdr_plus_config_directory(self):
        with patch.object(herdr_workflow.os, "execvp") as execvp:
            herdr_workflow.launch_review_agent("local-review", "claude")
        execvp.assert_called_once_with("claude", ["claude", "--append-system-prompt", "Review.\n\nLocal."])

    def test_create_project_refuses_git_redirect_variables(self):
        with (
            patch.object(herdr_workflow.shutil, "which", return_value="/usr/bin/zoxide"),
            patch.dict(os.environ, {"GIT_WORK_TREE": "/tmp/elsewhere"}),
        ):
            with self.assertRaisesRegex(herdr_workflow.WorkflowError, "Unset GIT_WORK_TREE before creating a project"):
                herdr_workflow.create_project(Path.home() / "brand-new-project")

    def test_refresh_sidebar_reports_workflow_workspaces_only(self):
        home = Path.home().resolve()
        self.workspaces = [
            {"workspace_id": "w1", "label": "implementation · ~"},
            {"workspace_id": "w2", "label": "notes"},
            {"workspace_id": "w3", "label": "unknown · /tmp"},
        ]
        self.assertEqual(herdr_workflow.refresh_sidebar(), 1)
        reports = [argv for argv in self.calls if argv[1:3] == ["workspace", "report-metadata"]]
        self.assertEqual(
            reports,
            [
                [
                    "herdr",
                    "workspace",
                    "report-metadata",
                    "w1",
                    "--source",
                    "herdr-workflow",
                    "--token",
                    f"workflow_project={home.name}",
                    "--token",
                    "workflow_profile=implementation",
                ]
            ],
        )

    def test_refresh_sidebar_clears_tokens_from_a_renamed_workspace(self):
        self.workspaces = [
            {
                "workspace_id": "w5",
                "label": "renamed workspace",
                "tokens": {"workflow_profile": "implementation", "workflow_project": "project", "other": "x"},
            },
            {"workspace_id": "w6", "label": "notes", "tokens": {"other": "x"}},
        ]
        self.assertEqual(herdr_workflow.refresh_sidebar(), 1)
        reports = [argv for argv in self.calls if argv[1:3] == ["workspace", "report-metadata"]]
        self.assertEqual(
            reports,
            [
                [
                    "herdr",
                    "workspace",
                    "report-metadata",
                    "w5",
                    "--source",
                    "herdr-workflow",
                    "--clear-token",
                    "workflow_project",
                    "--clear-token",
                    "workflow_profile",
                ]
            ],
        )

    def test_refresh_sidebar_skips_a_workspace_whose_report_fails(self):
        # The workspace list is a snapshot, so a workspace can close before its report.
        self.workspaces = [
            {"workspace_id": "w1", "label": "implementation · ~"},
            {"workspace_id": "w2", "label": "implementation · ~"},
            {"workspace_id": "w3", "label": "renamed workspace", "tokens": {"workflow_profile": "implementation"}},
            {"workspace_id": "w4", "label": "implementation · ~"},
        ]
        self.failing_workspaces = {
            "w2": herdr_workflow.WorkflowError('{"error":{"code":"workspace_not_found"}}'),
            "w3": OSError("socket closed"),
        }
        with patch("sys.stderr", new_callable=io.StringIO) as stderr:
            self.assertEqual(herdr_workflow.refresh_sidebar(), 2)
        reported = [argv[3] for argv in self.calls if argv[1:3] == ["workspace", "report-metadata"]]
        self.assertEqual(reported, ["w1", "w2", "w3", "w4"])
        self.assertEqual(
            stderr.getvalue().splitlines(),
            [
                'herdr-workflow: cannot update the sidebar of workspace w2: {"error":{"code":"workspace_not_found"}}',
                "herdr-workflow: cannot update the sidebar of workspace w3: socket closed",
            ],
        )

    def test_sidebar_reports_use_a_short_timeout(self):
        self.workspaces = [
            {"workspace_id": "w1", "label": "implementation · ~"},
            {"workspace_id": "w2", "label": "renamed workspace", "tokens": {"workflow_project": "project"}},
        ]
        herdr_workflow.refresh_sidebar()
        reports = [argv for argv in self.calls if argv[1:3] == ["workspace", "report-metadata"]]
        self.assertEqual(len(reports), 2)
        for argv in reports:
            self.assertEqual(self.timeouts[tuple(argv)], herdr_workflow.REPORT_TIMEOUT_SECONDS)
        self.assertLess(herdr_workflow.REPORT_TIMEOUT_SECONDS, 120)


class CommandTests(unittest.TestCase):
    def test_timeout_is_passed_to_the_process_and_named_in_the_error(self):
        error = subprocess.TimeoutExpired(["herdr"], 5)
        with patch.object(herdr_workflow.subprocess, "run", side_effect=error) as run:
            with self.assertRaisesRegex(herdr_workflow.WorkflowError, "herdr did not finish within 5 seconds"):
                herdr_workflow.command(["herdr", "workspace", "list"], timeout=5)
        self.assertEqual(run.call_args.kwargs["timeout"], 5)

    def test_default_timeout_is_120_seconds(self):
        with patch.object(herdr_workflow.subprocess, "run") as run:
            herdr_workflow.command(["herdr", "workspace", "list"])
        self.assertEqual(run.call_args.kwargs["timeout"], 120)

    def test_output_that_is_not_utf8_keeps_its_bytes(self):
        result = herdr_workflow.command(["printf", "/tmp/\\377"])
        self.assertEqual(os.fsencode(result.stdout), b"/tmp/\xff")


class UnknownUserPathTests(unittest.TestCase):
    """A path with an unknown ~user leaves through the one-line error, not a Python traceback."""

    UNKNOWN_USER = "~nosuchuser/repo"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.config = Path(temporary.name)
        (self.config / "projects").mkdir()
        (self.config / "projects" / "implementation.toml").write_text(TEMPLATE, encoding="utf-8")
        self.environment = patch.dict(os.environ, {"HERDR_ENV": "1"})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        os.environ.pop("HERDR_PLUS_WORKDIR", None)
        # The template comes from Herdr Plus, and zoxide is only needed after the path is known.
        config_directory = patch.object(herdr_workflow, "herdr_plus_config_dir", return_value=self.config)
        config_directory.start()
        self.addCleanup(config_directory.stop)
        which = patch.object(herdr_workflow.shutil, "which", return_value="/usr/bin/zoxide")
        which.start()
        self.addCleanup(which.stop)

    def assert_unknown_user(self, raised):
        self.assertIn("unknown user", str(raised.exception))
        self.assertIn(self.UNKNOWN_USER, str(raised.exception))

    def test_main_returns_one_line_for_a_path_given_as_the_argument(self):
        with patch("sys.stderr", new_callable=io.StringIO) as stderr:
            self.assertEqual(herdr_workflow.main(["open", "implementation", self.UNKNOWN_USER]), 1)
        self.assertEqual(
            stderr.getvalue(),
            f"herdr-workflow: Cannot use a path with an unknown user: {self.UNKNOWN_USER}\n",
        )

    def test_main_returns_one_line_for_a_path_typed_at_the_prompt(self):
        with (
            patch.object(herdr_workflow, "terminal_stdio", nullcontext),
            patch("builtins.input", return_value=self.UNKNOWN_USER),
            patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            self.assertEqual(herdr_workflow.main(["open", "implementation", herdr_workflow.DIRECTORY_PROMPT]), 1)
        self.assertEqual(
            stderr.getvalue(),
            f"herdr-workflow: Cannot use a path with an unknown user: {self.UNKNOWN_USER}\n",
        )

    def test_repository_root_names_the_unknown_user(self):
        for value in (self.UNKNOWN_USER, "~+", "~-"):
            with self.subTest(value=value):
                with self.assertRaises(herdr_workflow.WorkflowError) as raised:
                    herdr_workflow.repository_root(Path(value))
                self.assertIn("unknown user", str(raised.exception))
                self.assertIn(value, str(raised.exception))

    def test_current_directory_names_the_unknown_user(self):
        with patch.dict(os.environ, {"HERDR_PLUS_WORKDIR": self.UNKNOWN_USER}):
            with self.assertRaises(herdr_workflow.WorkflowError) as raised:
                herdr_workflow.current_directory()
        self.assert_unknown_user(raised)

    def test_create_project_names_the_unknown_user(self):
        # A caller can run the launcher with Git variables set, which create_project refuses.
        with patch.dict(os.environ):
            for variable in (key for key in os.environ if key.startswith("GIT_")):
                os.environ.pop(variable)
            with self.assertRaises(herdr_workflow.WorkflowError) as raised:
                herdr_workflow.create_project(Path(self.UNKNOWN_USER))
        self.assert_unknown_user(raised)


class NonUtf8RepositoryTests(unittest.TestCase):
    """On Linux a directory name is a byte string, so a repository can live under a name that is not UTF-8."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.bad = base / os.fsdecode(b"\xff")
        self.good = base / "good"
        for directory in (self.bad, self.good):
            directory.mkdir()
            subprocess.run(["git", "init", "--quiet", str(directory)], check=True)
        self.escaped = os.fsencode(self.bad).decode("utf-8", "backslashreplace")

    def test_repository_root_names_the_path_that_cannot_be_a_label(self):
        with self.assertRaises(herdr_workflow.WorkflowError) as raised:
            herdr_workflow.repository_root(self.bad)
        self.assertIn(self.escaped, str(raised.exception))
        self.assertIn("UTF-8", str(raised.exception))

    def test_list_repositories_skips_the_repository_and_keeps_the_others(self):
        real_command = herdr_workflow.command

        def fake_command(argv, env=None, timeout=None):
            if argv[0] == "zoxide":
                stdout = os.fsencode(self.bad) + b"\n" + os.fsencode(self.good) + b"\n"
                return subprocess.CompletedProcess(argv, 0, os.fsdecode(stdout), "")
            return real_command(argv, env)

        with (
            patch.object(herdr_workflow, "command", fake_command),
            patch.object(herdr_workflow, "current_directory", return_value=self.bad),
        ):
            self.assertEqual(herdr_workflow.list_repositories(), [self.good])


class GitRedirectTests(unittest.TestCase):
    """An exported GIT_WORK_TREE or GIT_DIR must not replace the repository that the launcher finds."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.other = self.base / "other"
        self.target = self.base / "target"
        for directory in (self.other, self.target):
            directory.mkdir()
            subprocess.run(["git", "init", "--quiet", str(directory)], check=True, env=self.clean_env())

    def clean_env(self):
        # A Git hook exports GIT_DIR and GIT_INDEX_FILE, so Git must not inherit this environment.
        return {key: value for key, value in os.environ.items() if key not in herdr_workflow.GIT_REDIRECT_VARIABLES}

    def redirect_environment(self):
        return patch.dict(os.environ, {"GIT_DIR": str(self.other / ".git"), "GIT_WORK_TREE": str(self.other)})

    def work_tree_environment(self):
        return patch.dict(os.environ, {"GIT_WORK_TREE": str(self.other)})

    def test_repository_root_names_the_repository_that_holds_the_directory(self):
        with self.redirect_environment():
            self.assertEqual(herdr_workflow.repository_root(self.target), self.target)

    def test_repository_root_ignores_git_work_tree_without_git_dir(self):
        with self.work_tree_environment():
            self.assertEqual(herdr_workflow.repository_root(self.target), self.target)

    def test_repository_root_names_the_variables_when_a_work_tree_has_no_repository(self):
        # A bare repository can drive a work tree that has no .git of its own. Without the
        # variables Git cannot discover that repository, so the launcher must name them.
        bare = self.base / "dotfiles.git"
        work = self.base / "work"
        subprocess.run(["git", "init", "--bare", "--quiet", str(bare)], check=True, env=self.clean_env())
        work.mkdir()
        with patch.dict(os.environ, {"GIT_DIR": str(bare), "GIT_WORK_TREE": str(work)}):
            with self.assertRaisesRegex(
                herdr_workflow.WorkflowError, "Unset GIT_DIR and GIT_WORK_TREE before opening a workflow"
            ):
                herdr_workflow.repository_root(work)

    def test_list_repositories_keeps_each_repository(self):
        real_command = herdr_workflow.command

        def fake_command(argv, env=None, timeout=None):
            if argv[0] == "zoxide":
                stdout = f"{self.other}\n{self.target}\n"
                return subprocess.CompletedProcess(argv, 0, stdout, "")
            return real_command(argv, env)

        with (
            self.redirect_environment(),
            patch.object(herdr_workflow, "command", fake_command),
            patch.object(herdr_workflow, "current_directory", return_value=self.target),
        ):
            self.assertEqual(herdr_workflow.list_repositories(), [self.target, self.other])


# Fake programs for a launcher run as its own process. Each one records the raw
# bytes it receives, so a test sees what a real Herdr or Herdr Plus would get.
FAKE_HERDR = """#!{python}
import os, sys
from pathlib import Path
record = Path(os.environ["FAKE_RECORD"])
arguments = [os.fsencode(argument) for argument in sys.argv[1:]]
if arguments[:2] == [b"plugin", b"config-dir"]:
    sys.stdout.buffer.write(os.environ["FAKE_CONFIG"].encode() + b"\\n")
elif arguments[:2] == [b"plugin", b"list"]:
    root = os.environ["FAKE_PLUS_ROOT"]
    sys.stdout.write('{{"result": {{"plugins": [{{"enabled": true, "plugin_root": "%s"}}]}}}}' % root)
elif arguments[:2] == [b"workspace", b"list"]:
    workspaces = record / "workspaces.json"
    sys.stdout.write(workspaces.read_text() if workspaces.exists() else '{{"result": {{"workspaces": []}}}}')
elif arguments[:2] == [b"workspace", b"report-metadata"]:
    (record / "report").write_bytes(b"\\0".join(arguments))
    sys.stdout.write("{{}}")
else:
    sys.exit("unexpected herdr command")
"""

FAKE_HERDR_PLUS = """#!{python}
import json, os, sys
from pathlib import Path
record = Path(os.environ["FAKE_RECORD"])
label = os.fsencode(sys.argv[2])
(record / "label").write_bytes(label)
template = Path(os.environ["HERDR_PLUGIN_CONFIG_DIR"]) / "projects" / "implementation.toml"
(record / "template").write_bytes(template.read_bytes())
# Herdr keeps labels as UTF-8 text.
workspace = {{"workspace_id": "w1", "label": label.decode("utf-8", "replace")}}
(record / "workspaces.json").write_text(json.dumps({{"result": {{"workspaces": [workspace]}}}}))
"""


class DirectoryPromptTests(unittest.TestCase):
    """A space can start or end a directory name, so the prompt keeps the line as typed."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.projects = Path(temporary.name).resolve()
        for name in ("lead", " lead"):
            (self.projects / name).mkdir()

    def prompt(self, typed: str) -> Path | None:
        with (
            patch.object(herdr_workflow, "terminal_stdio", nullcontext),
            patch("builtins.input", return_value=typed),
            patch.object(herdr_workflow, "current_directory", return_value=self.projects),
        ):
            return herdr_workflow.prompt_directory()

    def completions(self, typed: str) -> list[str]:
        with patch.object(herdr_workflow, "current_directory", return_value=self.projects):
            return herdr_workflow.directory_completions(typed)

    def test_completion_offers_the_directory_that_starts_with_a_space(self):
        self.assertEqual(self.completions(" "), [" lead/"])

    def test_completed_directory_that_starts_with_a_space_keeps_the_space(self):
        completed = self.completions(" ")[0]
        self.assertEqual(self.prompt(completed), self.projects / " lead")

    def test_prompt_keeps_a_trailing_space(self):
        (self.projects / "lead").rmdir()
        (self.projects / "lead ").mkdir()
        self.assertEqual(self.prompt("lead "), self.projects / "lead ")

    def test_plain_relative_path_names_the_directory(self):
        self.assertEqual(self.prompt("lead/"), self.projects / "lead")

    def test_only_whitespace_cancels(self):
        self.assertIsNone(self.prompt("   "))


def fake_launcher(base: Path, repository_names: list[str]) -> tuple[Path, dict[str, str]]:
    """Create fake herdr, herdr-plus and zoxide plus Git repositories, for a launcher run as its own process."""
    record = base / "record"
    record.mkdir()
    config = base / "config"
    (config / "projects").mkdir(parents=True)
    (config / "projects" / "implementation.toml").write_text(TEMPLATE, encoding="utf-8")
    bin_directory = base / "bin"
    plus_root = base / "plus"
    (plus_root / "bin").mkdir(parents=True)
    bin_directory.mkdir()
    for path, source in (
        (bin_directory / "herdr", FAKE_HERDR),
        (plus_root / "bin" / "herdr-plus", FAKE_HERDR_PLUS),
        (bin_directory / "zoxide", "#!/bin/sh\n"),
    ):
        path.write_text(source.format(python=sys.executable))
        path.chmod(0o755)
    for name in repository_names:
        repository = base / name
        repository.mkdir(parents=True)
        subprocess.run(["git", "init", "--quiet", str(repository)], check=True)
    environment = {
        "PATH": f"{bin_directory}:{os.environ['PATH']}",
        "HOME": str(base / "home"),
        "HERDR_ENV": "1",
        "FAKE_RECORD": str(record),
        "FAKE_CONFIG": str(config),
        "FAKE_PLUS_ROOT": str(plus_root),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    return record, environment


class LocaleTests(unittest.TestCase):
    """A repository path that is valid UTF-8 opens the same workflow whatever the locale is."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.record, self.environment = fake_launcher(base, ["café-repo"])
        # A name that is valid UTF-8 but not ASCII, as Git prints it.
        self.repository_bytes = os.fsencode(base) + "/café-repo".encode()
        self.label = b"implementation \xc2\xb7 " + self.repository_bytes

    def run_open(self, locale: dict[str, str]) -> subprocess.CompletedProcess:
        environment = {**self.environment, **locale}
        script = PLUGINS / "workflow" / "bin" / "herdr_workflow.py"
        return subprocess.run(
            [os.fsencode(sys.executable), os.fsencode(script), b"open", b"implementation", self.repository_bytes],
            env={key.encode(): value.encode() for key, value in environment.items()},
            capture_output=True,
        )

    def assert_opens(self, locale: dict[str, str]) -> None:
        result = self.run_open(locale)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"Workflow: " + self.label + b"\n")
        self.assertEqual((self.record / "label").read_bytes(), self.label)
        template = tomllib.loads((self.record / "template").read_bytes().decode("utf-8"))
        self.assertEqual(template["name"].encode("utf-8"), self.label)
        report = (self.record / "report").read_bytes().split(b"\0")
        self.assertIn("workflow_project=café-repo".encode(), report)

    def test_utf8_locale(self):
        self.assert_opens({"LC_ALL": "C.UTF-8"})

    def test_ascii_locale(self):
        self.assert_opens({"LC_ALL": "C", "PYTHONCOERCECLOCALE": "0", "PYTHONUTF8": "0"})

    def test_latin1_locale(self):
        if "de_DE.iso88591" not in subprocess.run(["locale", "-a"], capture_output=True, text=True).stdout.split():
            self.skipTest("No Latin-1 locale is installed")
        self.assert_opens({"LC_ALL": "de_DE.iso88591"})


class TrailingWhitespaceTests(unittest.TestCase):
    """Herdr Plus trims the open argument before it looks the project up, so a
    name that ends with whitespace can never match its own workspace label."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.record, self.environment = fake_launcher(
            self.base, ["trail ", "nbsp\xa0", "two words", "parent /inner", "home "]
        )

    def run_open(self, name: str) -> subprocess.CompletedProcess:
        script = PLUGINS / "workflow" / "bin" / "herdr_workflow.py"
        return subprocess.run(
            [
                os.fsencode(sys.executable),
                os.fsencode(script),
                b"open",
                b"implementation",
                os.fsencode(self.base / name),
            ],
            env={key.encode(): value.encode() for key, value in self.environment.items()},
            capture_output=True,
        )

    def test_a_trailing_space_refuses_and_names_the_name(self):
        result = self.run_open("trail ")
        self.assertEqual(
            result.stderr.decode(),
            "herdr-workflow: Herdr Plus cannot open a directory whose name ends with whitespace: 'trail '\n",
        )
        self.assertEqual(result.returncode, 1)
        # The refusal happens before Herdr Plus is called, so no open argument reaches it.
        self.assertFalse((self.record / "label").exists())
        self.assertFalse((self.record / "workspaces.json").exists())

    def test_a_trailing_no_break_space_refuses_the_same_way(self):
        result = self.run_open("nbsp\xa0")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("'nbsp\\xa0'", result.stderr.decode())
        self.assertFalse((self.record / "label").exists())

    def test_an_internal_space_still_opens(self):
        result = self.run_open("two words")
        self.assertEqual(result.returncode, 0, result.stderr)
        label = f"implementation · {self.base / 'two words'}".encode()
        self.assertEqual((self.record / "label").read_bytes(), label)

    def test_a_parent_directory_whose_name_ends_with_whitespace_still_opens(self):
        # The whitespace sits inside the label, so the trim cannot hide it from Herdr Plus.
        result = self.run_open("parent /inner")
        self.assertEqual(result.returncode, 0, result.stderr)
        label = f"implementation · {self.base / 'parent /inner'}".encode()
        self.assertEqual((self.record / "label").read_bytes(), label)

    def test_a_home_directory_whose_name_ends_with_whitespace_refuses(self):
        # display_path shows the home directory as ~, so the label alone survives the trim.
        # Herdr Plus also trims the working directory it expands, so the path must pass too.
        self.environment["HOME"] = str(self.base / "home ")
        result = self.run_open("home ")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("'home '", result.stderr.decode())
        self.assertFalse((self.record / "label").exists())


class PullRequestReferenceTests(unittest.TestCase):
    def test_reference_names_the_repository_and_the_number(self):
        for value in (
            "owner/repo#12",
            " owner/repo#12\n",
            "https://github.com/owner/repo/pull/12",
            "https://github.com/owner/repo/pull/12/",
            "https://github.com/owner/repo/pull/12?diff=split&tab=files",
            "https://github.com/owner/repo/pull/12#issue-1",
        ):
            with self.subTest(value=value):
                self.assertEqual(herdr_workflow.parse_pr_reference(value), ("owner/repo", "12"))

    def test_url_of_a_pull_request_tab_names_the_pull_request(self):
        for value in (
            "https://github.com/owner/repo/pull/12/files",
            "https://github.com/owner/repo/pull/12/commits",
            "https://github.com/owner/repo/pull/12/checks",
            "https://github.com/owner/repo/pull/12/changes",
            "https://github.com/owner/repo/pull/12/files/",
            "https://github.com/owner/repo/pull/12/files?diff=split",
            "https://github.com/owner/repo/pull/12/files#diff-0123abcd",
            "https://github.com/owner/repo/pull/12/commits/0123abcd",
            "https://github.com/owner/repo/pull/12/files/0123abcd..4567ef01",
        ):
            with self.subTest(value=value):
                self.assertEqual(herdr_workflow.parse_pr_reference(value), ("owner/repo", "12"))

    def test_other_text_is_not_a_pull_request_reference(self):
        for value in (
            "",
            "owner/repo",
            "owner/repo#0",
            "owner/..#12",
            "https://github.com/owner/repo/issues/12",
            "https://github.com/owner/repo/pull/12files",
            "https://github.com/owner/repo/pull/123abc",
            "https://github.com/owner/repo/pull/12/files and more",
            "https://github.com/owner/repo/pull/12/files\nowner/repo#13",
            "https://github.example.com/owner/repo/pull/12",
        ):
            with self.subTest(value=value):
                with self.assertRaisesRegex(herdr_workflow.WorkflowError, "pull request URL"):
                    herdr_workflow.parse_pr_reference(value)


class ManifestTests(unittest.TestCase):
    def setUp(self):
        with open(PLUGINS / "workflow" / "herdr-plugin.toml", "rb") as manifest:
            self.manifest = tomllib.load(manifest)

    def test_manifest_id(self):
        self.assertEqual(self.manifest["id"], "nulluminati.workflow")

    def test_startup_and_refresh_action_refresh_the_sidebar(self):
        command = ["python3", "bin/herdr_workflow.py", "refresh-sidebar"]
        self.assertEqual([startup["command"] for startup in self.manifest["startup"]], [command])
        self.assertEqual(
            [(action["id"], action["command"]) for action in self.manifest["actions"]],
            [("refresh", command)],
        )
