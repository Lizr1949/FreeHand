"""Opt-in summaries use only scripted APIs, and never rewrite the retained native suffix."""
from __future__ import annotations

import ast
import copy
import json
from pathlib import Path

import pytest

from fakes import FakeResponses, call, load_runtime, make_session, say, transcript
from fake_providers import FakeAnthropic, FakeChat, text as anthropic_text
from freehand.runtime import compaction as c, providers


def user(text):
    return {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}


def history(provider="openai-responses"):
    items = [user("old user request\n" + "x" * 12000), say("old progress\n" + "y" * 6000),
             user("recent request\n" + "z" * 1200)]
    return providers.convert(items, providers.RESPONSES, provider)


def agent(tmp_path, url="http://127.0.0.1:1", provider=providers.RESPONSES, **config):
    opts = {"enabled": True, "model_triggered": False, "threshold_tokens": 2000, "keep_recent_tokens": 200}
    opts.update(config.pop("compaction", {}))
    h = make_session(tmp_path, url, provider=provider, compaction=opts, **config)
    mod = load_runtime(h)
    a = mod.Agent(h)
    a.load_config()
    a.provider = mod._providers.get(provider)
    a.credentials = lambda force_refresh=False: ("test-key", "api_key")
    a.load_prompt()
    a.items = history(provider)
    a.save_transcript()
    a.save_meta()
    return a, mod


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT, providers.ANTHROPIC])
def test_summary_and_continuation_use_current_provider_and_preserve_tail(tmp_path, provider):
    server = {providers.RESPONSES: lambda: FakeResponses([[say("checkpoint")], [say("finished")]]),
              providers.CHAT: lambda: FakeChat([{"content": "checkpoint"}, {"content": "finished"}]),
              providers.ANTHROPIC: lambda: FakeAnthropic([[anthropic_text("checkpoint")],
                                                        [anthropic_text("finished")]])}[provider]()
    try:
        a, _ = agent(tmp_path, server.url, provider, reasoning_effort="low")
        events = []
        a.observer = lambda kind, data: events.append((kind, data))
        original = copy.deepcopy(a.items)
        status, reply = a.run_turn(interactive=True)
        assert (status, reply) == ("replied", "finished")
        assert len(server.requests) == 2
        assert not server.requests[0].get("tools")
        assert server.requests[1]["tools"]
        assert server.requests[0]["model"] == server.requests[1]["model"]
        assert a.items[1] == original[-1]
        assert c.text(a.items[0]["content"]) == c.PREFIX + "checkpoint" + c.SUFFIX
        archives = list(a.out_dir.glob("compaction-*.json"))
        assert len(archives) == 1
        assert json.loads(archives[0].read_text())["items"] == original
        assert a.meta["model_calls"] == 2
        assert a.meta["input_tokens"] >= 2000
        assert [x for x in events if x[0] == "compaction"]
        streamed = str([x for x in events if x[0] == "stream"])
        assert "checkpoint" not in streamed
        assert "finished" in streamed
        assert c.context_tokens(a) >= a.meta["last_context_tokens"]
        records = [json.loads(line) for line in (a.log_dir / "journal.jsonl").read_text().splitlines()]
        assert len([r for r in records if r.get("purpose") == "compaction"]) == 1
    finally:
        server.close()


def test_disabled_keeps_existing_behavior(tmp_path):
    server = FakeResponses([[say("normal reply")]])
    try:
        a, _ = agent(tmp_path, server.url, compaction={"enabled": False})
        before = copy.deepcopy(a.items)
        expected = a.provider.body(a, False)["input"]
        assert a.run_turn(interactive=True) == ("replied", "normal reply")
        assert len(server.requests) == 1
        assert server.requests[0]["input"] == expected
        assert a.items[:len(before)] == before
        assert not list(a.out_dir.glob("compaction-*.json"))
        assert "compaction_usage" not in a.meta
    finally:
        server.close()


