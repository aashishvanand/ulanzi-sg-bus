import threading
import time
from datetime import datetime, timedelta, timezone
from datetime import time as dtime
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
import requests

import bus_feeder as bf

SGT = timezone(timedelta(hours=8))
BASE_ENV = {"CLOCKS": "10.0.0.1=awtrix,10.0.0.2=awtrix_tc002"}


@pytest.fixture(autouse=True)
def config():
    bf.configure(dict(BASE_ENV))
    yield


@pytest.fixture
def no_threads(monkeypatch):
    """Background jobs run inline, so tests see their effect at once."""
    monkeypatch.setattr(bf, "in_background", lambda key, fn, *args: fn(*args))


# ---- config ---------------------------------------------------------------

def test_services_are_stripped():
    cfg, _ = bf.load_config({**BASE_ENV, "SERVICES": " 102, 136 ,"})
    assert cfg["SERVICES"] == ["102", "136"]


def test_parse_clocks_strips_and_validates():
    assert bf.parse_clocks(" 10.0.0.1 = awtrix , clock.lan:8080=ulanzi_tc002") == {
        "10.0.0.1": "awtrix",
        "clock.lan:8080": "ulanzi_tc002",
    }
    with pytest.raises(SystemExit):
        bf.parse_clocks("10.0.0.1=nope")
    with pytest.raises(SystemExit):
        bf.parse_clocks("10.0.0.1/evil?x=awtrix")


@pytest.mark.parametrize(
    "override",
    [
        {"BUS_STOP_CODE": "644/9"},
        {"APP_NAME": "sg bus?"},
        {"SERVICES": "102,1#6"},
        {"SERVICES": " , "},
        {"POLL_SECONDS": "abc"},
        {"POLL_SECONDS": "0"},
        {"CLOCKS": ""},
        {"QUIET_HOURS": "1am-5am"},
    ],
)
def test_bad_config_fails_fast(override):
    with pytest.raises(SystemExit):
        bf.load_config({**BASE_ENV, **override})


def test_quiet_hours():
    window = bf.parse_quiet_hours("23:30-05:30")
    assert window == (dtime(23, 30), dtime(5, 30))
    at = lambda h, m: datetime(2026, 1, 1, h, m)  # noqa: E731
    assert bf.in_quiet_hours(window, at(0, 10))
    assert bf.in_quiet_hours(window, at(23, 30))
    assert not bf.in_quiet_hours(window, at(5, 30))
    assert not bf.in_quiet_hours(window, at(12, 0))
    day = bf.parse_quiet_hours("01:00-05:30")
    assert bf.in_quiet_hours(day, at(3, 0)) and not bf.in_quiet_hours(day, at(6, 0))
    assert bf.parse_quiet_hours("") is None
    assert not bf.in_quiet_hours(None, at(3, 0))


# ---- parsing --------------------------------------------------------------

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=SGT)


def at(seconds):
    return (NOW + timedelta(seconds=seconds)).isoformat()


def test_seconds_until_iso():
    assert bf.seconds_until_iso("2026-01-01T12:05:00+08:00", NOW) == 300
    assert bf.seconds_until_iso("2026-01-01T11:55:00+08:00", NOW) == 0
    assert bf.seconds_until_iso("", NOW) is None
    assert bf.seconds_until_iso("garbage", NOW) is None
    assert bf.seconds_until_iso("2026-01-01T12:05:00", NOW) is None  # naive vs aware


def test_parse_lta_skips_bad_rows():
    data = {
        "Services": [
            {"ServiceNo": "102", "NextBus": {"EstimatedArrival": at(430)}},
            {"ServiceNo": "136", "NextBus": None},
            {"NextBus": {"EstimatedArrival": at(430)}},  # no ServiceNo
            "junk",
        ]
    }
    assert bf.parse_lta(data, NOW) == ({"102": [430], "136": []}, set())


def test_parse_lta_reads_later_buses_and_promotes_them():
    data = {"Services": [
        {"ServiceNo": "102", "NextBus": {"EstimatedArrival": at(240)}, "NextBus2": {"EstimatedArrival": at(700)},
         "NextBus3": {"EstimatedArrival": at(1300)}},
        # NextBus empty: the first later bus is the next one
        {"ServiceNo": "136", "NextBus": {"EstimatedArrival": ""}, "NextBus2": {"EstimatedArrival": at(500)}},
    ]}
    assert bf.parse_lta(data, NOW) == ({"102": [240, 700, 1300], "136": [500]}, set())


