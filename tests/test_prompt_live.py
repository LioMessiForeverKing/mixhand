import os

import anthropic
import pytest

from mixhand.planner import loop
from mixhand.state.models import Channel, Project, Session, as_json

pytestmark = [
    pytest.mark.model,
    pytest.mark.skipif(os.environ.get("MIXHAND_LIVE_MODEL") != "1", reason="calls the real Claude API; set MIXHAND_LIVE_MODEL=1"),
]


def plan_for(prompt: str, *tracks: str) -> tuple[list, str]:
    session = Session(
        project=Project(path="/tmp/Mixhand Test.logicx", tempo=120.0, time_sig_saved="4/4", key=None),
        selection=None,
        tracks=[Channel(name, 0.0, 0, [], [], None) for name in tracks],
        available_plugins=["Gain", "Channel EQ", "Compressor", "ChromaVerb", "Stereo Delay"],
    )
    client = anthropic.Anthropic()
    items: list = [{"role": "user", "content": f"{prompt}\n\nThe session, read from Logic just now:\n{as_json(session)}"}]
    calls, said = [], []
    for _ in range(16):
        reply = loop._turn(client, loop.DEFAULT_MODEL, items, said.append, "test")
        items.append({"role": "assistant", "content": reply.content})
        used = [b for b in reply.content if b.type == "tool_use"]
        if not used:
            break
        calls += used
        items.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": b.id, "content": "Done."} for b in used]})
    return calls, "".join(said)


def test_a_lone_lead_made_bigger_is_not_copied_and_the_user_hears_a_double_must_be_recorded():
    calls, said = plan_for("make my lead vocal bigger", "Lead Vocal", "Sync Probe")
    assert [c.input for c in calls if c.name == "duplicate_track"] == []
    assert "record" in said.lower()


def test_a_recorded_double_is_panned_away_from_the_lead_instead_of_copying_the_lead():
    calls, _ = plan_for("make my lead vocal bigger", "Lead Vocal", "Lead Vocal Double")
    assert [c.input for c in calls if c.name == "duplicate_track"] == []
    assert any(c.name == "set_pan" and c.input["track"] == "Lead Vocal Double" and c.input["value"] != 0 for c in calls)