def test_defaults_and_thresholds():
    assert c.settings({})["enabled"] is False
    assert c.settings({})["model_triggered"] is True
    assert c.settings({"compaction": {"model_triggered": False}})["model_triggered"] is False
    assert c.settings({})["summary_tokens"] == 2000
    cfg = {"context_window": 200000, "compaction": {"enabled": True}}
    assert c.threshold(cfg, c.settings(cfg)) == 183616
    cfg["compaction"].update(threshold_tokens=100000, model_overrides={
        "anthropic/my-model": {"threshold_tokens": 80000, "keep_recent_tokens": 12000}})
    assert c.threshold(cfg, c.settings(cfg)) == 100000
    cfg.update(provider="anthropic", model="my-model")
    assert c.threshold(cfg, c.settings(cfg)) == 80000
    assert c.settings(cfg)["keep_recent_tokens"] == 12000
    assert c.threshold({}, c.settings({})) is None
    assert c.threshold({}, c.settings({"compaction": {"threshold_tokens": 1000}})) == 1000


@pytest.mark.parametrize("value", [True, [], {"enabled": "true"}, {"threshold_tokens": 0},
                                  {"keep_recent_tokens": -1}, {"reserve_tokens": True},
                                  {"threshold_tokens": 1.5}, {"threshold_tokens": 2**53},
                                  {"model_overrides": []}, {"model_overrides": {"bad": {}}},
                                  {"model_overrides": {"p/m": {"enabled": False}}}, {"typo": 1},
                                  {"model_triggered": "yes"}, {"model_triggered": 1},
                                  {"summary_tokens": 0}, {"summary_tokens": -1}, {"summary_tokens": 1.5}])
def test_invalid_settings(value):
    with pytest.raises(ValueError):
        c.validate(value)


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT, providers.ANTHROPIC])
def test_split_keeps_tool_pairs_and_native_reasoning(provider):
    items = [user("earlier task"), say("earlier answer"), user("current task"),
             {"type": "reasoning", "summary": [{"type": "summary_text", "text": "private thought"}],
              "encrypted_content": "do not summarize"}, call("bash", 1, command="cat file"),
             {"type": "function_call_output", "call_id": "call_bash_1", "output": "a" * 12000},
             {"type": "reasoning", "summary": [], "encrypted_content": "recent thought"},
             call("bash", 2, command="echo next"),
             {"type": "function_call_output", "call_id": "call_bash_2", "output": "b" * 1200}]
    native = providers.convert(items, providers.RESPONSES, provider)
    result = c.prepare(native, 200)
    assert result and result["prefix"]
    assert "current task" in c.serialize(result["prefix"], providers.get(provider))
    assert "earlier task" in c.serialize(result["history"], providers.get(provider))
    kept = c.serialize(result["kept"], providers.get(provider))
    assert "echo next" in kept and "b" * 1200 in kept
    assert not providers.get(provider).open_calls(result["kept"])
    assert result["kept"] == native[result["cut"]:]
    summary_input = c.serialize(native, providers.get(provider))
    assert "do not summarize" not in summary_input and "private thought" not in summary_input
    assert "a" * 2000 in summary_input and "a" * 2001 not in summary_input
    assert "truncated" in summary_input


def test_split_and_rolling_summary(tmp_path):
    srv = FakeResponses([[say("updated history")], [say("task checkpoint")]])
    try:
        a, _ = agent(tmp_path, srv.url)
        a.items = [user(c.PREFIX + "previous checkpoint" + c.SUFFIX), user("old request"),
                   say("old answer"), user("current request"), call("bash", 1, command="cat log"),
                   {"type": "function_call_output", "call_id": "call_bash_1", "output": "a" * 14000},
                   call("bash", 2, command="tail log"),
                   {"type": "function_call_output", "call_id": "call_bash_2", "output": "b" * 1200}]
        a.save_transcript()
        assert a.compact_context()
        assert len(srv.requests) == 2
        assert "previous checkpoint" in str(srv.requests[0]["input"])
        assert "current request" in str(srv.requests[1]["input"])
        assert "updated history" in c.text(a.items[0]["content"])
        assert "task checkpoint" in c.text(a.items[0]["content"])
    finally:
        srv.close()