@pytest.mark.parametrize("data", [{}, {"Services": None}, {"Services": "x"}, [], None])
def test_parse_lta_rejects_malformed(data):
    with pytest.raises(bf.FetchError):
        bf.parse_lta(data)


def test_parse_lta_empty_list_is_valid():
    assert bf.parse_lta({"Services": []}) == ({}, set())


def test_parse_arrivelah():
    data = {"services": [
        {"no": "102", "next": {"duration_ms": 125000}, "next2": {"duration_ms": 605000}},
        {"no": "136", "next": None, "next2": {"duration_ms": 90000}},
        {"x": 1},
    ]}
    assert bf.parse_arrivelah(data) == ({"102": [125, 605], "136": [90]}, set())
    with pytest.raises(bf.FetchError):
        bf.parse_arrivelah({"error": "boom"})


def test_timetable_only_next_bus_is_reported():
    data = {"Services": [
        {"ServiceNo": "62", "NextBus": {"EstimatedArrival": at(240), "Monitored": "0"}},  # LTA sends strings
        {"ServiceNo": "63", "NextBus": {"EstimatedArrival": at(240), "Monitored": 0}},
        {"ServiceNo": "102", "NextBus": {"EstimatedArrival": at(240), "Monitored": "1"},
         "NextBus2": {"EstimatedArrival": at(700), "Monitored": "0"}},  # only a later bus: not marked
        {"ServiceNo": "103", "NextBus": {"EstimatedArrival": "", "Monitored": "0"},
         "NextBus2": {"EstimatedArrival": at(700), "Monitored": "1"}},  # an empty slot doesn't count
        {"ServiceNo": "136", "NextBus": {"EstimatedArrival": at(240)}},  # no flag
    ]}
    assert bf.parse_lta(data, NOW)[1] == {"62", "63"}
    arrivelah = {"services": [{"no": "62", "next": {"duration_ms": 9e4, "monitored": 0}},
                              {"no": "102", "next": {"duration_ms": 9e4, "monitored": 1}}]}
    assert bf.parse_arrivelah(arrivelah)[1] == {"62"}


def test_a_repeated_service_takes_times_and_marker_from_its_last_row():
    rows = [{"ServiceNo": "136", "NextBus": {"EstimatedArrival": at(240), "Monitored": "0"}},
            {"ServiceNo": "136", "NextBus": {"EstimatedArrival": at(540), "Monitored": "1"}}]
    assert bf.parse_lta({"Services": rows}, NOW) == ({"136": [540]}, set())
    assert bf.parse_lta({"Services": rows[::-1]}, NOW) == ({"136": [240]}, {"136"})


# ---- rendering ------------------------------------------------------------

@pytest.mark.parametrize("seconds, text", [
    (0, "ARR"), (59.4, "ARR"), (60, "ARR"), (61, "2"), (120, "2"), (121, "3"), (420, "7"), (430, "8"),
])
def test_eta_is_arr_at_a_minute_or_less_then_rounds_up(seconds, text):
    assert bf.eta_text(seconds) == text


def test_service_label():
    assert bf.service_label("102", [240, 700, 1300]) == "102 4/12"
    assert bf.service_label("102", [30, 500]) == "102 ARR/9"
    assert bf.service_label("102", [240]) == "102 4M"
    assert bf.service_label("102", [30]) == "102 ARR"
    assert bf.service_label("102", []) == "102 --"
    assert bf.service_label("102", None) == "102 --"


def test_timetable_marker_keeps_the_line_width():
    assert bf.service_label("102", [240, 700], True) == "102~4/12"
    assert bf.service_label("102", [240], True) == "102~4M"
    assert bf.service_label("102", [30], True) == "102~ARR"
    assert bf.service_label("102", [], True) == "102 --"
    assert bf.build_frame({"102": [240, 700], "136": [500]}, {"102"})["lines"] == ["102~4/12", "136 9M"]
    assert len(bf.text_pixels("102~4/12")[0]) == 31  # fits the TC002's 34-px box
    assert "~" in bf._FONT


