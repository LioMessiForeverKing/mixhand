import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_explain import TRACKS, doubled, explain, logic  # noqa: F401
from test_produce import Client, call, reply
from typer.testing import CliRunner

from mixhand.cli import app
from mixhand.executor import ExecutorError
from mixhand.executor.actionlog import LOG_PATH
from mixhand.executor.bounce import BOUNCES, bounce
from mixhand.executor.group import GROUP_PATH

FAKE = Path(__file__).parent / "fake_bounce.py"


@pytest.fixture
def helper(tmp_path, monkeypatch):
    calls = tmp_path / "bounce-calls.jsonl"
    monkeypatch.setattr("mixhand.executor.bounce.helper", lambda: FAKE)
    monkeypatch.setattr("mixhand.cli.helper", lambda: FAKE)
    monkeypatch.setattr("mixhand.executor.bounce.STAGING", tmp_path / "Desktop")
    monkeypatch.setenv("FAKE_BOUNCE_CALLS", str(calls))
    monkeypatch.setenv("FAKE_BOUNCE_PIDS", str(tmp_path / "bounce-pids"))

    def behave(**sides):
        monkeypatch.setenv("FAKE_BOUNCE", json.dumps(sides))

    behave.calls = lambda: [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
    return behave


def produce(monkeypatch, *replies, typed=""):
    client = Client(*replies)
    monkeypatch.setattr("mixhand.cli.anthropic.Anthropic", lambda: client)
    result = CliRunner().invoke(app, ["produce", "--bounce", "make it bigger"], input=typed + "\n")
    return result, client


def events():
    return [json.loads(line) for line in LOG_PATH.read_text().splitlines()]


def test_a_bounced_run_has_its_before_ahead_of_the_first_change_and_its_after_once_the_last_follow_up_ends(logic, helper, monkeypatch):
    shown, _ = produce(monkeypatch, doubled(), reply("Doubled."), reply(call("set_pan", 2, track="Double", value=-40)), reply("Panned."), typed="pan it left\n")
    assert shown.exit_code == 0, shown.output
    order = [e["event"] if e["event"] != "bounce" else f"bounce {e['side']}" for e in events()]
    assert order.index("bounce before") < order.index("planner.action")
    assert order.index("planner.follow_up") < order.index("bounce after") == len(order) - 1
    run = events()[0]["run"]
    folder = (BOUNCES / run).resolve()
    assert sorted(p.name for p in folder.iterdir()) == ["after.aif", "before.aif"]
    assert f"✔ Bounced before: {folder / 'before.aif'}" in shown.output
    assert f"✔ Bounced after: {folder / 'after.aif'}" in shown.output
    assert [c["side"] for c in helper.calls()] == ["before", "after"]
    assert "mixhand undo reverses this run." in shown.output


def test_explain_reprints_the_bounces(logic, helper, monkeypatch):
    produce(monkeypatch, doubled(), reply("Doubled."))
    shown = explain().output
    assert shown.index("✔ Bounced before:") < shown.index("✔ Duplicated Lead Vocal → Double") < shown.index("✔ Bounced after:")


def test_a_failed_before_bounce_stops_the_run_before_the_model_is_asked_anything(logic, helper, monkeypatch):
    GROUP_PATH.parent.mkdir(parents=True, exist_ok=True)
    GROUP_PATH.write_text('{"label": "the run before"}')
    helper(before="fail")
    shown, client = produce(monkeypatch, doubled(), reply("Doubled."))
    assert shown.exit_code == 1
    assert "✖ the bounce failed (artifact_not_produced_in_staging)" in shown.output
    assert "nothing was changed" in shown.output
    assert "mixhand undo" not in shown.output
    assert client.requests == []
    assert GROUP_PATH.read_text() == '{"label": "the run before"}'
    assert [c["side"] for c in helper.calls()] == ["before"]
    assert [e["event"] for e in events()][-2:] == ["group.end", "planner.stopped"]


def test_a_failed_after_bounce_keeps_the_run_and_its_undo(logic, helper, monkeypatch):
    helper(after="fail")
    shown, _ = produce(monkeypatch, doubled(), reply("Doubled."))
    assert shown.exit_code == 0, shown.output
    assert "? No after bounce: the bounce failed (artifact_not_produced_in_staging)" in shown.output
    assert "the changes stand, and mixhand undo still reverses them" in shown.output
    group = json.loads(GROUP_PATH.read_text())
    assert (group["failed"], group["undo_title_after"]) == (None, "Undo Create Tracks")
    assert "mixhand undo reverses this run." in shown.output


def test_another_project_in_front_at_the_end_gets_no_after_bounce(logic, helper, monkeypatch):
    def elsewhere():
        raise ExecutorError("the front Logic project is /tmp/other.logicx, not /tmp/x.logicx")

    fake = SimpleNamespace(track_names=lambda: TRACKS, require_project=elsewhere)

    @contextmanager
    def from_env():
        yield fake

    monkeypatch.setattr("mixhand.cli.LogicPro.from_env", from_env)
    shown, _ = produce(monkeypatch, doubled(), reply("Doubled."))
    assert shown.exit_code == 0, shown.output
    assert "? No after bounce: the front Logic project is /tmp/other.logicx" in shown.output
    assert [c["side"] for c in helper.calls()] == ["before"]


def test_a_failed_after_bounce_on_a_run_that_changed_nothing_does_not_point_at_undo(logic, helper, monkeypatch):
    helper(after="fail")
    shown, _ = produce(monkeypatch, reply("Nothing to do."))
    assert shown.exit_code == 0, shown.output
    assert "? No after bounce: the bounce failed (artifact_not_produced_in_staging)" in shown.output
    assert "it is that bounce; nothing was changed" in shown.output
    assert "mixhand undo still reverses" not in shown.output


def test_a_missing_helper_is_refused_before_logic_is_read(logic, monkeypatch, tmp_path):
    monkeypatch.setenv("MIXHAND_LOGICPROMCP", str(tmp_path / "bin" / "LogicProMCP"))
    monkeypatch.setattr("mixhand.cli.read_session", lambda *a, **k: pytest.fail("Logic was read"))
    shown, client = produce(monkeypatch, doubled())
    assert shown.exit_code == 1
    assert f"LogicProMCP's bounce helper is not at {tmp_path / 'share' / 'logic-pro-mcp' / 'logic_bounce.py'}" in shown.output
    assert client.requests == []


def test_the_terminal_gets_focus_back_after_the_after_bounce(logic, helper, monkeypatch):
    seen = []
    monkeypatch.setattr("mixhand.cli.give_back", lambda app: seen.append(("terminal", len(helper.calls()))))
    shown, _ = produce(monkeypatch, doubled(), reply("Doubled."))
    assert shown.exit_code == 0, shown.output
    assert seen == [("terminal", 1), ("terminal", 2)]


def test_a_bounce_whose_file_is_not_there_is_not_reported_as_made(tmp_path, monkeypatch, helper):
    monkeypatch.chdir(tmp_path)
    helper(before="lie")
    with pytest.raises(ExecutorError, match="reported .*before.aif, but no bounce is there"):
        bounce("run1", "before")


def test_a_helper_that_dies_without_a_result_is_an_error(tmp_path, monkeypatch, helper):
    monkeypatch.chdir(tmp_path)
    helper(before="silent")
    with pytest.raises(ExecutorError, match="exited 1 without a result"):
        bounce("run1", "before")


def test_a_hung_helper_is_stopped_at_the_deadline_with_everything_it_started(tmp_path, monkeypatch, helper):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("mixhand.executor.bounce.BOUNCE_WITHIN_S", 2.0)
    helper(before="hang")
    started = time.monotonic()
    with pytest.raises(ExecutorError, match="no answer within 2s"):
        bounce("run1", "before")
    assert time.monotonic() - started < 10
    pids = [int(p) for p in (tmp_path / "bounce-pids").read_text().split()]
    for pid in pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_the_helper_is_told_where_this_mac_drops_bounces(tmp_path, monkeypatch, helper):
    monkeypatch.chdir(tmp_path)
    bounce("run1", "before")
    assert helper.calls()[0]["staging"] == str(tmp_path / "Desktop")