@pytest.mark.parametrize("bad", ["empty", "incomplete", "refusal", "tool", "large", "error", "cancel"])
def test_failed_summary_keeps_original_context_and_settings(tmp_path, bad):
    a, mod = agent(tmp_path)
    original = copy.deepcopy(a.items)
    original_cfg, original_prompt = a.cfg, a.prompt
    a.meta["last_context_tokens"] = 5000
    a.request_ends = [1, 2]
    def respond():
        if bad == "cancel":
            raise mod.Cancelled()
        if bad == "error":
            raise mod.ModelError(400, "summary request failed")
        output = [call("bash", 9, command="false")] if bad == "tool" else [say(
            "" if bad == "empty" else "z" * 30000 if bad == "large" else "checkpoint")]
        return {"status": "incomplete" if bad == "incomplete" else "completed", "output": output,
                "refusal": {"type": "refusal"} if bad == "refusal" else None,
                "usage": {"input_tokens": 100, "output_tokens": 20}}
    a.call_model = respond
    if bad == "cancel":
        with pytest.raises(mod.Cancelled):
            a.compact_context()
    else:
        assert not a.compact_context()
    assert a.items == original and transcript(a.h) == original
    assert a.cfg is original_cfg and a.prompt == original_prompt
    assert a.meta["last_context_tokens"] == 5000
    assert a.request_ends == [1, 2]
    assert not a._compacting
    assert not list(a.out_dir.glob("compaction-*.json"))


def test_usage_checkpoint_rejects_edits_and_model_switches(tmp_path):
    a, _ = agent(tmp_path)
    checkpoint = {**c.usage_checkpoint(a), "tokens": 12345}
    a.meta["compaction_usage"] = checkpoint
    a.items.append(user("new request"))
    assert c.context_tokens(a) == 12345 + c.estimate(a.items[-1])
    a.items[0]["content"][0]["text"] = "edited"
    assert c.context_tokens(a) < 12345
    a.items = history()
    assert c.context_tokens(a) == 12345
    a.cfg["model"] = "other"
    assert c.context_tokens(a) < 12345


def test_concurrent_transcript_edit_wins(tmp_path):
    a, _ = agent(tmp_path)
    changed = [user("edit while the summary request runs")]
    def respond():
        (a.h / "transcript.json").write_text(json.dumps({"items": changed}))
        return {"status": "completed", "output": [say("checkpoint")]}
    a.call_model = respond
    assert not a.compact_context()
    assert a.items == changed and transcript(a.h) == changed
    assert not list(a.out_dir.glob("compaction-*.json"))


def test_runtime_stays_python39_compatible():
    for name in ("agent.py", "compaction.py"):
        path = Path(__file__).parents[1] / "src" / "freehand" / "runtime" / name
        ast.parse(path.read_text(), feature_version=(3, 9))


@pytest.mark.parametrize("error", ["maximum context length exceeded", "prompt is too long",
                                  "input token count exceeds the maximum", "exceeds the available context size"])
def test_overflow_summarizes_once_then_retries(tmp_path, error):
    a, mod = agent(tmp_path, compaction={"threshold_tokens": 500000})
    seen = []
    def respond():
        seen.append(a._compacting)
        if len(seen) == 1:
            raise mod.ModelError(400, error)
        return {"status": "completed", "output": [say("checkpoint" if a._compacting else "finished")],
                "usage": {"input_tokens": 100, "output_tokens": 20}}
    a.call_model = respond
    assert a.run_turn(interactive=True) == ("replied", "finished")
    assert seen == [False, True, False]


def test_overflow_recovery_is_bounded_even_when_new_context_is_still_too_large(tmp_path):
    a, mod = agent(tmp_path, compaction={"threshold_tokens": 500000})
    seen = []
    def respond():
        seen.append(a._compacting)
        if not a._compacting:
            raise mod.ModelError(400, "prompt is too long")
        return {"status": "completed", "output": [say("checkpoint")]}
    a.call_model = respond
    assert a.run_turn(interactive=True)[0] == "context_full"
    assert seen == [False, True, False]
    assert c.text(a.items[0]["content"]).startswith(c.PREFIX)


def test_no_summary_for_rate_limit_or_unsplittable_history(tmp_path):
    a, mod = agent(tmp_path, compaction={"threshold_tokens": 500000})
    assert not c.overflow(mod.ModelError(429, "rate limit: input token count exceeds the maximum"))
    assert c.prepare([user("x" * 10000)], 200) is None
    unfinished = [user("old"), call("bash", 1, command="long task")]
    assert c.prepare(unfinished, 0) is None
    a.cfg["compaction"]["enabled"] = False
    a.items = [user("x" * 10000)]
    def respond():
        assert not a._compacting
        raise mod.ModelError(400, "prompt is too long")
    a.call_model = respond
    assert a.run_turn(interactive=True)[0] == "context_full"
    assert not list(a.out_dir.glob("compaction-*.json"))