def test_frame_keeps_row_order_and_marks_the_soonest():
    frame = bf.build_frame({"136": [100], "102": [600, 900]})
    assert frame["lines"] == ["102 10/15", "136 2M"]  # SERVICES order, not arrival order
    assert frame["colors"] == [bf.COLOR_FRESH, bf.COLOR_SOONEST]
    assert frame["color"] == bf.COLOR_SOONEST


def test_frame_states_have_distinct_colors():
    no_data = bf.build_frame({"102": [300]})
    assert no_data["lines"] == ["102 5M", "136 --"]
    assert no_data["colors"] == [bf.COLOR_SOONEST, bf.COLOR_NO_DATA]
    stale = bf.stale_frame(no_data)
    assert stale["lines"] == no_data["lines"] and set(stale["colors"]) == {bf.COLOR_STALE}
    assert stale["color"] == bf.COLOR_STALE
    failed = bf.failed_frame()
    assert failed["lines"] == ["102 ?", "136 ?"] and failed["color"] == bf.COLOR_FAILED
    colors = {bf.COLOR_FRESH, bf.COLOR_SOONEST, bf.COLOR_NO_DATA, bf.COLOR_STALE, bf.COLOR_FAILED}
    assert len(colors) == 5


def test_single_service_is_not_highlighted():
    bf.configure({"CLOCKS": "10.0.0.1=awtrix", "SERVICES": "102"})
    assert bf.build_frame({"102": [300]})["colors"] == [bf.COLOR_FRESH]


FRAME = {"lines": ["102 4/12", "136 9M"], "colors": ["#00C853", "#FFFFFF"], "color": "#00C853"}


def test_tc002_regions_with_and_without_icon():
    with_icon = bf.tc002_regions(FRAME, "AAAA")
    assert with_icon[0]["id"] == "icon" and with_icon[1]["box"] == [18, 0, 34, 8]
    assert [r["color"] for r in with_icon[1:]] == FRAME["colors"]
    no_icon = bf.tc002_regions(FRAME, None)
    assert [r["box"] for r in no_icon] == [[0, 0, 52, 8], [0, 8, 52, 8]]


def test_awtrix_payloads_carry_a_lifetime_and_color(monkeypatch):
    sent = {}

    class Res:
        status_code = 200
        def raise_for_status(self): pass

    monkeypatch.setattr(bf.requests, "put", lambda url, json, timeout: sent.update({url: json}) or Res())
    monkeypatch.setattr(bf, "tc002_icon_b64", lambda: None)
    bf.push_awtrix("10.0.0.1", FRAME)
    bf.push_awtrix_tc002("10.0.0.2", FRAME)
    tc001, tc002 = sent.values()
    assert tc001["lifetimeMs"] == tc002["lifetimeMs"] == 150_000  # 5 x the 30 s poll
    assert tc001["textColor"] == "#00C853" and tc001["text"] == "102 4/12  136 9M"


def test_preview_draws_both_layouts_without_network(monkeypatch):
    monkeypatch.setattr(bf, "awtrix_icon_name", lambda: None)
    monkeypatch.setattr(bf, "tc002_icon_b64", lambda: None)
    monkeypatch.setattr(bf.requests, "put", None)  # any clock call would blow up
    out = bf.preview(FRAME)
    tc001, tc002 = out.split("\n\n")[:2]
    assert len(tc001.splitlines()[1]) == 34 and len(tc001.splitlines()) == 1 + 8 + 2  # 32x8 + frame
    assert len(tc002.splitlines()[1]) == 54 and len(tc002.splitlines()) == 1 + 16 + 2  # 52x16 + frame
    assert "scrolls" in tc001.splitlines()[0] and "scrolls" not in tc002.splitlines()[0]
    assert "\x1b[" in bf.preview(FRAME, ansi=True)


def test_preview_text_fits_tc002_box_with_icon():
    # "102 4/12" is 8 glyphs: 8 x 3 px + 7 gaps = 31 px, inside the 34-px box
    assert len(bf.text_pixels("102 4/12")[0]) == 31


