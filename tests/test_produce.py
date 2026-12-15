import json
from types import SimpleNamespace

import pytest
from anthropic.types.beta import BetaMessage
from test_validate import session

from mixhand.executor import ActionResult, ExecutorError
from mixhand.executor.actionlog import LOG_PATH
from mixhand.executor.group import GROUP_PATH
from mixhand.planner import loop
from mixhand.planner.loop import PlannerError, produce


FINISHED = object()


def reply(*output, stop_reason=FINISHED):
    content = [{"type": "text", "text": o} if isinstance(o, str) else o for o in output]
    if stop_reason is FINISHED:
        stop_reason = "tool_use" if any(block["type"] == "tool_use" for block in content) else "end_turn"
    return BetaMessage.model_validate(
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
    )


def call(name, n=1, **args):
    return {"type": "tool_use", "id": f"toolu_{n}", "name": name, "input": {**args, "reason": f"reason {n}"}}


class Stream:
    def __init__(self, response):
        self.response = response
        self.events = [
            SimpleNamespace(type="text", text=block.text) if block.type == "text" else SimpleNamespace(type="thinking", thinking=block.thinking)
            for block in response.content
            if block.type in ("text", "thinking")
        ]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        return iter(self.events)

    def get_final_message(self):
        return self.response


class Client:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []
        self.beta = SimpleNamespace(messages=self)
        self.api_key = "sk-ant-test"

    def stream(self, **request):
        self.requests.append(json.loads(json.dumps(request, default=lambda item: item.model_dump(exclude_none=True))))
        reply = self.replies.pop(0)
        return reply if isinstance(reply, Stream) else Stream(reply)