def test_exact_threshold_does_not_trigger_and_config_survives_restart(tmp_path):
    a, mod = agent(tmp_path)
    a.cfg["compaction"]["threshold_tokens"] = c.context_tokens(a)
    assert not a.compact_context()
    a.meta["compaction_usage"] = {**c.usage_checkpoint(a), "tokens": 7777}
    a.save_meta()
    resumed = mod.Agent(a.h)
    assert resumed.start()
    assert c.context_tokens(resumed) == 7777


def test_queued_user_text_is_not_consumed_by_summary(tmp_path):
    a, _ = agent(tmp_path)
    def respond():
        assert a._summary_request.cfg["mid_turn_steering"] == "off"
        assert not a._summary_request.tools
        a.queue_message("a follow-up while summarizing")
        return {"status": "completed", "output": [say("checkpoint")]}
    a.call_model = respond
    assert a.compact_context()
    assert a.take_inbox() == ["a follow-up while summarizing"]


def test_summary_cost_can_stop_the_main_request(tmp_path):
    server = FakeResponses([[say("checkpoint")]])
    try:
        a, _ = agent(tmp_path, server.url, max_cost_usd=0.00001)
        assert a.run_turn(interactive=True)[0] == "stopped_max_cost"
        assert len(server.requests) == 1 and a.meta["model_calls"] == 1
    finally:
        server.close()


def test_summary_request_isolated_from_live_context_but_cancel_reaches_transport(tmp_path):
    a, _ = agent(tmp_path)
    original, original_cfg, original_prompt = a.items, a.cfg, a.prompt
    def respond():
        req = a._summary_request
        assert a.items is original and a.cfg is original_cfg and a.prompt == original_prompt
        assert req.items != original and req.prompt == c.SYSTEM and req.tools == []
        sentinel = object()
        req._resp = sentinel
        assert a._resp is sentinel
        req._resp = None
        req.request_ends.append(1)
        assert a.request_ends == []
        return {"status": "completed", "output": [say("checkpoint")]}
    a.call_model = respond
    assert a.compact_context()
    assert a._summary_request is None


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT, providers.ANTHROPIC])
def test_parallel_tool_calls_cannot_be_cut_between_results(provider):
    native = providers.convert([user("old user " + "x" * 12000), say("old answer"), user("new task"),
                                call("bash", 1, command="first"), call("bash", 2, command="second"),
                                {"type": "function_call_output", "call_id": "call_bash_1", "output": "a" * 4000},
                                {"type": "function_call_output", "call_id": "call_bash_2", "output": "b" * 1200}],
                               providers.RESPONSES, provider)
    result = c.prepare(native, 200)
    assert result is not None
    retained = c.serialize(result["kept"], providers.get(provider))
    assert "first" in retained and "second" in retained
    assert "a" * 2000 in retained and "b" * 1200 in retained
    assert not providers.get(provider).open_calls(result["kept"])


def test_compaction_notifications_survive_history_and_html_export(tmp_path):
    from freehand import control, export, ui
    server = FakeResponses([[say("checkpoint")], [say("finished")]])
    try:
        a, _ = agent(tmp_path, server.url)
        assert a.run_turn(interactive=True)[0] == "replied"
        messages = control.history(a.h)
        event = next(e for e in messages if e.get("type") == "compaction")
        assert "Context compacted:" in event["note"] and "archived" in event["note"]
        assert "Context compacted:" in export.export_html(a.h)
        assert ui.compaction_note({"error": "summary failed"}) == "Context compaction skipped: summary failed"
    finally:
        server.close()


def test_headless_events_and_main_request_baseline_follow_compaction(tmp_path):
    import io
    from freehand.ui import JsonEvents
    server = FakeResponses([[say("checkpoint")], [say("finished")]])
    try:
        a, _ = agent(tmp_path, server.url)
        output = io.StringIO()
        observer = JsonEvents(output)
        starts = []
        def observe(kind, data):
            observer(kind, data)
            if kind == "model_call":
                starts.append(copy.deepcopy(a.items))
        a.observer = observe
        assert a.run_turn(interactive=True)[0] == "replied"
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        kinds = [e["type"] for e in events]
        assert kinds.index("compaction_start") < kinds.index("compaction") < kinds.index("model_call")
        assert len(starts) == 1 and c.text(starts[0][0]["content"]).startswith(c.PREFIX)
        assert "checkpoint" not in str([e for e in events if e["type"] in ("text", "reasoning")])
    finally:
        server.close()