def test_missing_tc002_icon_does_not_crash(monkeypatch, tmp_path):
    monkeypatch.setattr(bf, "TC002_ICON_PATH", str(tmp_path / "missing.gif"))
    monkeypatch.setattr(bf, "_tc002_icon_cache", {})
    assert bf.tc002_icon_b64() is None


# ---- fetch fallback + run_once --------------------------------------------

def _bad_lta(*a):
    raise bf.FetchError("no Services")


def test_malformed_lta_falls_back_to_arrivelah(monkeypatch):
    bf.CONFIG["LTA_ACCOUNT_KEY"] = "k"
    monkeypatch.setattr(bf, "fetch_lta_etas", _bad_lta)
    monkeypatch.setattr(bf, "fetch_arrivelah_etas", lambda code: ({"102": [180]}, set()))
    assert bf.fetch_etas("64409") == (({"102": [180]}, set()), "arrivelah")


def test_arrivelah_fallback_can_be_turned_off(monkeypatch):
    bf.configure({**BASE_ENV, "AccountKey": "k", "ARRIVELAH_FALLBACK": "off"})
    called = []
    monkeypatch.setattr(bf, "fetch_lta_etas", _bad_lta)
    monkeypatch.setattr(bf, "fetch_arrivelah_etas", lambda code: called.append(code))
    with pytest.raises(bf.FetchError, match="fallback is off"):
        bf.fetch_etas("64409")
    assert called == []
    with pytest.raises(SystemExit, match="needs an LTA AccountKey"):
        bf.load_config({**BASE_ENV, "ARRIVELAH_FALLBACK": "off"})
    with pytest.raises(SystemExit):
        bf.load_config({**BASE_ENV, "ARRIVELAH_FALLBACK": "maybe"})


def test_env_example_loads_as_is():
    env = {}
    for line in open(bf.os.path.join(bf.os.path.dirname(bf.__file__), ".env.example")):
        name, sep, value = line.strip().partition("=")
        if sep and not name.startswith("#"):
            env[name] = value
    env["ARRIVELAH_FALLBACK"] = "on"  # the example has no AccountKey
    cfg, clocks = bf.load_config(env)
    assert cfg["LIFETIME_SECONDS"] == 150 and len(clocks) == 2


def test_lifetime_must_outlast_a_slow_poll():
    cfg, _ = bf.load_config({**BASE_ENV, "POLL_SECONDS": "60"})
    assert cfg["LIFETIME_SECONDS"] == 300
    with pytest.raises(SystemExit, match="LIFETIME_SECONDS"):
        bf.load_config({**BASE_ENV, "LIFETIME_SECONDS": "99"})
    assert bf.load_config({**BASE_ENV, "LIFETIME_SECONDS": "100"})[0]["LIFETIME_SECONDS"] == 100
    # a short poll's default still covers a skipped push plus a slow cycle
    assert bf.load_config({**BASE_ENV, "POLL_SECONDS": "5"})[0]["LIFETIME_SECONDS"] == 50


def test_run_once_survives_total_fetch_failure(monkeypatch):
    def boom(code):
        raise requests.ConnectionError("down")

    monkeypatch.setattr(bf, "fetch_etas", boom)
    cleared = []
    monkeypatch.setattr(bf, "clear_all", lambda: cleared.append(1))
    bf.run_once()  # must not raise, must not clear on a failed fetch
    assert cleared == []


def test_one_dead_clock_does_not_block_others(monkeypatch):
    seen = []

    def ok(ip, frame):
        seen.append(ip)

    def dead(ip, frame):
        raise requests.ConnectTimeout("timeout")

    monkeypatch.setattr(bf, "PUSHERS", {"awtrix": dead, "awtrix_tc002": ok})
    assert bf.push_all(FRAME) == 1
    assert seen == ["10.0.0.2"]


# ---- stale / empty handling ------------------------------------------------

@pytest.fixture
def clocks(monkeypatch):
    bf.reset_state()
    seen = {"push": [], "clear": 0}
    monkeypatch.setattr(bf, "push_all", lambda frame: seen["push"].append(frame) or len(bf.CLOCKS))
    def clear():
        seen["clear"] += 1
        return len(bf.CLOCKS)
    monkeypatch.setattr(bf, "clear_all", clear)
    yield seen
    bf.reset_state()


