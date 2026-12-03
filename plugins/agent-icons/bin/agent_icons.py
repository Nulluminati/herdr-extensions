# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Write each agent's vendor logo to the `$agent_icon` pane token for the Herdr sidebar.

With no event it covers every agent pane (startup and the refresh action).
Driven by a Herdr event it covers only the pane that the event names.
"""

import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

TOKEN = "agent_icon"
SOURCE = "nulluminati.agent-icons"
FONT_FAMILY = "Herdr Agent Icons Max"

# Private Use Area codepoints of the Herdr Agent Icons Max font from herdr-radar.
LOGOS = {
    "claude": "\ue1a0",
    "codex": "\ue1a1",
    "opencode": "\ue1a2",
    "omp": "\ue1a3",
    "cline": "\ue1a4",
    "mastracode": "\ue1a5",
    "kimi": "\ue1a6",
    "kilo": "\ue1a7",
    "maki": "\ue1a8",
    "pi": "\ue1a9",
    "hermes": "\ue1aa",
    "cursor": "\ue1ab",
    "copilot": "\ue1ac",
    "deepseek": "\ue1ad",
    "gemini": "\ue1ae",
    "gpt": "\ue1af",
    "qwen": "\ue1b0",
    "grok": "\ue1b1",
    "agy": "\ue1b2",
    "kiro": "\ue1b3",
    "amp": "\ue1b4",
    "devin": "\ue1b5",
    "qodercli": "\ue1b6",
    "glm": "\ue1b7",
    "kimchi": "\ue1b8",
    "muse": "\ue1b9",
    "crush": "\ue1ba",
}


def command(argv: list[str]):
    # Herdr replies in UTF-8, which a locale that is not UTF-8 cannot decode.
    # surrogateescape keeps such a byte in the string instead of raising.
    return subprocess.run(argv, check=True, capture_output=True, text=True, errors="surrogateescape", timeout=30)


def herdr_bin() -> str:
    return os.environ.get("HERDR_BIN_PATH") or "herdr"


def herdr_json(*arguments: str) -> dict:
    return json.loads(command([herdr_bin(), *arguments]).stdout or "{}")


def font_installed() -> bool:
    # fc-match always returns some font, so compare the family names it reports.
    try:
        output = command(["fc-match", "--format", "%{family}\n", FONT_FAMILY]).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    families = output.replace(",", "\n").splitlines()
    return any(family.strip() == FONT_FAMILY for family in families)


def find_pane_id(value) -> str | None:
    # The pane id sits at a depth that varies by event, so search for it.
    if isinstance(value, dict):
        if isinstance(value.get("pane_id"), str):
            return value["pane_id"]
        value = list(value.values())
    if isinstance(value, list):
        for entry in value:
            found = find_pane_id(entry)
            if found:
                return found
    return None


def targets() -> list[tuple[str, str | None]]:
    event = os.environ.get("HERDR_PLUGIN_EVENT_JSON")
    if event:
        try:
            pane_id = find_pane_id(json.loads(event))
        except json.JSONDecodeError:
            pane_id = None
        if not pane_id:
            return []
        pane = herdr_json("pane", "get", pane_id).get("result", {}).get("pane") or {}
        return [(pane_id, pane.get("agent"))]
    agents = herdr_json("agent", "list").get("result", {}).get("agents") or []
    return [(agent["pane_id"], agent.get("agent")) for agent in agents if isinstance(agent.get("pane_id"), str)]


def next_sequence() -> int:
    """A --seq above every one sent before, even when the clock steps back.

    Herdr ignores a report whose --seq is not above the last one it took from
    this source for the pane, and the `herdr` call still succeeds. The sequence
    follows the clock but never falls. The state folder keeps it across runs."""
    directory = os.environ.get("HERDR_PLUGIN_STATE_DIR")
    if not directory:
        # No state folder outside Herdr, so a manual run reports with the clock.
        return time.time_ns()
    path = Path(directory) / "sequence.json"
    # Herdr makes the folder; make it here when a path misses it.
    path.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT, 0o644), "r+") as handle:
        # Hook runs for other sessions share the file, so read and write it under a lock.
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            last = int(json.loads(handle.read() or "{}").get("last", 0))
        except (ValueError, TypeError, AttributeError):
            # A damaged file falls back to the clock.
            last = 0
        sequence = max(time.time_ns(), last + 1)
        handle.seek(0)
        handle.truncate()
        json.dump({"last": sequence}, handle)
    return sequence


def report(pane_id: str, glyph: str | None) -> None:
    change = ["--token", f"{TOKEN}={glyph}"] if glyph else ["--clear-token", TOKEN]
    command(
        [herdr_bin(), "pane", "report-metadata", pane_id, "--source", SOURCE, "--seq", str(next_sequence()), *change]
    )


def failure(error: Exception) -> str:
    if isinstance(error, subprocess.CalledProcessError):
        return (error.stderr or "").strip() or str(error)
    return str(error)


def main() -> None:
    # A startup or event hook has no one to show an error to, so log it and go on.
    show_logos = font_installed()
    try:
        panes = targets()
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as error:
        print(f"agent-icons: cannot list panes: {failure(error)}", file=sys.stderr)
        return
    for pane_id, agent in panes:
        glyph = LOGOS.get(agent) if show_logos else None
        try:
            report(pane_id, glyph)
        except (OSError, subprocess.SubprocessError) as error:
            print(f"agent-icons: {pane_id}: {failure(error)}", file=sys.stderr)


if __name__ == "__main__":
    # The logo glyphs are Private Use Area codepoints that a locale that is not UTF-8
    # cannot encode as an argument, and Herdr writes and reads UTF-8 whatever the
    # locale is. In UTF-8 mode arguments, pipes and stdio are UTF-8 too.
    if not sys.flags.utf8_mode:
        os.execv(sys.executable, [sys.executable, "-X", "utf8", *sys.orig_argv[1:]])
    main()
