# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Write each Codex agent's context use and estimated cost to pane tokens for the Herdr sidebar.

`$codex_context` shows `ctx 7%` and `$codex_cost` shows `$0.533`, in the same form as the
Claude and pi tokens. Codex writes token counts to its session log; the cost uses pi's
price list, so Codex and pi price a model the same way.

With no event it covers every Codex pane (startup and the refresh action).
Driven by a Herdr event it covers only the pane that the event names.
A pane that no longer runs Codex has its Codex values cleared.
"""

import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

SOURCE = "nulluminati.codex-usage"
CONTEXT_TOKEN = "codex_context"
COST_TOKEN = "codex_cost"
# pi's providers for OpenAI models, in the order to look up a price.
PRICE_PROVIDERS = ("openai-codex", "openai")


def command(argv: list[str]):
    return subprocess.run(argv, check=True, capture_output=True, encoding="utf-8", timeout=30)


def herdr_bin() -> str:
    return os.environ.get("HERDR_BIN_PATH") or "herdr"


def herdr_json(*arguments: str) -> dict:
    return json.loads(command([herdr_bin(), *arguments]).stdout or "{}")


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def pi_agent_dir() -> Path:
    return Path(os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi" / "agent")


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


def panes_in_scope() -> list[dict]:
    event = os.environ.get("HERDR_PLUGIN_EVENT_JSON")
    wanted = None
    if event:
        try:
            wanted = find_pane_id(json.loads(event))
        except json.JSONDecodeError:
            wanted = None
        if not wanted:
            return []
    # A pane that no longer runs Codex is not in `agent list`, but it keeps the Codex tokens.
    # So work from `pane list`, which holds every pane, and keep the ones with Codex work.
    panes = herdr_json("pane", "list").get("result", {}).get("panes") or []
    return [
        pane
        for pane in panes
        if isinstance(pane.get("pane_id"), str)
        and wanted in (None, pane["pane_id"])
        and (pane.get("agent") == "codex" or shows_codex_values(pane))
    ]


def shows_codex_values(pane: dict) -> bool:
    tokens = pane.get("tokens")
    return isinstance(tokens, dict) and (CONTEXT_TOKEN in tokens or COST_TOKEN in tokens)


def session_log(agent: dict) -> Path | None:
    session = agent.get("agent_session") or {}
    value = session.get("value")
    if not isinstance(value, str) or not value:
        return None
    if session.get("kind") == "path":
        return Path(value) if Path(value).is_file() else None
    # Codex names a session log `rollout-<time>-<session id>.jsonl`, in a folder per day.
    found = sorted((codex_home() / "sessions").glob(f"*/*/*/rollout-*-{value}.jsonl"))
    return found[-1] if found else None


def session_id(path: Path) -> str | None:
    """The session id in the first line of a log: its `session_meta`."""
    try:
        with path.open("rb") as handle:
            entry = json.loads(handle.readline())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    payload = entry.get("payload") if isinstance(entry, dict) and entry.get("type") == "session_meta" else None
    if not isinstance(payload, dict):
        return None
    # Older Codex versions write only `id`, which is then the session id.
    value = payload.get("session_id") or payload.get("id")
    return value if isinstance(value, str) else None


def subagent_logs(path: Path) -> list[Path]:
    """The logs of the subagents of the session whose log is `path`.

    A Codex subagent writes its own log, named with its own id, that carries the session id of its parent.
    """
    wanted = session_id(path)
    if wanted is None:
        return []
    root = codex_home() / "sessions"
    # A subagent starts after its parent, so its log is in the parent's day folder or a later one.
    # Skip the earlier folders: reading the first line of every old log on each refresh adds up.
    start = path.parent.relative_to(root).as_posix() if path.parent.is_relative_to(root) else ""
    logs = []
    for other in sorted(root.glob("*/*/*/rollout-*.jsonl")):
        if other != path and other.parent.relative_to(root).as_posix() >= start and session_id(other) == wanted:
            logs.append(other)
    return logs


def read_usage(path: Path) -> tuple[list[tuple[str | None, dict]], dict | None]:
    """The model and the token use of each model call, and the last token count with a context size."""
    model = None
    calls = []
    last = None
    seen_total = None
    torn = 0
    # Codex writes the log as it runs, so a killed or crashed Codex can leave a torn last line.
    # Decode each line apart: one unreadable line costs that line, not the whole run.
    with path.open("rb") as handle:
        for raw in handle:
            try:
                line = raw.decode("utf-8")
            except UnicodeDecodeError:
                torn += 1
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            payload = entry.get("payload") if isinstance(entry, dict) else None
            if not isinstance(payload, dict):
                continue
            if entry.get("type") == "turn_context" and isinstance(payload.get("model"), str):
                model = payload["model"]
            info = payload.get("info") if payload.get("type") == "token_count" else None
            if not isinstance(info, dict) or not isinstance(info.get("last_token_usage"), dict):
                continue
            # Codex can repeat a count without a new model call. The running total then stays the same.
            if info.get("total_token_usage") == seen_total:
                continue
            seen_total = info.get("total_token_usage")
            calls.append((model, info["last_token_usage"]))
            last = info
    if torn:
        print(f"codex-usage: {path}: skipped {torn} line(s) that are not valid UTF-8", file=sys.stderr)
    return calls, last


def load_price(model: str | None) -> dict | None:
    if not model:
        return None
    try:
        store = json.loads((pi_agent_dir() / "models-store.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    for provider in PRICE_PROVIDERS:
        for entry in (store.get(provider) or {}).get("models") or []:
            if isinstance(entry, dict) and entry.get("id") == model and isinstance(entry.get("cost"), dict):
                return entry["cost"]
    return None


def call_cost(usage: dict, price: dict) -> float:
    """The cost of one model call in dollars, as pi's calculateCost works it out."""

    def count(name):
        value = usage.get(name)
        return value if isinstance(value, (int, float)) else 0

    cached = count("cached_input_tokens")
    written = count("cache_write_input_tokens")
    # Codex counts cached and cache-write tokens inside input_tokens; pi counts them apart.
    total_input = count("input_tokens")
    rates = price
    threshold = -1
    for tier in price.get("tiers") or []:
        above = tier.get("inputTokensAbove", -1)
        if total_input > above > threshold:
            rates, threshold = tier, above
    return (
        (total_input - cached - written) * rates.get("input", 0)
        + cached * rates.get("cacheRead", 0)
        + written * rates.get("cacheWrite", 0)
        + count("output_tokens") * rates.get("output", 0)
    ) / 1_000_000