def test_model_triggered_compacts_after_the_tool_batch(tmp_path):
    """The model may call compact itself even when automatic threshold compaction is off."""
    srv = FakeResponses([[call("compact", 1, reason="the task history is large", summary_tokens=512)],
                         [say("checkpoint")], [say("finished")]])
    try:
        a, _ = agent(tmp_path, srv.url, compaction={"enabled": False, "model_triggered": True,
                                                     "keep_recent_tokens": 200})
        events = []
        a.observer = lambda kind, data: events.append((kind, data))
        assert [t["name"] for t in a.tools] == ["bash", "compact"]
        assert a.run_turn(interactive=True) == ("replied", "finished")
        assert len(srv.requests) == 3
        assert [t.get("name") for t in srv.requests[0]["tools"]] == ["bash", "compact"]
        assert not srv.requests[1].get("tools")          # the summarizer has no tools
        assert "old user request" in str(srv.requests[1]["input"])
        assert "Aim for roughly 512 tokens" in str(srv.requests[1]["input"])
        assert any(i.get("type") == "function_call" and "the task history is large" in i.get("arguments", "")
                   for i in a.items)                     # the compact call stays in the retained suffix
        assert c.text(a.items[0]["content"]).startswith(c.PREFIX)
        assert "checkpoint" in c.text(a.items[0]["content"])
        assert any(k == "compaction" for k, _ in events)
        assert next(d for k, d in events if k == "compaction")["reason"] == "model"
        # The call and its result remain a valid pair after the rewrite.
        calls = [i["call_id"] for i in a.items if i.get("type") == "function_call"]
        outs = [i["call_id"] for i in a.items if i.get("type") == "function_call_output"]
        assert set(calls) == set(outs)
    finally:
        srv.close()


def test_model_triggered_tool_is_opt_in(tmp_path):
    a, _ = agent(tmp_path, compaction={"enabled": False})
    assert [t["name"] for t in a.tools] == ["bash"]
    a.cfg["compaction"] = {**a.cfg["compaction"], "model_triggered": True}
    assert [t["name"] for t in a.tools] == ["bash", "compact"]


def test_model_triggered_failure_keeps_history_and_tells_the_model(tmp_path):
    srv = FakeResponses([[call("compact", 1, reason="history is long")],
                         [call("bash", 9, command="false")], [say("finished")]])
    try:
        a, _ = agent(tmp_path, srv.url, compaction={"enabled": False, "model_triggered": True,
                                                     "keep_recent_tokens": 200})
        original = copy.deepcopy(a.items)
        assert a.run_turn(interactive=True) == ("replied", "finished")
        assert len(srv.requests) == 3
        assert a.items[:len(original)] == original
        failure = next(i["output"] for i in a.items if i.get("type") == "function_call_output")
        assert "compaction did not run" in failure
        assert "compaction did not run" in str(srv.requests[2]["input"])
        assert not list(a.out_dir.glob("compaction-*.json"))
    finally:
        srv.close()


def test_compact_arguments_are_validated(tmp_path):
    a, mod = agent(tmp_path)
    assert mod.invalid_arguments("compact", {})                       # reason is required
    assert mod.invalid_arguments("compact", {"reason": "  "})
    assert mod.invalid_arguments("compact", {"reason": "x", "keep_recent_tokens": 0})
    assert mod.invalid_arguments("compact", {"reason": "x", "keep_recent_tokens": "0"})
    assert mod.invalid_arguments("compact", {"reason": "x", "keep_recent_tokens": -5})
    assert mod.invalid_arguments("compact", {"reason": "x", "keep_recent_tokens": 1.5})
    assert mod.invalid_arguments("compact", {"reason": "x", "keep_recent_tokens": 1000}) is None
    assert mod.invalid_arguments("compact", {"reason": "x", "keep_recent_tokens": "1000"}) is None
    assert mod.invalid_arguments("compact", {"reason": "x", "summary_tokens": 0})
    assert mod.invalid_arguments("compact", {"reason": "x", "summary_tokens": "0"})
    assert mod.invalid_arguments("compact", {"reason": "x", "summary_tokens": -5})
    assert mod.invalid_arguments("compact", {"reason": "x", "summary_tokens": 1.5})
    assert mod.invalid_arguments("compact", {"reason": "x", "summary_tokens": 1000}) is None
    assert mod.invalid_arguments("compact", {"reason": "x", "summary_tokens": "1000"}) is None


