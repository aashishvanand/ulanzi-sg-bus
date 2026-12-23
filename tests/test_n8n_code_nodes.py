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


def run(js, json_in, state=None, config=None):
    out = subprocess.run(["node", str(RUNNER)], input=json.dumps({"code": js, "json": json_in, "config": config or CONFIG,
                                                                  "state": state or {}}),
                         capture_output=True, text=True, timeout=20, check=True)
    return json.loads(out.stdout)


@pytest.fixture(params=WORKFLOWS)
def wf(request):
    return workflow(request.param)


# ---- contract: same inputs, same output as Python ------------------------

def labels(etas_by_no):
    """What each service would show, the comparable part of seconds computed at slightly different 'now's."""
    return {no: bf.service_label(no, etas) for no, etas in etas_by_no.items()}


SGT = timezone(timedelta(hours=8))


def soon(seconds):
    return (datetime.now(SGT) + timedelta(seconds=seconds)).isoformat()


LTA_CASES = [
    {"Services": [{"ServiceNo": "102", "NextBus": {"EstimatedArrival": "not a date"}}]},
    {"Services": [{"ServiceNo": "102", "NextBus": {"EstimatedArrival": ""}}]},
    {"Services": [{"ServiceNo": "102", "NextBus": {"EstimatedArrival": 12345}}]},
    {"Services": [{"ServiceNo": "102", "NextBus": None, "NextBus2": "junk"}, None, {"NextBus": {}}]},
    {"Services": [{"ServiceNo": 102, "NextBus": {"EstimatedArrival": "2001-01-01T00:00:00+08:00"}}]},
]


@needs_node
@pytest.mark.parametrize("data", LTA_CASES)
def test_normalize_lta_matches_python_on_odd_input(wf, data):
    js = run(code(wf, "Normalize LTA"), data)["result"][0]["json"]["etasByNo"]
    assert js == bf.parse_lta(data)[0]
    assert all(isinstance(v, list) for v in js.values())  # never NaN


@needs_node
def test_normalize_lta_reads_later_buses_like_python(wf):
    # times well away from a minute boundary, so the run-time difference can't flip a label
    data = {"Services": [
        {"ServiceNo": "102", "NextBus": {"EstimatedArrival": soon(430)}, "NextBus2": {"EstimatedArrival": soon(730)},
         "NextBus3": {"EstimatedArrival": soon(1330)}},
        {"ServiceNo": "136", "NextBus": {"EstimatedArrival": ""}, "NextBus2": {"EstimatedArrival": soon(20)}},
    ]}
    js = run(code(wf, "Normalize LTA"), data)["result"][0]["json"]["etasByNo"]
    assert labels(js) == labels(bf.parse_lta(data)[0]) == {"102": "102 8/13", "136": "136 ARR"}
    assert [len(v) for v in js.values()] == [3, 1]


@needs_node
@pytest.mark.parametrize("first, second, marked", [
    ("0", "1", True), (0, 1, True), ("1", "0", False), (1, 0, False), (None, "0", False), ("", "0", False),
])
def test_normalize_lta_reports_timetable_only_like_python(wf, first, second, marked):
    data = {"Services": [{"ServiceNo": "102", "NextBus": {"EstimatedArrival": soon(430), "Monitored": first},
                          "NextBus2": {"EstimatedArrival": soon(730), "Monitored": second}}]}
    js = run(code(wf, "Normalize LTA"), data)["result"][0]["json"]["timetable"]
    assert set(js) == bf.parse_lta(data)[1] == ({"102"} if marked else set())


@needs_node
def test_normalize_lta_repeated_service_drops_the_old_marker(wf):
    data = {"Services": [{"ServiceNo": "136", "NextBus": {"EstimatedArrival": soon(s), "Monitored": m}}
                         for s, m in ((240, "0"), (530, "1"))]}
    assert run(code(wf, "Normalize LTA"), data)["result"][0]["json"]["timetable"] == []


ARRIVELAH_CASES = [
    {"services": [{"no": "102", "next": {"duration_ms": "Infinity"}}]},
    {"services": [{"no": "102", "next": {"duration_ms": "90000"}}]},
    {"services": [{"no": "102", "next": {"duration_ms": None}}, {"no": "136", "next": {}}]},
    {"services": [{"no": "102", "next": {"duration_ms": 90_000}}, {"no": "136", "next": {"duration_ms": 150_000}}]},
    {"services": [{"no": "102", "next": {"duration_ms": -60_000}}, {"no": "136", "next": {"duration_ms": 149_999}}]},
    {"services": [{"no": "102", "next": None, "next2": {"duration_ms": 605_000}, "next3": {"duration_ms": 1_200_000}},
                  {"no": "136", "next": {"duration_ms": 60_400}, "subsequent": {"duration_ms": 1}}]},
    {"services": [{"no": "102", "next": {"duration_ms": 90_000, "monitored": 0}},
                  {"no": "136", "next": {"duration_ms": 90_000, "monitored": 1}, "next2": {"duration_ms": 1, "monitored": 0}}]},
    {"services": [{"no": "136", "next": {"duration_ms": 90_000, "monitored": 0}},  # repeated: the last row wins
                  {"no": "136", "next": {"duration_ms": 540_000, "monitored": 1}}]},
]