def tokens(pane: dict) -> tuple[str | None, str | None]:
    path = session_log(pane)
    if path is None:
        return None, None
    # The context window is the pane's own: its log only. The cost is the session's: subagents too.
    calls, last = read_usage(path)
    for other in subagent_logs(path):
        calls += read_usage(other)[0]
    context = None
    window = (last or {}).get("model_context_window")
    used = ((last or {}).get("last_token_usage") or {}).get("total_tokens")
    if isinstance(window, (int, float)) and window > 0 and isinstance(used, (int, float)):
        context = f"ctx {round(100 * used / window)}%"
    # The user can change the model during a session, so each call has the price of its own model.
    # A call of a model with no price adds nothing.
    prices = {model: load_price(model) for model in {model for model, _ in calls}}
    priced = [call_cost(usage, prices[model]) for model, usage in calls if prices[model]]
    cost = f"${sum(priced):.3f}" if priced else None
    return context, cost


def next_sequence() -> int:
    """Herdr silently ignores reports whose sequence does not increase."""
    directory = os.environ.get("HERDR_PLUGIN_STATE_DIR")
    if not directory:
        # Manual runs outside Herdr have no shared state directory.
        return time.time_ns()
    path = Path(directory) / "sequence.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT, 0o644), "r+") as handle:
        # Startup and event hooks can allocate sequences at the same time.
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


def report(pane_id: str, context: str | None, cost: str | None) -> None:
    changes = []
    for name, value in ((CONTEXT_TOKEN, context), (COST_TOKEN, cost)):
        changes += ["--token", f"{name}={value}"] if value else ["--clear-token", name]
    command(
        [herdr_bin(), "pane", "report-metadata", pane_id, "--source", SOURCE, "--seq", str(next_sequence()), *changes]
    )


def failure(error: Exception) -> str:
    if isinstance(error, subprocess.CalledProcessError):
        return (error.stderr or "").strip() or str(error)
    return str(error)


def main() -> None:
    # A startup or event hook has no one to show an error to, so log it and go on.
    try:
        panes = panes_in_scope()
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as error:
        print(f"codex-usage: cannot list panes: {failure(error)}", file=sys.stderr)
        return
    for pane in panes:
        pane_id = pane["pane_id"]
        try:
            if pane.get("agent") == "codex":
                report(pane_id, *tokens(pane))
            # A pane keeps its Codex values after Codex exits or another agent starts there.
            # Both leave stale values, so they must go.
            else:
                report(pane_id, None, None)
        except (OSError, subprocess.SubprocessError) as error:
            print(f"codex-usage: {pane_id}: {failure(error)}", file=sys.stderr)


if __name__ == "__main__":
    main()
