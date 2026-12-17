import math
import os
import struct

import pytest

from mixhand.executor.ax import bring_forward
from mixhand.executor.bounce import bounce
from mixhand.executor.logicpro import LogicPro
from mixhand.executor.primitives import set_volume

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(os.environ.get("MIXHAND_LIVE") != "1", reason="drives the real Logic Pro; set MIXHAND_LIVE=1"),
]

TRACK = "Lead Vocal"


def samples(path):
    data = path.read_bytes()
    assert data[:4] == b"FORM" and data[8:12] in (b"AIFF", b"AIFC")
    at, bits, ssnd = 12, None, None
    while at < len(data):
        kind, size = data[at : at + 4], struct.unpack(">I", data[at + 4 : at + 8])[0]
        body = data[at + 8 : at + 8 + size]
        if kind == b"COMM":
            bits = struct.unpack(">h", body[6:8])[0]
        elif kind == b"SSND":
            ssnd = body[8 + struct.unpack(">I", body[:4])[0] :]
        at += 8 + size + size % 2
    assert bits == 24 and ssnd
    return [int.from_bytes(ssnd[i : i + 3], "big", signed=True) for i in range(0, len(ssnd) - 2, 3)]


def rms_db(values):
    return 20 * math.log10(math.sqrt(sum(v * v for v in values) / len(values)) / 2**23)


@pytest.fixture
def unity():
    yield
    bring_forward()
    with LogicPro.from_env() as logic:
        set_volume(logic, TRACK, 0.0)


def test_the_after_bounce_hears_a_fader_moved_between_the_two(tmp_path, monkeypatch, unity):
    monkeypatch.chdir(tmp_path)
    bring_forward()
    with LogicPro.from_env() as logic:
        set_volume(logic, TRACK, 0.0)
    before = samples(bounce("live", "before"))
    bring_forward()
    with LogicPro.from_env() as logic:
        set_volume(logic, TRACK, -12.0)
    after = samples(bounce("live", "after"))
    assert len(after) == len(before)
    assert rms_db(before) > -60
    assert rms_db(after) < rms_db(before) - 3