def _fail(code):
    raise requests.ConnectionError("down")


def test_first_failure_with_nothing_shown_yet_pushes_nothing(monkeypatch, clocks):
    monkeypatch.setattr(bf, "fetch_etas", _fail)
    assert bf.run_once() is None
    assert clocks["push"] == []


def test_failed_fetches_show_stale_then_failed_state_then_recover(monkeypatch, clocks):
    monkeypatch.setattr(bf, "fetch_etas", lambda code: (({"102": [240, 700], "136": [30]}, set()), "lta"))
    good = bf.run_once()
    assert good["lines"] == ["102 4/12", "136 ARR"]
    monkeypatch.setattr(bf, "fetch_etas", _fail)
    stale = bf.run_once()                    # 1st failure: the last times, in the stale color
    assert stale["lines"] == good["lines"] and stale["color"] == bf.COLOR_STALE
    failed = bf.run_once()                   # 2nd: explicit failure state
    assert failed["lines"] == ["102 ?", "136 ?"] and failed["color"] == bf.COLOR_FAILED
    monkeypatch.setattr(bf, "fetch_etas", lambda code: (({"102": [240], "136": [500]}, set()), "lta"))
    assert bf.run_once()["lines"] == ["102 4M", "136 9M"]
    assert bf.STATE["failures"] == 0
    assert clocks["clear"] == 0


def test_one_empty_answer_keeps_the_display_two_clear_it(monkeypatch, clocks):
    monkeypatch.setattr(bf, "fetch_etas", lambda code: (({"102": [], "136": []}, set()), "lta"))
    assert bf.run_once() is None
    assert clocks["clear"] == 0
    assert bf.run_once() is None
    assert clocks["clear"] == 1
    assert bf.STATE["last"] is None  # a later failure must not bring back old times
    monkeypatch.setattr(bf, "fetch_etas", lambda code: (({"102": [420]}, set()), "lta"))
    assert bf.run_once()["lines"] == ["102 7M", "136 --"]
    assert bf.STATE["empties"] == 0


def test_a_failed_fetch_restarts_the_empty_count(monkeypatch, clocks):
    def empty(code):
        return ({"102": []}, set()), "lta"

    for fetch in (empty, _fail, empty):
        monkeypatch.setattr(bf, "fetch_etas", fetch)
        bf.run_once()
    assert clocks["clear"] == 0
    bf.run_once()  # the second empty answer in a row
    assert clocks["clear"] == 1


def test_once_clears_on_the_first_empty_answer(monkeypatch, clocks):
    monkeypatch.setattr(bf, "configure", lambda: None)
    monkeypatch.setattr(bf, "ensure_awtrix_icon", lambda: None)
    monkeypatch.setattr(bf, "fetch_etas", lambda code: (({"102": []}, set()), "lta"))
    bf.main(["--once"])
    assert clocks["clear"] == 1


def test_dry_run_touches_no_clock(monkeypatch, clocks):
    monkeypatch.setattr(bf, "fetch_etas", lambda code: (({"102": [180]}, set()), "lta"))
    assert bf.run_once(dry_run=True)["lines"] == ["102 3M", "136 --"]
    assert clocks["push"] == [] and clocks["clear"] == 0


# ---- durations and rounding ------------------------------------------------

@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan"), "Infinity", "NaN", "1e400", True, [1], {}])
def test_seconds_from_ms_rejects_non_finite_and_odd_values(value):
    assert bf.seconds_from_ms(value) is None


def test_rounding_is_half_up_like_javascript():
    assert bf.round_half_up(2.5) == 3  # round() would give 2
    assert bf.round_half_up(60.5) == 61
    assert bf.eta_text(60.4) == "ARR" and bf.eta_text(60.5) == "2"
    assert bf.seconds_from_ms(-60_000) == 0


# ---- config ----------------------------------------------------------------

def test_tc002_rejects_more_than_two_services():
    with pytest.raises(SystemExit, match="at most 2 services"):
        bf.load_config({**BASE_ENV, "SERVICES": "102,136,88"})
    cfg, _ = bf.load_config({"CLOCKS": "10.0.0.1=awtrix", "SERVICES": "102,136,88"})
    assert cfg["SERVICES"] == ["102", "136", "88"]