def test_replace_tool_result_handles_each_provider_shape(tmp_path):
    a, _ = agent(tmp_path)
    shapes = [
        ({"type": "function_call_output", "call_id": "c", "output": "old"}, None),
        ({"role": "tool", "tool_call_id": "c", "content": "old"}, None),
        ({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c", "content": "old"}]}, 0),
    ]
    for item, block in shapes:
        a.items = [item]
        assert a.replace_tool_result("c", "new")
        got = item["content"][block]["content"] if block is not None else (
            item["output"] if "output" in item else item["content"])
        assert got == "new"


def test_model_triggered_prompt_names_the_tool(tmp_path):
    a, _ = agent(tmp_path, compaction={"enabled": False, "model_triggered": True})
    a.load_prompt()
    assert "Tools: bash; compact (" in a.prompt
    assert "do not wait for the user to ask" in a.prompt
    assert "You may also compress the context proactively." in a.prompt
    start = a.prompt.index("Your editable context is stored in")
    note = a.prompt.index("You may also compress the context proactively.")
    after = a.prompt.index("After each turn ")
    assert start < note < after
    a.cfg["compaction"] = {**a.cfg["compaction"], "model_triggered": False}
    a.load_prompt()
    assert "compact" not in a.prompt and "Tool: bash." in a.prompt
    assert "You may also compress the context proactively." not in a.prompt


@pytest.mark.parametrize("provider", [providers.CHAT, providers.ANTHROPIC])
def test_model_triggered_compacts_with_each_provider(tmp_path, provider):
    if provider == providers.CHAT:
        srv = FakeChat([{"content": "", "tool_calls": [("compact", {"reason": "history is long"})]},
                        {"content": "checkpoint"}, {"content": "finished"}])
    else:
        srv = FakeAnthropic([[{"type": "tool_use", "id": "toolu_compact_1", "name": "compact",
                               "input": {"reason": "history is long"}}],
                             [anthropic_text("checkpoint")], [anthropic_text("finished")]])
    try:
        a, _ = agent(tmp_path, srv.url, provider, compaction={"enabled": False, "model_triggered": True,
                                                             "keep_recent_tokens": 200})
        assert a.run_turn(interactive=True) == ("replied", "finished")
        assert len(srv.requests) == 3
        assert "compact" in json.dumps(srv.requests[0].get("tools"))
        assert not srv.requests[1].get("tools")
        assert "checkpoint" in c.text(a.items[0]["content"])
        assert a.provider.open_calls(a.items) == []
    finally:
        srv.close()


def test_compact_is_unknown_when_model_triggered_is_off(tmp_path):
    srv = FakeResponses([[call("compact", 1, reason="not offered")], [say("finished")]])
    try:
        a, _ = agent(tmp_path, srv.url, compaction={"enabled": False})
        assert a.run_turn(interactive=True) == ("replied", "finished")
        assert len(srv.requests) == 2                       # a normal retry, not a summary request
        output = next(i["output"] for i in a.items if i.get("type") == "function_call_output")
        assert output == "unknown tool compact"
        assert not list(a.out_dir.glob("compaction-*.json"))
    finally:
        srv.close()


def test_model_triggered_upgrades_an_old_prompt(tmp_path):
    """Sessions created before the {tools} placeholder still get the compact tool named."""
    a, _ = agent(tmp_path, compaction={"enabled": False, "model_triggered": True})
    (a.h / "prompt.md").write_text(
        "You are a test agent.\nTool: bash.\n\nYour editable context is stored in {transcript_path}. You can edit "
        "it; you will see it on the next turn.\n\nAfter each turn, the framework appends a status line.\n")
    a.load_prompt()
    assert "Tools: bash; compact (" in a.prompt
    assert "You may also compress the context proactively." in a.prompt
    (a.h / "prompt.md").write_text("You are a test agent.\nTool: bash.\n")
    a.cfg["compaction"] = {**a.cfg["compaction"], "model_triggered": False}
    a.load_prompt()
    assert a.prompt.count("Tool: bash.") == 1 and "compact" not in a.prompt


def test_summary_tokens_is_a_soft_target():
    items = [user("hello")]
    with_target = c.prompt(items, providers.get("openai-responses"), target_tokens=512)
    without = c.prompt(items, providers.get("openai-responses"))
    assert "Aim for roughly 512 tokens" in with_target
    assert "Aim for roughly" not in without


def summarizing(a):
    seen = []
    def respond():
        seen.append(a._compacting)
        return {"status": "completed", "output": [say("checkpoint" if a._compacting else "finished")],
                "usage": {"input_tokens": 100, "output_tokens": 20}}
    a.call_model = respond
    return seen


def test_with_summaries_off_a_fallback_waits_for_the_window_edge(tmp_path):
    # A start point chosen for opted-in compaction does not apply to the fallback.
    a, _ = agent(tmp_path, compaction={"enabled": False, "threshold_tokens": 1000, "reserve_tokens": 1000})
    seen = summarizing(a)
    before = c.context_tokens(a)
    a.cfg["context_window"] = before + 1000
    assert not a.compact_context() and seen == []
    a.cfg["context_window"] = before + 999
    assert a.compact_context() and seen == [True]
    assert c.text(a.items[0]["content"]).startswith(c.PREFIX)
    event = [e for e in map(json.loads, (a.log_dir / "journal.jsonl").read_text().splitlines())
             if e["kind"] == "compaction"][-1]
    assert event["reason"] == "fallback" and event["fallback"] is True
    from freehand import ui
    assert ui.compaction_note(event).startswith("Context nearly full, compacted as a fallback: ")


def test_fallback_needs_a_known_window_before_the_overflow(tmp_path):
    a, _ = agent(tmp_path, compaction={"enabled": False, "threshold_tokens": 1000})
    seen = summarizing(a)
    a.cfg.pop("context_window", None)
    assert not a.compact_context() and seen == []


def test_fallback_summarizes_once_on_overflow_then_retries(tmp_path):
    a, mod = agent(tmp_path, compaction={"enabled": False})
    seen = []
    def respond():
        seen.append(a._compacting)
        if len(seen) == 1:
            raise mod.ModelError(400, "prompt is too long")
        return {"status": "completed", "output": [say("checkpoint" if a._compacting else "finished")],
                "usage": {"input_tokens": 100, "output_tokens": 20}}
    a.call_model = respond
    assert a.run_turn(interactive=True) == ("replied", "finished")
    assert seen == [False, True, False]
def test_zero_percent_cuts_at_the_newest_user_turn():
    items = history()
    diag = {}
    prepared = c.prepare(items, 0, prefer_user_cut=True, diagnostics=diag)
    assert prepared is not None and diag == {}
    assert prepared["cut"] == 2
    assert prepared["prefix"] == []
    assert prepared["kept"][0]["role"] == "user"
    assert len(prepared["history"]) == 2


def test_zero_percent_falls_back_to_a_safe_boundary_for_one_turn():
    items = [user("inspect the build"),
             {"type": "function_call", "call_id": "c1", "name": "bash", "arguments": "{}"},
             {"type": "function_call_output", "call_id": "c1", "output": "log\n" * 500},
             say("found it")]
    diag = {}
    prepared = c.prepare(items, 0, prefer_user_cut=True, diagnostics=diag)
    assert prepared is not None
    assert prepared["prefix"], "a single-turn task must still fold its tool history"
    assert prepared["kept"][0].get("role") == "assistant"


def test_zero_percent_with_one_request_reports_too_short():
    diag = {}
    assert c.prepare([user("only this")], 0, prefer_user_cut=True, diagnostics=diag) is None
    assert diag["reason"] == "too_short"


def test_keep_tokens_defaults_are_mode_specific():
    assert c.keep_tokens_for(100_000, 10, None, True) == (10_000, False)
    assert c.keep_tokens_for(8_000, 10, None, True) == (2_000, False)
    assert c.keep_tokens_for(100_000, 0, None, True) == (0, True)
    assert c.keep_tokens_for(100_000, None, None, True) == (
        max(c.MODEL_MIN_KEEP_TOKENS, 10_000), False)
    assert c.keep_tokens_for(100_000, None, 20_000, False) == (20_000, False)


def test_compact_prompt_no_longer_discourages_early_boundaries(tmp_path):
    a, _ = agent(tmp_path, compaction={"enabled": False, "model_triggered": True})
    a.load_prompt()
    assert "half the window" not in a.prompt
    assert "You may also compress the context proactively." in a.prompt
    assert "keep the most recent %d%%" % c.MODEL_KEEP_PERCENT_DEFAULT in a.prompt


def test_compact_schema_exposes_percent_not_tokens(tmp_path):
    a, mod = agent(tmp_path, compaction={"enabled": False, "model_triggered": True})
    props = mod._compact_spec()["parameters"]["properties"]
    assert "keep_recent_percent" in props
    assert "keep_recent_tokens" not in props
    assert props["keep_recent_percent"]["minimum"] == 0
    assert props["keep_recent_percent"]["maximum"] == 90
    assert mod.invalid_arguments("compact", {"reason": "x", "keep_recent_percent": -1})
    assert mod.invalid_arguments("compact", {"reason": "x", "keep_recent_percent": 91})
    assert mod.invalid_arguments("compact", {"reason": "x", "keep_recent_percent": 1.5})
    assert mod.invalid_arguments("compact", {"reason": "x", "keep_recent_percent": 0}) is None
    assert mod.invalid_arguments("compact", {"reason": "x", "keep_recent_percent": 90}) is None


def test_load_prompt_heals_a_crlf_prompt(tmp_path):
    a, _ = agent(tmp_path, compaction={"enabled": False, "model_triggered": True})
    (a.h / "prompt.md").write_bytes(
        b"You are a test agent.\r\n\r\nYour editable context is stored in {transcript_path}. "
        b"You can edit it; you will see it on the next turn.\r\n\r\nAfter each turn, a status line is appended.\r\n")
    a.load_prompt()
    assert "\r" not in a.prompt
    assert "You may also compress the context proactively." in a.prompt


def test_model_triggered_zero_percent_keeps_the_newest_turn_and_reports_it(tmp_path):
    srv = FakeResponses([[call("compact", 1, reason="stage finished", keep_recent_percent=0)],
                         [say("checkpoint")], [say("finished")]])
    try:
        a, _ = agent(tmp_path, srv.url, compaction={"enabled": False, "model_triggered": True})
        assert a.run_turn(interactive=True) == ("replied", "finished")
        assert len(srv.requests) == 3
        summary_input = str(srv.requests[1]["input"])
        assert "old user request" in summary_input
        assert "recent request" not in summary_input       # the newest turn stayed out of the summary
        outcome = next(i["output"] for i in a.items
                       if i.get("type") == "function_call_output" and "context compacted" in i.get("output", ""))
        assert "context compacted" in outcome and "Kept" in outcome and "% of the conversation" in outcome
    finally:
        srv.close()


def test_old_reads_age_out_of_the_observation_window(tmp_path):
    from freehand.runtime.observation import ContextWatch
    watch = ContextWatch(tmp_path)
    for _ in range(3):
        watch.observe_tool("bash", {"command": "cat src/x.py"}, "x\n[exit 0, 0.1s]")
    first = watch.note(1)
    assert first is not None and "src/x.py" in first
    for i in range(20):
        watch.observe_tool("bash", {"command": "true %d" % i}, "ok\n[exit 0, 0.1s]")
    for turn in range(6, 12):
        note = watch.note(turn)
        assert note is None or "src/x.py" not in note


def test_failure_observation_rides_the_next_request(tmp_path):
    calls = [[call("bash", i, command="false")] for i in range(1, 5)]
    srv = FakeResponses([*calls, [say("done")]])
    try:
        a, _ = agent(tmp_path, srv.url, compaction={"enabled": False, "model_triggered": True})
        assert a.run_turn(interactive=True) == ("replied", "done")
        joined = "\n".join(str(r.get("input")) for r in srv.requests)
        assert "Observation: the last 4 bash calls failed" in joined
    finally:
        srv.close()


def test_null_summary_target_does_not_break_compaction(tmp_path):
    srv = FakeResponses([[call("compact", 1, reason="stage finished")], [say("checkpoint")], [say("finished")]])
    try:
        a, _ = agent(tmp_path, srv.url, compaction={"enabled": False, "model_triggered": True})
        a.cfg["compaction"]["summary_tokens"] = None
        assert a.run_turn(interactive=True) == ("replied", "finished")
        assert c.text(a.items[0]["content"]).startswith(c.PREFIX)
    finally:
        srv.close()


def test_model_triggered_is_on_without_an_explicit_setting(tmp_path):
    h = make_session(tmp_path, "http://127.0.0.1:1", model="fake")
    cfg = json.loads((h / "config.json").read_text())
    cfg.pop("compaction", None)
    (h / "config.json").write_text(json.dumps(cfg))
    a = load_runtime(h).Agent(h)
    a.start()
    assert [t["name"] for t in a.tools] == ["bash", "compact"]
    assert "You may also compress the context proactively." in a.prompt
