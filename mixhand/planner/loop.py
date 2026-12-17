import os
from collections.abc import Callable
from pathlib import Path

import anthropic
from anthropic.types.beta import BetaMessage

from mixhand.executor import ActionResult, ExecutorError
from mixhand.executor.actionlog import log
from mixhand.executor.ax import bring_forward
from mixhand.executor.bounce import bounce as bounce_into
from mixhand.executor.group import Group, begin_group, end_group, record, resume_group
from mixhand.executor.logicpro import LogicPro
from mixhand.executor.primitives import (
    add_send,
    create_aux,
    duplicate_track,
    insert_plugin,
    set_pan,
    set_plugin_param,
    set_send_level,
    set_volume,
)
from mixhand.planner.tools import TOOLS
from mixhand.planner.validate import InvalidAction, Plan, validate
from mixhand.state.models import Session, as_json

MODEL_ENV = "MIXHAND_MODEL"
DEFAULT_MODEL = "claude-opus-5-5"
RETRIES = 2
SYSTEM_PROMPT = Path(__file__).with_name("system_prompt.md")
FINISHED = ("end_turn", "tool_use")
EXECUTE: dict[str, Callable[..., ActionResult]] = {
    "duplicate_track": duplicate_track,
    "insert_plugin": insert_plugin,
    "set_volume": set_volume,
    "set_pan": set_pan,
    "create_aux": create_aux,
    "add_send": add_send,
    "set_send_level": set_send_level,
    "set_plugin_param": set_plugin_param,
}


class PlannerError(Exception):
    pass


class NothingChanged(ExecutorError):
    pass


def produce(
    logic: LogicPro,
    client: anthropic.Anthropic,
    prompt: str,
    session: Session,
    text: Callable[[str], None],
    line: Callable[..., None],
    follow_up: Callable[[], str | None],
    bounce: bool = False,
) -> bool:
    model = os.environ.get(MODEL_ENV, "").strip() or DEFAULT_MODEL
    plan = Plan.of(session)
    items: list = [{"role": "user", "content": f"{prompt}\n\nThe session, read from Logic just now:\n{as_json(session)}"}]
    group = begin_group(prompt, session.project.path, [c.name for c in session.tracks])
    try:
        saved = False
        if bounce:
            try:
                _bounced(group.run, "before", line)
            except BaseException as e:
                end_group(logic, group, failed=_why(e))
                if isinstance(e, ExecutorError):
                    raise NothingChanged(f"{e}; nothing was changed") from e
                raise
        while True:
            try:
                _run(logic, client, model, plan, group, items, text, line)
            except BaseException as e:
                if plan.actions or not saved:
                    end_group(logic, group, failed=None if isinstance(e, (PlannerError, anthropic.APIError)) else _why(e))
                raise
            saved = end_group(logic, group)
            prompt = follow_up()
            if prompt is None:
                if bounce:
                    try:
                        bring_forward()
                        logic.require_project()
                        _bounced(group.run, "after", line)
                    except ExecutorError as e:
                        kept = "the changes stand, and mixhand undo still reverses them" if saved else "nothing was changed"
                        detail = f"No after bounce: {e}; {kept}"
                        log("bounce", run=group.run, side="after", status="unknown", detail=detail)
                        line("unknown", detail)
                return saved
            log("planner.follow_up", run=group.run, text=prompt)
            resume_group(logic, group)
            plan.actions = 0
            items.append({"role": "user", "content": prompt})
    except BaseException as e:
        log("planner.stopped", run=group.run, detail=_why(e))
        raise


def _bounced(run: str, side: str, line: Callable[..., None]) -> None:
    path = bounce_into(run, side)
    detail = f"Bounced {side}: {path}"
    log("bounce", run=run, side=side, status="pass", detail=detail, path=str(path))
    line("pass", detail)


def _why(e: BaseException) -> str:
    return str(e) or type(e).__name__


def _run(
    logic: LogicPro,
    client: anthropic.Anthropic,
    model: str,
    plan: Plan,
    group: Group,
    items: list,
    text: Callable[[str], None],
    line: Callable[..., None],
) -> None:
    refused = 0
    while True:
        response = _turn(client, model, items, text, group.run)
        if response.stop_reason == "refusal":
            raise PlannerError("the model declined to go on")
        if response.stop_reason not in FINISHED:
            raise PlannerError(f"the model's reply stopped short ({response.stop_reason}), so none of its actions were run")
        items.append({"role": "assistant", "content": response.content})
        calls = [block for block in response.content if block.type == "tool_use"]
        if not calls:
            return
        results: list = []
        items.append({"role": "user", "content": results})
        for call in calls:
            try:
                args = dict(call.input)
                validate(call.name, args, plan)
            except InvalidAction as e:
                refused += 1
                detail = f"Refused {call.name}: {e}"
                log("planner.refused", run=group.run, tool=call.name, detail=detail)
                line("fail", detail)
                if refused > RETRIES:
                    raise PlannerError(f"the model gave {refused} invalid actions in a row, so the run stopped") from e
                results.append({"type": "tool_result", "tool_use_id": call.id, "content": f"Refused: {e}", "is_error": True})
                continue
            refused = 0
            reason = args.pop("reason")
            plan.actions += 1
            bring_forward()
            result = EXECUTE[call.name](logic, **args)
            record(group, call.name, args, result)
            plan.apply(call.name, args, result)
            log("planner.action", run=group.run, tool=call.name, args=args, detail=result.detail, reason=reason)
            line("pass", result.detail, reason)
            results.append({"type": "tool_result", "tool_use_id": call.id, "content": result.detail})


def _turn(client: anthropic.Anthropic, model: str, items: list, text: Callable[[str], None], run: str) -> BetaMessage:
    shown: list[str] = []
    try:
        with client.beta.messages.stream(
            model=model,
            max_tokens=64000,
            system=SYSTEM_PROMPT.read_text(),
            messages=items,
            tools=TOOLS,
            tool_choice={"type": "auto", "disable_parallel_tool_use": True},
            thinking={"type": "adaptive", "display": "updates"},
            output_config={"effort": "medium"},
            cache_control={"type": "ephemeral"},
            betas=["thinking-display-updates-2026-08-18"],
        ) as stream:
            for event in stream:
                part = event.text if event.type == "text" else event.thinking if event.type == "thinking" else ""
                if part:
                    text(part)
                    shown.append(part)
            return stream.get_final_message()
    finally:
        if shown:
            log("planner.text", run=run, text="".join(shown))