@needs_node
@pytest.mark.parametrize("data", ARRIVELAH_CASES)
def test_normalize_arrivelah_matches_python(wf, data):
    js = run(code(wf, "Normalize Arrivelah"), data)["result"][0]["json"]
    assert (js["etasByNo"], set(js["timetable"])) == bf.parse_arrivelah(data)


FRAME_CASES = [
    {"102": [240, 700, 1300], "136": [30]},
    {"102": [600, 900], "136": [100]},
    {"102": [300]},
    {"102": [], "136": [60.4, 60.5]},
    {"102": [61, 121], "136": [61]},          # tie: the first listed is the soonest
    {"136": [3000]},
]


@needs_node
@pytest.mark.parametrize("etas", FRAME_CASES)
def test_build_lines_matches_python(wf, etas):
    bf.configure({"CLOCKS": "10.0.0.1=awtrix", "SERVICES": "102,136"})
    out = run(code(wf, "Build Lines"), {"etasByNo": etas, "source": "lta"})
    js = out["result"][0]["json"]
    py = bf.build_frame(etas)
    assert {k: js[k] for k in ("lines", "colors", "color")} == py
    assert out["state"]["failures"] == 0
    assert out["state"]["last"] == py


@needs_node
def test_build_lines_marks_timetable_times_like_python(wf):
    bf.configure({"CLOCKS": "10.0.0.1=awtrix", "SERVICES": "102,136"})
    etas = {"102": [240, 700], "136": [500]}
    for timetable in (["102"], ["136"], ["102", "136"], []):
        out = run(code(wf, "Build Lines"), {"etasByNo": etas, "timetable": timetable, "source": "lta"})
        assert out["result"][0]["json"]["lines"] == bf.build_frame(etas, timetable)["lines"]


@needs_node
def test_one_empty_answer_keeps_display_two_clear(wf):
    js = code(wf, "Build Lines")
    first = run(js, {"etasByNo": {"102": []}, "source": "lta"}, {"last": {"lines": ["x"]}})
    assert first["result"] == []
    second = run(js, {"etasByNo": {}, "source": "lta"}, first["state"])
    assert second["result"][0]["json"]["hasAnyData"] is False
    assert second["state"]["last"] is None
    back = run(js, {"etasByNo": {"102": [180]}, "source": "lta"}, second["state"])
    assert back["state"]["empties"] == 0


@needs_node
def test_stale_then_failed_state_like_python(wf):
    bf.configure({"CLOCKS": "10.0.0.1=awtrix", "SERVICES": "102,136"})
    js = code(wf, "Stale State")
    assert run(js, {})["result"] == []  # nothing shown yet: leave the clocks alone
    last = bf.build_frame({"102": [240], "136": [500]})
    first = run(js, {}, {"last": last})
    assert {k: first["result"][0]["json"][k] for k in ("lines", "colors", "color")} == bf.stale_frame(last)
    second = run(js, {}, first["state"])
    assert {k: second["result"][0]["json"][k] for k in ("lines", "colors", "color")} == bf.failed_frame()


@needs_node
def test_payloads_carry_colors_and_lifetime(wf):
    frame = {"lines": ["102 4/12", "136 9M"], "colors": ["#00C853", "#FFFFFF"], "color": "#00C853"}
    tc001 = run(code(wf, "Build Payload AWTRIX"), frame)["result"][0]["json"]
    assert tc001["text"] == "102 4/12  136 9M" and tc001["textColor"] == "#00C853"
    assert tc001["lifetimeMs"] == 150_000
    tc002 = run(code(wf, "Build Payload TC002"), frame)["result"][0]["json"]
    if "layout" in tc002:  # AWTRIX NG
        assert [r["color"] for r in tc002["layout"]["regions"]] == frame["colors"]
        assert tc002["lifetimeMs"] == 150_000
    else:  # stock firmware: no TTL there
        assert [t["color"] for t in tc002["text"]] == frame["colors"]


@needs_node
@pytest.mark.parametrize("poll", [5, 30, 120])
def test_lifetime_follows_the_poll_interval_like_python(wf, poll):
    cfg, _ = bf.load_config({"CLOCKS": "10.0.0.1=awtrix", "POLL_SECONDS": str(poll)})
    frame = {"lines": ["102 4M"], "colors": ["#FFFFFF"], "color": "#FFFFFF"}
    for node in ("Build Payload AWTRIX", "Build Payload TC002"):
        out = run(code(wf, node), frame, config={**CONFIG, "POLL_SECONDS": str(poll)})["result"][0]["json"]
        if "text" in out and isinstance(out["text"], list):  # stock firmware: no TTL there
            continue
        assert out["lifetimeMs"] == cfg["LIFETIME_SECONDS"] * 1000, node


