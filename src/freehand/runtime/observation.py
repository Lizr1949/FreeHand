"""Fact-only observations about the shape of a tool run.

The watcher never decides anything and never names compaction: it reports what happened (failed commands, a target
read repeatedly, a long chain of calls) so the model can decide whether to change approach or edit its context.
Notes ride the next model request through the agent's existing note queue; they never start a request of their own.
"""
from __future__ import annotations

import os
import re
import shlex
from collections import deque
from pathlib import Path
from typing import Any

FAILURE_STREAK = 4
REPEAT_WINDOW = 20
REPEAT_LIMIT = 3
REPEAT_COOLDOWN = 10
LONG_CHAIN = 12
MAX_NOTES = 3
MIN_TURN_GAP = 5
# Commands whose exit 1 means "nothing matched", not "the command failed".
QUERY_VERBS = {"grep", "rg", "diff", "test", "["}
# Commands whose non-flag operands are unambiguously files being read.
READ_VERBS = {"cat", "head", "tail", "wc", "stat", "file", "sed"}

_EXIT = re.compile(r"\[exit (-?\d+), [0-9.]+s\]\s*$")
_TIMEOUT = "[killed after "


def _command_verb(command: str) -> tuple[str, list[str]]:
    try:
        parts = shlex.split(command, posix=True)
    except ValueError:
        return "", []
    i = 0
    while i < len(parts) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", parts[i]):
        i += 1                        # leading FOO=bar assignments
    if i >= len(parts):
        return "", []
    return os.path.basename(parts[i]), parts[i + 1:]


def _looks_like_path(value: str, workdir: Path) -> bool:
    if not value or value.startswith("-") or value in ("/dev/null", "NUL"):
        return False
    if value.startswith("~"):
        return True
    if "/" in value or "\\" in value or "." in Path(value).name:
        return True
    try:
        return (workdir / value).exists()
    except OSError:
        return False


def _read_targets(command: str, workdir: Path) -> set[str]:
    """Files a bash command is reading, or an empty set when the command is not an unambiguous read."""
    if any(mark in command for mark in (">", ">>", "tee", " -i", "--in-place")):
        return set()                  # a write (or an in-place edit) is not a read
    verb, args = _command_verb(command)
    if verb not in READ_VERBS:
        return set()
    if verb == "sed":
        # Only `sed -n ...` reads; -e/-f make the script boundary ambiguous, so leave those alone.
        if any(flag in args for flag in ("-e", "--expression", "-f", "--file")):
            return set()
        if not any(flag in args for flag in ("-n", "--quiet", "--silent")):
            return set()
        operands = [arg for arg in args if not arg.startswith("-")]
        if len(operands) < 2:
            return set()
        operands = operands[1:]       # drop the sed script (`1,200p`, `/foo/p`)
    else:
        operands = [arg for arg in args if not arg.startswith("-")]
    targets: set[str] = set()
    for operand in operands:
        if not _looks_like_path(operand, workdir):
            continue
        operand = os.path.expanduser(operand)
        target = operand if os.path.isabs(operand) else os.path.join(str(workdir), operand)
        targets.add(os.path.normpath(target))
    return targets


def _bash_exit(result: str) -> tuple[int | None, bool]:
    """(exit code, timed out) from the tail the bash tool appends to every result."""
    if _TIMEOUT in result:
        return None, True
    matches = list(_EXIT.finditer(result))
    if not matches:
        return None, False
    try:
        return int(matches[-1].group(1)), False
    except ValueError:
        return None, False


class ContextWatch:
    """One run's factual observations. Call note(turn) before a request and observe_tool() after each tool."""

    def __init__(self, workdir: Any = "/app") -> None:
        self.workdir = Path(workdir)
        self.last_signal: str | None = None
        self._failures: list[str] = []
        self._chain = 0
        self._calls = 0
        self._window: deque[set[str]] = deque(maxlen=REPEAT_WINDOW)
        self._cooldown: dict[str, int] = {}
        self._pending: list[tuple[str, str]] = []
        self.notes_sent = 0
        self._last_turn = -10**9

    def observe_tool(self, name: str | None, args: dict[str, Any], result: str) -> None:
        if name != "bash":
            return
        self._calls += 1
        self._chain += 1
        command = str((args or {}).get("command") or "")
        code, timed_out = _bash_exit(str(result or ""))
        verb, _ = _command_verb(command)
        failed = timed_out or (code is not None and code != 0)
        if failed and code == 1 and verb in QUERY_VERBS:
            failed = False            # grep/rg/diff/test: no match is a normal answer
        if failed:
            self._failures.append("timeout" if timed_out else str(code))
            if len(self._failures) >= FAILURE_STREAK:
                codes = ", ".join(self._failures)
                self._queue("failure",
                            "[harness] Observation: the last %d bash calls failed (exit codes: %s)."
                            % (len(self._failures), codes))
                self._failures = []
        else:
            self._failures = []
        targets = _read_targets(command, self.workdir)
        # Every bash call takes a slot, even when it reads nothing, so old targets age out of the window.
        self._window.append(targets)
        if targets:
            self._check_repeats()
        if self._chain >= LONG_CHAIN:
            self._queue("chain",
                        "[harness] Observation: %d bash calls have run in this turn." % self._chain)
            self._chain = 0

    def note(self, turn: int) -> str | None:
        if self.notes_sent >= MAX_NOTES or not self._pending:
            return None
        if turn - self._last_turn < MIN_TURN_GAP:
            return None
        signal, text = self._pending.pop(0)
        self.last_signal = signal
        self.notes_sent += 1
        self._last_turn = turn
        return text

    def mark_compacted(self) -> None:
        """The history was just rewritten: old observations no longer describe what the model sees."""
        self._failures = []
        self._chain = 0
        self._window.clear()
        self._cooldown.clear()
        self._pending.clear()

    def _queue(self, signal: str, text: str) -> None:
        if all(existing != text for _, existing in self._pending):
            self._pending.append((signal, text))

    def _check_repeats(self) -> None:
        counts: dict[str, int] = {}
        for targets in self._window:
            for target in targets:
                counts[target] = counts.get(target, 0) + 1
        for target, count in counts.items():
            if count < REPEAT_LIMIT or self._cooldown.get(target, -1) > self._calls:
                continue
            self._queue("repeat",
                        "[harness] Observation: %s appeared in %d of the last %d bash calls."
                        % (target, count, len(self._window)))
            self._cooldown[target] = self._calls + REPEAT_COOLDOWN
            self._window = deque((targets - {target} for targets in self._window), maxlen=REPEAT_WINDOW)
            break                     # one repeated target per observation