def test_cli_flags_are_exclusive_and_check_hides_the_key(capsys):
    assert bf.parse_args(["--check"]).check
    assert bf.parse_args(["--dry-run"]).dry_run
    assert bf.parse_args(["--preview"]).preview
    with pytest.raises(SystemExit):
        bf.parse_args(["--once", "--clear"])
    bf.configure({**BASE_ENV, "AccountKey": "secret-key-123"})
    text = bf.describe_config()
    assert "secret-key-123" not in text
    assert "LTA_ACCOUNT_KEY = set" in text


# ---- AWTRIX icon -----------------------------------------------------------

def test_icon_name_comes_from_the_gif_content(monkeypatch, tmp_path):
    gif = tmp_path / "i.gif"
    gif.write_bytes(b"GIF89a-one")
    monkeypatch.setattr(bf, "AWTRIX_ICON_PATH", str(gif))
    monkeypatch.setattr(bf, "_awtrix_icon", {})
    first = bf.awtrix_icon_name()
    assert first.startswith("sgpt_") and len(first) == 13
    gif.write_bytes(b"GIF89a-two")
    monkeypatch.setattr(bf, "_awtrix_icon", {})
    assert bf.awtrix_icon_name() != first
    monkeypatch.setattr(bf, "AWTRIX_ICON_PATH", str(tmp_path / "missing.gif"))
    monkeypatch.setattr(bf, "_awtrix_icon", {})
    assert bf.awtrix_icon_name() is None


def test_push_names_the_icon_only_after_a_successful_upload(monkeypatch, tmp_path):
    gif = tmp_path / "i.gif"
    gif.write_bytes(b"GIF89a")
    monkeypatch.setattr(bf, "AWTRIX_ICON_PATH", str(gif))
    monkeypatch.setattr(bf, "_awtrix_icon", {})
    monkeypatch.setattr(bf, "_awtrix_icon_ok", set())
    sent = []

    class Res:
        status_code = 200
        def raise_for_status(self): pass
        def json(self): return {"files": []}

    def upload_fails(*a, **k):
        raise requests.ConnectionError("upload failed")

    monkeypatch.setattr(bf.requests, "get", lambda *a, **k: Res())
    monkeypatch.setattr(bf.requests, "post", upload_fails)
    monkeypatch.setattr(bf.requests, "put", lambda url, json, timeout: sent.append(json) or Res())
    bf.ensure_awtrix_icon()
    bf.push_awtrix("10.0.0.1", FRAME)
    assert "icon" not in sent[-1]

    monkeypatch.setattr(bf.requests, "post", lambda *a, **k: Res())
    bf.ensure_awtrix_icon()
    bf.push_awtrix("10.0.0.1", FRAME)
    assert sent[-1]["icon"] == bf.awtrix_icon_name()


def test_lta_request_never_follows_a_redirect_with_the_key(monkeypatch):
    calls = []

    class Redirect:
        status_code = 302
        is_redirect = True

    def get(url, **kw):
        calls.append(kw)
        return Redirect()

    monkeypatch.setattr(bf.API, "get", get)
    with pytest.raises(bf.FetchError, match="redirect"):
        bf.fetch_lta_etas("64409", "secret-key")
    assert calls[0]["allow_redirects"] is False


# ---- icon re-check after startup --------------------------------------------

class IconClock:
    """A fake TC001: its /ICONS files, whether it's reachable, and the pushes it got."""

    def __init__(self):
        self.up, self.files_ok, self.icons, self.pushes, self.now = True, True, set(), [], 1000.0

    def _answer(self, body=None):
        if not self.up:
            raise requests.ConnectTimeout("off")
        res = requests.Response()
        res.status_code = 200
        res.json = lambda: body
        return res

    def get(self, url, **kw):
        if not self.files_ok:
            raise requests.ConnectionError("files API down")
        return self._answer({"files": [{"name": n} for n in self.icons]})

    def post(self, url, files, **kw):
        res = self._answer()
        self.icons.add(files["file"][0])
        return res

    def put(self, url, json, **kw):
        res = self._answer()
        self.pushes.append(json)
        return res