@needs_node
def test_a_failed_run_restarts_the_empty_count(wf):
    empty = {"etasByNo": {}, "source": "lta"}
    state = run(code(wf, "Build Lines"), empty)["state"]
    state = run(code(wf, "Stale State"), {}, state)["state"]
    assert run(code(wf, "Build Lines"), empty, state)["result"] == []


# ---- structure ---------------------------------------------------------------

def nodes(wf):
    return {n["name"]: n for n in wf["nodes"]}


def test_every_http_node_has_a_timeout(wf):
    for n in wf["nodes"]:
        if n["type"] == "n8n-nodes-base.httpRequest":
            assert n["parameters"]["options"].get("timeout"), n["name"]


def worst_case_seconds(node):
    tries = node.get("maxTries", 3) if node.get("retryOnFail") else 1
    wait = node.get("waitBetweenTries", 1000) if node.get("retryOnFail") else 0
    return (tries * node["parameters"]["options"]["timeout"] + (tries - 1) * wait) / 1000


def test_worst_case_run_ends_before_the_next_trigger(wf):
    # Every request on the longest path timing out (n8n runs the branches one
    # after another): LTA, arrivelah with its retry, then both clock pushes and the healthcheck ping. It
    # has to fit the execution timeout, which has to fit the trigger interval,
    # so runs can't overlap.
    n = nodes(wf)
    path = ["Fetch LTA Bus Arrival", "Fetch Arrivelah (fallback)", "Push to Clock (AWTRIX)", "Push to Clock 2 (TC002)",
            "Ping Healthcheck"]
    worst = sum(worst_case_seconds(n[name]) for name in path)
    timeout = wf["settings"]["executionTimeout"]
    interval = n["Every 30s"]["parameters"]["rule"]["interval"][0]["secondsInterval"]
    assert worst < timeout < interval, (worst, timeout, interval)


def test_config_poll_seconds_matches_the_trigger(wf):
    config = nodes(wf)["Config (edit per location)"]["parameters"]["assignments"]["assignments"]
    interval = nodes(wf)["Every 30s"]["parameters"]["rule"]["interval"][0]["secondsInterval"]
    assert {a["name"]: a["value"] for a in config}["POLL_SECONDS"] == str(interval)


@pytest.mark.parametrize("name", WORKFLOWS)
def test_templates_have_no_lta_key_field(name):
    # The key belongs in an n8n Header Auth credential, never in the workflow, not even as an empty field.
    assert "LTA_ACCOUNT_KEY" not in (ROOT / name).read_text()


def test_lta_request_does_not_follow_redirects(wf):
    opts = nodes(wf)["Fetch LTA Bus Arrival"]["parameters"]["options"]
    assert opts["redirect"]["redirect"]["followRedirects"] is False


def test_arrivelah_fallback_is_switchable(wf):
    conn = wf["connections"]
    for node in ("Fetch LTA Bus Arrival", "Normalize LTA"):
        assert [c["node"] for c in conn[node]["main"][1]] == ["Arrivelah Fallback On?"], node
    on, off = conn["Arrivelah Fallback On?"]["main"]
    assert [c["node"] for c in on] == ["Fetch Arrivelah (fallback)"]
    assert [c["node"] for c in off] == ["Stale State"]
    config = nodes(wf)["Config (edit per location)"]["parameters"]["assignments"]["assignments"]
    assert {a["name"]: a["value"] for a in config}["ARRIVELAH_FALLBACK"] == "true"


def test_healthcheck_is_optional_and_only_on_the_success_path(wf):
    conn = wf["connections"]
    feeders = {(src, i) for src, c in conn.items() for i, out in enumerate(c["main"])
               for t in out if t["node"] == "Healthcheck On?"}
    assert feeders == {("Normalize LTA", 0), ("Normalize Arrivelah", 0)}
    assert [[c["node"] for c in out] for out in conn["Healthcheck On?"]["main"]] == [["Ping Healthcheck"]]
    config = nodes(wf)["Config (edit per location)"]["parameters"]["assignments"]["assignments"]
    assert {a["name"]: a["value"] for a in config}["HEALTHCHECK_URL"] == ""
    ping = nodes(wf)["Ping Healthcheck"]
    assert ping["onError"] == "continueRegularOutput"  # a dead monitor doesn't fail the run
    # n8n runs branches top to bottom, so the clocks are pushed before the ping
    assert nodes(wf)["Healthcheck On?"]["position"][1] > nodes(wf)["Build Lines"]["position"][1]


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


@needs_node
def test_every_code_node_is_valid_javascript(wf, tmp_path):
    for n in wf["nodes"]:
        if n["type"] == "n8n-nodes-base.code":
            f = tmp_path / "node.js"
            f.write_text(f"(function () {{\n{n['parameters']['jsCode']}\n}});\n")
            subprocess.run(["node", "--check", str(f)], check=True, capture_output=True)


def test_both_variants_share_the_data_path():
    a, b = (workflow(n) for n in WORKFLOWS)
    for node in ("Normalize LTA", "Normalize Arrivelah", "Build Lines", "Stale State", "Build Payload AWTRIX"):
        assert code(a, node) == code(b, node), node
    assert a["connections"] == b["connections"]
    assert a["settings"] == b["settings"]