@pytest.fixture
def logic(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    titles = iter(["Undo Rename Track", "Undo Create Tracks"])
    monkeypatch.setattr("mixhand.executor.group.undo_title", lambda: next(titles))
    monkeypatch.setattr("mixhand.executor.group.read_routes", lambda: "Lead Vocal\tInput 1\tStereo Out\t\t8")
    ran = []

    def primitive(name, steps=0, fails=False):
        def run(logic, **args):
            ran.append((name, args))
            if fails:
                raise ExecutorError(f"{name} landed somewhere unexpected; check Logic before undoing")
            return ActionResult(ok=True, detail=f"{name} done", verified=True, undo_steps=steps, was=-3.0)

        monkeypatch.setitem(loop.EXECUTE, name, run)

    primitive("set_pan")
    primitive("duplicate_track", steps=2)
    return {"ran": ran, "primitive": primitive}


def run(client, lines=None, typed=(), tracks=("Lead Vocal", "Double"), front=lambda: "/tmp/x.logicx"):
    shown, lines, typed = [], [] if lines is None else lines, iter(typed)
    logic = SimpleNamespace(track_names=lambda: list(tracks), require_project=front)
    follow_up = lambda: next(typed, None)
    produce(logic, client, "make it bigger", session(), text=shown.append, line=lambda *shown_line: lines.append(shown_line), follow_up=follow_up)
    return "".join(shown)



def test_the_plan_streams_then_each_valid_action_runs_and_its_result_goes_back_to_the_model(logic):
    client = Client(
        reply("I'll double the lead.", call("duplicate_track", 1, source="Lead Vocal", new_name="Double")),
        reply(call("set_pan", 2, track="Double", value=-40)),
        reply("Doubled and panned."),
    )
    lines = []
    shown = run(client, lines)

    assert shown == "I'll double the lead.Doubled and panned."
    assert logic["ran"] == [
        ("duplicate_track", {"source": "Lead Vocal", "new_name": "Double"}),
        ("set_pan", {"track": "Double", "value": -40}),
    ]
    assert lines == [("pass", "duplicate_track done", "reason 1"), ("pass", "set_pan done", "reason 2")]
    sent = client.requests[1]["messages"]
    assert [m["role"] for m in sent] == ["user", "assistant", "user"]
    assert sent[1]["content"][1]["input"] == {"source": "Lead Vocal", "new_name": "Double", "reason": "reason 1"}
    assert sent[-1]["content"] == [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "duplicate_track done"}]
    assert client.requests[0]["model"] == loop.DEFAULT_MODEL
    assert client.requests[0]["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
    group = json.loads(GROUP_PATH.read_text())
    assert [(a["tool"], a["undo_steps"]) for a in group["actions"]] == [("duplicate_track", 2), ("set_pan", 0)]
    assert (group["undo_title_before"], group["undo_title_after"], group["failed"]) == ("Undo Rename Track", "Undo Create Tracks", None)
    assert (group["project"], group["tracks_after"]) == ("/tmp/x.logicx", ["Lead Vocal", "Double"])


def test_a_plan_sent_as_a_progress_update_is_shown_logged_and_sent_back_whole(logic):
    update = {"type": "thinking", "thinking": "I'll double the lead.", "signature": "sig_1"}
    client = Client(reply(update, call("duplicate_track", 1, source="Lead Vocal", new_name="Double")), reply("Doubled."))
    shown = run(client)

    assert shown == "I'll double the lead.Doubled."
    assert client.requests[1]["messages"][1]["content"][0] == update
    assert client.requests[0]["thinking"] == {"type": "adaptive", "display": "updates"}
    events = [json.loads(line) for line in LOG_PATH.read_text().splitlines()]
    assert "I'll double the lead." in [e.get("text") for e in events if e["event"] == "planner.text"]


def test_an_invalid_action_is_not_run_and_the_model_is_told_why(logic):
    client = Client(
        reply(call("set_pan", 1, track="Lead Vox", value=-40)),
        reply(call("set_pan", 2, track="Adlib", value=-40)),
        reply("Done."),
    )
    lines = []
    run(client, lines)

    assert logic["ran"] == [("set_pan", {"track": "Adlib", "value": -40})]
    refusal = client.requests[1]["messages"][-1]["content"][0]
    assert refusal["tool_use_id"] == "toolu_1" and "no track named 'Lead Vox'" in refusal["content"]
    assert refusal["is_error"] is True
    assert lines[0][0] == "fail"


def test_three_invalid_actions_in_a_row_stop_the_run_with_nothing_run(logic):
    bad = [reply(call("set_pan", n, track="Adlib", value=99)) for n in range(3)]
    with pytest.raises(PlannerError, match="3 invalid actions in a row"):
        run(Client(*bad))
    assert logic["ran"] == []
    assert not GROUP_PATH.exists()


def test_a_failed_action_stops_the_run_and_marks_the_group_so_undo_will_not_guess(logic):
    logic["primitive"]("set_pan", fails=True)
    client = Client(
        reply(call("duplicate_track", 1, source="Lead Vocal", new_name="Double")),
        reply(call("set_pan", 2, track="Double", value=-40)),
    )
    with pytest.raises(ExecutorError, match="landed somewhere unexpected"):
        run(client)
    group = json.loads(GROUP_PATH.read_text())
    assert [a["tool"] for a in group["actions"]] == ["duplicate_track"]
    assert "landed somewhere unexpected" in group["failed"]
    assert group["undo_title_after"] is None


@pytest.mark.parametrize(
    ("response", "refusal"),
    [
        (reply(call("set_pan", 1, track="Adlib", value=-40), stop_reason="max_tokens"), r"stopped short \(max_tokens\)"),
        (reply(call("set_pan", 1, track="Adlib", value=-40), stop_reason="model_context_window_exceeded"), r"stopped short \(model_context_window_exceeded\)"),
        (reply(call("set_pan", 1, track="Adlib", value=-40), stop_reason=None), r"stopped short \(None\)"),
        (reply(call("set_pan", 1, track="Adlib", value=-40), stop_reason="refusal"), "declined"),
    ],
    ids=["cut-off", "context-full", "stream-ended-early", "declined"],
)
def test_a_cut_off_or_declined_turn_runs_none_of_its_actions(logic, response, refusal):
    with pytest.raises(PlannerError, match=refusal):
        run(Client(response))
    assert logic["ran"] == []


def test_a_blank_model_setting_falls_back_to_the_default(logic, monkeypatch):
    monkeypatch.setenv("MIXHAND_MODEL", "  ")
    client = Client(reply("Nothing to do."))
    run(client)
    assert client.requests[0]["model"] == loop.DEFAULT_MODEL


def test_a_valid_action_between_refusals_starts_the_count_again(logic):
    bad = lambda n: reply(call("set_pan", n, track="Adlib", value=99))
    client = Client(bad(1), reply(call("set_pan", 2, track="Adlib", value=9)), bad(3), bad(4), reply("Done."))
    run(client)
    assert logic["ran"] == [("set_pan", {"track": "Adlib", "value": 9})]


def test_a_run_that_does_nothing_leaves_the_last_run_undoable(logic):
    GROUP_PATH.parent.mkdir()
    GROUP_PATH.write_text('{"label": "the run before"}')
    with pytest.raises(PlannerError):
        run(Client(reply(call("set_pan", 1, track="Adlib", value=-40), stop_reason="max_tokens")))
    assert GROUP_PATH.read_text() == '{"label": "the run before"}'


def test_a_run_of_only_no_op_actions_leaves_the_last_run_undoable(logic):
    GROUP_PATH.parent.mkdir()
    GROUP_PATH.write_text('{"label": "the run before"}')
    logic["primitive"]("insert_plugin")
    run(Client(reply(call("insert_plugin", 1, track="Adlib", plugin="Compressor")), reply("Already there.")))
    assert logic["ran"] == [("insert_plugin", {"track": "Adlib", "plugin": "Compressor"})]
    assert GROUP_PATH.read_text() == '{"label": "the run before"}'


def test_stopping_a_run_before_its_first_action_leaves_the_last_run_undoable(logic):
    GROUP_PATH.parent.mkdir()
    GROUP_PATH.write_text('{"label": "the run before"}')

    class Interrupted(Client):
        def stream(self, **request):
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run(Interrupted())
    assert GROUP_PATH.read_text() == '{"label": "the run before"}'


def undo_titles(monkeypatch, *read):
    titles = iter(read)
    monkeypatch.setattr("mixhand.executor.group.undo_title", lambda: next(titles))


def test_a_follow_up_continues_the_conversation_and_the_same_undo_group(logic, monkeypatch):
    undo_titles(monkeypatch, "Undo Rename Track", "Undo Create Tracks", "Undo Create Tracks", "Undo Create Tracks")
    client = Client(
        reply("I'll double the lead.", call("duplicate_track", 1, source="Lead Vocal", new_name="Double")),
        reply("Doubled."),
        reply(call("set_pan", 2, track="Double", value=-40)),
        reply("Panned."),
    )
    shown = run(client, typed=["pan the double left"])

    assert shown == "I'll double the lead.Doubled.Panned."
    assert logic["ran"][1] == ("set_pan", {"track": "Double", "value": -40})
    before, turn_two = client.requests[1]["messages"], client.requests[2]["messages"]
    assert turn_two[: len(before)] == before
    assert turn_two[len(before)]["role"] == "assistant"
    assert turn_two[len(before) + 1 :] == [{"role": "user", "content": "pan the double left"}]
    group = json.loads(GROUP_PATH.read_text())
    assert [a["tool"] for a in group["actions"]] == ["duplicate_track", "set_pan"]
    assert (group["label"], group["undo_title_before"], group["undo_title_after"]) == ("make it bigger", "Undo Rename Track", "Undo Create Tracks")
    events = [json.loads(line) for line in LOG_PATH.read_text().splitlines()]
    assert [e["event"] for e in events].count("group.begin") == 1
    assert {"event": "planner.follow_up", "text": "pan the double left"}.items() <= next(e for e in events if e["event"] == "planner.follow_up").items()


def test_each_request_gets_its_own_action_budget(logic, monkeypatch):
    undo_titles(monkeypatch, "Undo Rename Track", *["Undo Create Tracks"] * 3)
    monkeypatch.setattr("mixhand.planner.validate.MAX_ACTIONS", 1)
    client = Client(
        reply(call("set_pan", 1, track="Adlib", value=-40)),
        reply(call("set_pan", 2, track="Adlib", value=-50)),
        reply("Done."),
        reply(call("set_pan", 3, track="Adlib", value=40)),
        reply("Done."),
    )
    lines = []
    run(client, lines, typed=["the other way"])
    assert [status for status, *_ in lines] == ["pass", "fail", "pass"]
    assert "at most 1 actions" in lines[1][1]


def test_an_edit_in_logic_between_turns_stops_the_follow_up_and_keeps_the_last_turn_undoable(logic, monkeypatch):
    undo_titles(monkeypatch, "Undo Rename Track", "Undo Create Tracks", "Undo Volume")
    client = Client(reply(call("duplicate_track", 1, source="Lead Vocal", new_name="Double")), reply("Doubled."))
    before = None

    def typed():
        nonlocal before
        before = GROUP_PATH.read_text()
        yield "pan the double left"

    with pytest.raises(ExecutorError, match="Logic changed since Mixhand's last reply"):
        run(client, typed=typed())
    assert len(client.requests) == 2
    assert GROUP_PATH.read_text() == before
    events = [json.loads(line)["event"] for line in LOG_PATH.read_text().splitlines()]
    assert events[-2:] == ["planner.follow_up", "planner.stopped"]


def test_an_edit_in_logic_after_a_reply_that_changed_nothing_also_stops_the_follow_up(logic, monkeypatch):
    undo_titles(monkeypatch, "Undo Rename Track", "Undo Volume")
    client = Client(reply("Nothing to do yet."))
    with pytest.raises(ExecutorError, match="Logic changed since this run began"):
        run(client, typed=["pan Adlib left"], tracks=("Lead Vocal", "Adlib", "Verb"))
    assert len(client.requests) == 1


def test_a_follow_up_with_another_project_in_front_is_refused(logic, monkeypatch):
    undo_titles(monkeypatch, "Undo Rename Track", "Undo Create Tracks")
    client = Client(reply(call("duplicate_track", 1, source="Lead Vocal", new_name="Double")), reply("Doubled."))
    def front():
        raise ExecutorError("the front Logic project is /tmp/other.logicx, not /tmp/x.logicx")

    with pytest.raises(ExecutorError, match="the front Logic project is /tmp/other.logicx"):
        run(client, typed=["pan it"], front=front)
    assert len(client.requests) == 2


def test_a_follow_up_saves_its_actions_as_unfinished_until_its_reply_ends(logic, monkeypatch):
    undo_titles(monkeypatch, "Undo Rename Track", "Undo Create Tracks", "Undo Create Tracks", "Undo Create Tracks")
    seen = []
    monkeypatch.setitem(loop.EXECUTE, "set_volume", lambda logic, **args: seen.append(json.loads(GROUP_PATH.read_text())) or ActionResult(True, "set", True, 0, -3.0))
    client = Client(
        reply(call("duplicate_track", 1, source="Lead Vocal", new_name="Double")),
        reply("Doubled."),
        reply(call("set_pan", 2, track="Adlib", value=-40)),
        reply(call("set_volume", 3, track="Adlib", db=-6)),
        reply("Done."),
    )
    run(client, typed=["pan and lower Adlib"])
    assert [a["tool"] for a in seen[0]["actions"]] == ["duplicate_track", "set_pan"]
    assert seen[0]["undo_title_after"] is None


def test_stopping_a_follow_up_before_its_first_action_keeps_the_last_reply_undoable(logic, monkeypatch):
    undo_titles(monkeypatch, "Undo Rename Track", "Undo Create Tracks", "Undo Create Tracks")

    class Interrupted(Client):
        def stream(self, **request):
            if len(self.requests) == 2:
                raise KeyboardInterrupt
            return super().stream(**request)

    client = Interrupted(reply(call("duplicate_track", 1, source="Lead Vocal", new_name="Double")), reply("Doubled."))
    before = None

    def typed():
        nonlocal before
        before = GROUP_PATH.read_text()
        yield "pan it"

    with pytest.raises(KeyboardInterrupt):
        run(client, typed=typed())
    assert GROUP_PATH.read_text() == before
    assert json.loads(before)["failed"] is None


def test_a_follow_up_whose_first_action_fails_marks_the_run_so_undo_will_not_guess(logic, monkeypatch):
    undo_titles(monkeypatch, "Undo Rename Track", "Undo Create Tracks", "Undo Create Tracks")
    logic["primitive"]("set_pan", fails=True)
    client = Client(reply(call("duplicate_track", 1, source="Lead Vocal", new_name="Double")), reply("Doubled."), reply(call("set_pan", 2, track="Double", value=-40)))
    with pytest.raises(ExecutorError, match="landed somewhere unexpected"):
        run(client, typed=["pan it"])
    group = json.loads(GROUP_PATH.read_text())
    assert "landed somewhere unexpected" in group["failed"]


def test_a_follow_up_after_a_reply_that_changed_nothing_goes_on_when_logic_is_as_it_was(logic, monkeypatch):
    undo_titles(monkeypatch, "Undo Rename Track", "Undo Rename Track", "Undo Create Tracks")
    client = Client(reply("Nothing to do yet."), reply(call("duplicate_track", 1, source="Lead Vocal", new_name="Double")), reply("Doubled."))
    run(client, typed=["double the lead"], tracks=("Lead Vocal", "Adlib", "Verb"))
    group = json.loads(GROUP_PATH.read_text())
    assert [a["tool"] for a in group["actions"]] == ["duplicate_track"]
    assert (group["undo_title_before"], group["undo_title_after"]) == ("Undo Rename Track", "Undo Create Tracks")


def test_logic_is_brought_to_the_front_before_each_action_and_each_read_of_what_the_run_left(logic, monkeypatch):
    undo_titles(monkeypatch, "Undo Rename Track", *["Undo Create Tracks"] * 3)
    seen = []
    monkeypatch.setattr("mixhand.planner.loop.bring_forward", lambda: seen.append(("action", len(logic["ran"]))))
    monkeypatch.setattr("mixhand.executor.group.bring_forward", lambda: seen.append(("read", len(logic["ran"]))))
    client = Client(
        reply(call("duplicate_track", 1, source="Lead Vocal", new_name="Double")),
        reply(call("set_pan", 2, track="Double", value=-40)),
        reply("Done."),
        reply(call("set_pan", 3, track="Double", value=-50)),
        reply("Done."),
    )
    run(client, typed=["further left"])
    assert seen == [("action", 0), ("action", 1), ("read", 2), ("read", 2), ("action", 2), ("read", 3)]