@pytest.fixture
def tc001(monkeypatch, tmp_path, no_threads):
    clock = IconClock()
    gif = tmp_path / "i.gif"
    gif.write_bytes(b"GIF89a")
    monkeypatch.setattr(bf, "AWTRIX_ICON_PATH", str(gif))
    monkeypatch.setattr(bf, "_awtrix_icon", {})
    monkeypatch.setattr(bf, "_awtrix_icon_ok", set())
    monkeypatch.setattr(bf, "_awtrix_icon_due", {})
    monkeypatch.setattr(bf.time, "monotonic", lambda: clock.now)
    for verb in ("get", "post", "put"):
        monkeypatch.setattr(bf.requests, verb, getattr(clock, verb))
    bf.configure({"CLOCKS": "10.0.0.1=awtrix"})
    return clock


def test_a_clock_offline_at_startup_gets_the_icon_when_it_comes_back(tc001):
    tc001.up = False
    bf.ensure_awtrix_icon()
    assert bf.push_all(FRAME) == 0
    tc001.up = True
    assert bf.push_all(FRAME) == 1  # text only, then the icon is uploaded
    assert bf.push_all(FRAME) == 1
    assert ["icon" in p for p in tc001.pushes] == [False, True]


def test_a_reset_clock_gets_the_icon_again_within_the_hour(tc001):
    bf.ensure_awtrix_icon()
    tc001.icons.clear()
    bf.push_all(FRAME)
    assert not tc001.icons  # not checked on every push
    tc001.now += bf.ICON_RECHECK_SECONDS
    bf.push_all(FRAME)
    assert tc001.icons


def test_a_failed_icon_check_drops_the_icon_and_is_retried(tc001):
    bf.ensure_awtrix_icon()
    tc001.files_ok = False
    tc001.now += bf.ICON_RECHECK_SECONDS
    assert bf.push_all(FRAME) == 1
    bf.push_all(FRAME)
    assert "icon" not in tc001.pushes[-1]
    tc001.files_ok = True
    tc001.now += bf.ICON_RETRY_SECONDS
    bf.push_all(FRAME)
    bf.push_all(FRAME)
    assert "icon" in tc001.pushes[-1]


@pytest.mark.parametrize("files", [None, 5, [{"name": ["x"]}]])
def test_an_odd_files_answer_means_text_only_not_a_crash(tc001, monkeypatch, files):
    monkeypatch.setattr(bf.requests, "get", lambda url, **kw: tc001._answer({"files": files}))
    bf.ensure_awtrix_icon()  # runs at startup, outside the poll loop's catch-all
    assert bf.push_all(FRAME) == 1
    assert "icon" not in tc001.pushes[-1]


def test_a_gif_replaced_while_running_is_not_uploaded_under_the_old_name(tc001, monkeypatch):
    bf.ensure_awtrix_icon()
    with open(bf.AWTRIX_ICON_PATH, "wb") as f:
        f.write(b"GIF89a-new")
    tc001.icons.clear()
    sent = []
    monkeypatch.setattr(bf.requests, "post", lambda url, files, **kw: sent.append(files["file"]) or tc001._answer())
    bf.ensure_awtrix_icon()
    assert sent[0][:2] == (f"{bf.awtrix_icon_name()}.gif", b"GIF89a")


def test_background_jobs_do_not_block_or_pile_up():
    release, ran = threading.Event(), []

    def job():
        ran.append(1)
        release.wait(5)

    before = set(threading.enumerate())
    bf.in_background("t", job)  # returns while the job is stuck
    bf.in_background("t", job)  # skipped
    workers = set(threading.enumerate()) - before
    assert len(workers) == 1
    release.set()
    for w in workers:
        w.join(5)
    assert ran == [1] and "t" not in bf._background_jobs


# ---- Retry-After -------------------------------------------------------------

