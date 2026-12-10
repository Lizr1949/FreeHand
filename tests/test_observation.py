"""The watcher reports facts only: failures, repeated reads, a long tool chain. It never advises."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from freehand.runtime.observation import ContextWatch, LONG_CHAIN, MAX_NOTES  # noqa: E402


def ok(code: int = 0) -> str:
    return "done\n[exit %d, 0.1s]" % code


def timeout() -> str:
    return "still running\n[killed after 120s timeout]"


def run(watch: ContextWatch, command: str, result: str = None) -> None:
    watch.observe_tool("bash", {"command": command}, ok() if result is None else result)


def test_query_commands_exit_one_is_not_a_failure(tmp_path):
    watch = ContextWatch(tmp_path)
    for _ in range(4):
        run(watch, "grep missing src/x.py", ok(1))
    assert watch.note(1) is None


def test_other_exit_one_is_a_failure_and_codes_are_listed(tmp_path):
    watch = ContextWatch(tmp_path)
    for command in ("pytest -q", "tsc --noEmit", "npm test", "pytest tests/test_x.py"):
        run(watch, command, ok(1))
    note = watch.note(1)
    assert note is not None
    assert "4 bash calls failed" in note
    assert "1, 1, 1, 1" in note
    assert "compact" not in note and "compress" not in note


def test_timeout_is_a_failure(tmp_path):
    watch = ContextWatch(tmp_path)
    for _ in range(4):
        run(watch, "sleep 999", timeout())
    note = watch.note(1)
    assert note is not None and "timeout" in note


def test_failures_need_a_note_gap_and_are_budgeted(tmp_path):
    watch = ContextWatch(tmp_path)
    for _ in range(4):
        run(watch, "false", ok(1))
    assert watch.note(1) is not None
    for _ in range(4):
        run(watch, "false", ok(1))
    assert watch.note(2) is None                 # fewer than 5 turns later
    assert watch.note(6) is not None
    for _ in range(4):
        run(watch, "false", ok(1))
    assert watch.note(11) is not None
    for _ in range(4):
        run(watch, "false", ok(1))
    assert watch.note(16) is None                # MAX_NOTES reached
    assert watch.notes_sent == MAX_NOTES


def test_repeated_read_of_the_same_file(tmp_path):
    watch = ContextWatch(tmp_path)
    for _ in range(3):
        run(watch, "cat src/x.py")
    note = watch.note(1)
    assert note is not None and "src/x.py" in note
    assert "appeared in 3" in note


def test_reads_through_head_and_sed_are_recognised(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "x.py").write_text("x\n")
    watch = ContextWatch(tmp_path)
    for command in ("head -n 20 src/x.py", "sed -n '1,40p' src/x.py", "cat src/x.py"):
        run(watch, command)
    note = watch.note(1)
    assert note is not None and "src/x.py" in note


def test_writes_are_not_reads(tmp_path):
    watch = ContextWatch(tmp_path)
    for command in ("cat > src/x.py", "sed -i 's/a/b/' src/x.py", "tee src/x.py"):
        run(watch, command)
    assert watch.note(1) is None


def test_long_chain_is_not_reset_by_text(tmp_path):
    watch = ContextWatch(tmp_path)
    for i in range(LONG_CHAIN - 1):
        run(watch, "true %d" % i)                 # the agent may write prose between calls; the counter ignores it
    assert watch.note(1) is None
    run(watch, "true last")
    note = watch.note(1)
    assert note is not None and "%d bash calls" % LONG_CHAIN in note


def test_compaction_resets_the_chain_and_pending_notes(tmp_path):
    watch = ContextWatch(tmp_path)
    for i in range(LONG_CHAIN - 1):
        run(watch, "true %d" % i)
    watch.mark_compacted()
    run(watch, "true last")
    assert watch.note(1) is None
