"""The n8n workflows' Code-node JavaScript, run under Node, against the same inputs as the
Python feeder (contract tests), plus structural checks of both public workflows."""
import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import bus_feeder as bf

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ["n8n_bus_workflow.json", "n8n_bus_workflow.ulanzi-firmware.json"]
RUNNER = Path(__file__).with_name("run_code_node.js")
CONFIG = {"SERVICES": "102,136"}

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def workflow(name):
    return json.loads((ROOT / name).read_text())


def code(wf, node):
    return next(n for n in wf["nodes"] if n["name"] == node)["parameters"]["jsCode"]


def run(js, json_in, state=None):
    out = subprocess.run(["node", str(RUNNER)], input=json.dumps({"code": js, "json": json_in, "config": CONFIG,
                                                                  "state": state or {}}),
                         capture_output=True, text=True, timeout=20, check=True)
    return json.loads(out.stdout)


@pytest.fixture(params=WORKFLOWS)
def wf(request):
    return workflow(request.param)


# ---- contract: same inputs, same minutes as Python ------------------------

LTA_CASES = [
    {"Services": [{"ServiceNo": "102", "NextBus": {"EstimatedArrival": "not a date"}}]},
    {"Services": [{"ServiceNo": "102", "NextBus": {"EstimatedArrival": ""}}]},
    {"Services": [{"ServiceNo": "102", "NextBus": {"EstimatedArrival": 12345}}]},
    {"Services": [{"ServiceNo": "102", "NextBus": None}, None, {"NextBus": {}}]},
    {"Services": [{"ServiceNo": 102, "NextBus": {"EstimatedArrival": "2001-01-01T00:00:00+08:00"}}]},
]


@needs_node
@pytest.mark.parametrize("data", LTA_CASES)
def test_normalize_lta_matches_python_on_odd_input(wf, data):
    js = run(code(wf, "Normalize LTA"), data)["result"][0]["json"]["minutesByNo"]
    assert js == bf.parse_lta(data)
    assert all(v is None or isinstance(v, int) for v in js.values())  # never NaN


@needs_node
def test_normalize_lta_future_time_matches_python(wf):
    soon = (datetime.now(timezone(timedelta(hours=8))) + timedelta(minutes=7, seconds=10)).isoformat()
    data = {"Services": [{"ServiceNo": "102", "NextBus": {"EstimatedArrival": soon}}]}
    js = run(code(wf, "Normalize LTA"), data)["result"][0]["json"]["minutesByNo"]
    assert js == bf.parse_lta(data) == {"102": 7}


ARRIVELAH_CASES = [
    {"services": [{"no": "102", "next": {"duration_ms": "Infinity"}}]},
    {"services": [{"no": "102", "next": {"duration_ms": "90000"}}]},
    {"services": [{"no": "102", "next": {"duration_ms": None}}, {"no": "136", "next": {}}]},
    {"services": [{"no": "102", "next": {"duration_ms": 90_000}}, {"no": "136", "next": {"duration_ms": 150_000}}]},
    {"services": [{"no": "102", "next": {"duration_ms": -60_000}}, {"no": "136", "next": {"duration_ms": 149_999}}]},
]


@needs_node
@pytest.mark.parametrize("data", ARRIVELAH_CASES)
def test_normalize_arrivelah_matches_python(wf, data):
    js = run(code(wf, "Normalize Arrivelah"), data)["result"][0]["json"]["minutesByNo"]
    assert js == bf.parse_arrivelah(data)


@needs_node
def test_build_lines_labels_match_python(wf):
    bf.configure({"CLOCKS": "10.0.0.1=awtrix", "SERVICES": "102,136"})
    minutes = {"102": 0, "136": 12}
    out = run(code(wf, "Build Lines"), {"minutesByNo": minutes, "source": "lta"})
    assert out["result"][0]["json"]["lines"] == bf.build_lines(minutes) == ["102 ARR", "136 12MIN"]
    assert out["state"]["failures"] == 0


@needs_node
def test_one_empty_answer_keeps_display_two_clear(wf):
    js = code(wf, "Build Lines")
    first = run(js, {"minutesByNo": {}, "source": "lta"})
    assert first["result"] == []
    second = run(js, {"minutesByNo": {}, "source": "lta"}, first["state"])
    assert second["result"][0]["json"]["hasAnyData"] is False
    back = run(js, {"minutesByNo": {"102": 3}, "source": "lta"}, second["state"])
    assert back["state"]["empties"] == 0


@needs_node
def test_stale_state_after_two_failures(wf):
    js = code(wf, "Stale State")
    first = run(js, {})
    assert first["result"] == []
    second = run(js, {}, first["state"])
    assert second["result"][0]["json"]["lines"] == ["102 ?", "136 ?"] == bf.stale_lines()


# ---- structure ---------------------------------------------------------------

def test_every_http_node_has_a_timeout(wf):
    for n in wf["nodes"]:
        if n["type"] == "n8n-nodes-base.httpRequest":
            assert n["parameters"]["options"].get("timeout"), n["name"]


def test_clock_pushes_and_clears_never_stop_the_run(wf):
    for n in wf["nodes"]:
        if n["name"].startswith(("Push to Clock", "Clear Clock")):
            assert n.get("onError") == "continueRegularOutput", n["name"]


def test_fallback_failures_reach_the_stale_state(wf):
    conn = wf["connections"]
    for node in ("Fetch Arrivelah (fallback)", "Normalize Arrivelah"):
        outputs = conn[node]["main"]
        assert [c["node"] for c in outputs[1]] == ["Stale State"], node
    assert conn["Stale State"]["main"][0][0]["node"] == "Any Bus Scheduled?"


def test_both_variants_share_the_data_path():
    a, b = (workflow(n) for n in WORKFLOWS)
    for node in ("Normalize LTA", "Normalize Arrivelah", "Build Lines", "Stale State"):
        assert code(a, node) == code(b, node), node
    assert a["connections"] == b["connections"]