def test_a_long_retry_after_does_not_delay_the_call():
    hits = []

    class Busy(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(1)
            self.send_response(429)
            self.send_header("Retry-After", "5")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a): pass

    server = HTTPServer(("127.0.0.1", 0), Busy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    session = bf._make_api_session()
    session.trust_env = False  # no proxy for localhost
    session.mount("http://", session.get_adapter("https://"))  # the same retry policy over plain HTTP
    try:
        start = time.monotonic()
        res = session.get(f"http://127.0.0.1:{server.server_port}/", timeout=2)
        elapsed = time.monotonic() - start
    finally:
        session.close()
        server.shutdown()
        server.server_close()
    assert res.status_code == 429 and len(hits) == 2  # still retried once
    assert elapsed < 3


# ---- healthcheck ---------------------------------------------------------------

PING_URL = "https://hc.example/secret-id"


def _poll_cycles(monkeypatch, n):
    """Run n cycles of the poll loop; returns the URLs pinged."""
    pings, sleeps = [], []

    class Stop(Exception):
        pass

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == n:
            raise Stop

    def get(url, **kw):
        pings.append((url, kw))
        res = requests.Response()
        res.status_code = 200
        return res

    monkeypatch.setattr(bf, "in_background", lambda key, fn, *args: fn(*args))
    monkeypatch.setattr(bf.time, "sleep", sleep)
    monkeypatch.setattr(bf.requests, "get", get)
    with pytest.raises(Stop):
        bf.poll_forever()
    return pings


def test_healthcheck_pinged_only_after_good_cycles(monkeypatch, clocks):
    bf.configure({**BASE_ENV, "AccountKey": "secret-key", "HEALTHCHECK_URL": PING_URL})
    monkeypatch.setattr(bf, "fetch_etas", lambda code: (({"102": [180]}, set()), "lta"))
    assert _poll_cycles(monkeypatch, 2) == [(PING_URL, {"timeout": bf.HEALTHCHECK_TIMEOUT})] * 2  # no key, no stop
    monkeypatch.setattr(bf, "fetch_etas", _fail)
    assert _poll_cycles(monkeypatch, 2) == []


def test_healthcheck_is_off_by_default(monkeypatch, clocks):
    monkeypatch.setattr(bf, "fetch_etas", lambda code: (({"102": [180]}, set()), "lta"))
    assert _poll_cycles(monkeypatch, 1) == []


def test_healthcheck_keeps_pinging_in_quiet_hours(monkeypatch, clocks):
    bf.configure({**BASE_ENV, "HEALTHCHECK_URL": PING_URL, "QUIET_HOURS": "01:00-05:00"})
    monkeypatch.setattr(bf, "in_quiet_hours", lambda window, now: True)
    monkeypatch.setattr(bf, "fetch_etas", None)  # any fetch would blow up
    assert len(_poll_cycles(monkeypatch, 2)) == 2


def test_once_pings_after_a_good_run_only(monkeypatch, clocks):
    bf.configure({**BASE_ENV, "HEALTHCHECK_URL": PING_URL})
    monkeypatch.setattr(bf, "configure", lambda: None)
    monkeypatch.setattr(bf, "ensure_awtrix_icon", lambda: None)
    pings = []
    monkeypatch.setattr(bf, "ping_healthcheck", lambda: pings.append(1))
    monkeypatch.setattr(bf, "fetch_etas", lambda code: (({"102": [180]}, set()), "lta"))
    bf.main(["--dry-run"])
    assert pings == []
    bf.main(["--once"])
    assert pings == [1]
    monkeypatch.setattr(bf, "fetch_etas", _fail)
    bf.main(["--once"])
    assert pings == [1]


def test_healthcheck_url_is_validated_and_never_printed(monkeypatch, capsys):
    for bad in ("hc.example/secret-id", "ftp://hc.example/secret-id", "https://", "http://[secret-id"):
        with pytest.raises(SystemExit) as e:
            bf.load_config({**BASE_ENV, "HEALTHCHECK_URL": bad})
        assert "secret-id" not in str(e.value)
    bf.configure({**BASE_ENV, "HEALTHCHECK_URL": PING_URL})
    assert "HEALTHCHECK_URL = set" in bf.describe_config()
    assert "secret-id" not in bf.describe_config()

    def down(url, **kw):
        raise requests.ConnectionError(f"can't reach {url}")

    monkeypatch.setattr(bf.requests, "get", down)
    bf.ping_healthcheck()  # must not raise
    err = capsys.readouterr().err
    assert "healthcheck ping failed" in err and "secret-id" not in err
