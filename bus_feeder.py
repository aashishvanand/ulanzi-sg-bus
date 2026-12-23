#!/usr/bin/env python3
"""Push next-bus arrival times for two SG bus services to two Ulanzi clocks.

Data source: LTA DataMall's Bus Arrival API v3 (the source LTA operators'
apps, including SMRT's, ultimately pull from), called directly with an
AccountKey from .env. Falls back automatically to arrivelah2.busrouter.sg
(a free, no-key proxy in front of the same API) if the direct call fails
for any reason, including a malformed response, unless ARRIVELAH_FALLBACK=off.

Target clocks come from CLOCKS in .env as comma-separated ip=kind pairs, e.g.
CLOCKS=192.168.1.30=awtrix,192.168.1.31=awtrix_tc002. Each kind needs its own
push format:
  - awtrix       -> AWTRIX NG on a 32x8 clock (TC001): PUT /api/v1/apps/pushed/<name>,
                    DELETE /api/v1/apps/<name> to clear
  - awtrix_tc002 -> AWTRIX NG on a 52x16 Ulanzi TC002: same API, sent as a
                    full-panel `layout` (icon box + one text box per service)
  - ulanzi_tc002 -> TC002 on stock Ulanzi firmware (experimental, no longer
                    tested on a live clock): POST /api/custom?name=<name>,
                    {} body to clear
See README.md.
"""
import argparse
import base64
import hashlib
import math
import os
import re
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from datetime import time as dtime
from urllib.parse import quote, urlsplit

import requests
from dotenv import load_dotenv
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

KINDS = ("awtrix", "awtrix_tc002", "ulanzi_tc002")

LTA_BUS_ARRIVAL_URL = "https://datamall2.mytransport.sg/ltaodataservice/v3/BusArrival"
ARRIVELAH_URL = "https://arrivelah2.busrouter.sg/"
API_TIMEOUT = 8  # seconds, LTA / arrivelah
CLOCK_TIMEOUT = 3  # seconds, clocks are on the LAN
HEALTHCHECK_TIMEOUT = 5  # seconds
ICON_RECHECK_SECONDS = 3600  # a reset clock loses its /ICONS folder
ICON_RETRY_SECONDS = 300  # after a failed icon check

ICONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons")
# Generated from icon.jpeg (the Singapore Public Transport symbol) via
# generate_transport_icon.py. Neither the source image nor these two
# generated files are committed to git (trademarked/non-free mark, see
# README.md). Regenerate locally from your own copy of icon.jpeg if missing.
AWTRIX_ICON_PATH = os.path.join(ICONS_DIR, "transport_icon_8.gif")
# AWTRIX NG caches a loaded icon's bitmap in memory keyed by its name, so a
# file replaced under the same name keeps showing the old picture. The name is
# therefore derived from the GIF's content: a regenerated icon gets a new name
# and loads fresh, with no manual renaming.
TC002_ICON_PATH = os.path.join(ICONS_DIR, "transport_icon_16.gif")

_BUS_STOP_RE = re.compile(r"^\d{5}$")
_SERVICE_RE = re.compile(r"^[A-Za-z0-9]{1,6}$")
_APP_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9.-]+(:\d{1,5})?$")
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

TC002_KINDS = ("awtrix_tc002", "ulanzi_tc002")
TC002_MAX_SERVICES = 2  # the 16-px-high panel has two text lines

# Failure handling (see next_frame): how many failed fetches show the last good
# times in the stale color before the clocks show "<service> ?", and how many
# consecutive empty answers it takes to treat the stop as having no service and
# clear the clocks.
STALE_AFTER_FAILURES = 2
CLEAR_AFTER_EMPTY = 2

# The keep path (one empty answer) sends nothing, so an app must outlive two poll
# intervals plus a slow cycle: both APIs timing out with their retry, then a push.
LIFETIME_MARGIN_SECONDS = 40

# ETA display: "ARR" at ARRIVING_SECONDS or less, otherwise whole minutes
# rounded UP, so the display never understates the wait (it only ages, i.e.
# overstates it, between polls). Up to ARRIVALS_SHOWN arrivals per service.
ARRIVING_SECONDS = 60
ARRIVALS_SHOWN = 2

# Line colors (#RRGGBB) for each display state. The TC001 shows one color for
# its whole scrolling text, so it gets the "worst" state (see frame_color).
COLOR_FRESH = "#FFFFFF"     # live times
COLOR_SOONEST = "#00C853"   # the service that comes first (rows never reorder)
COLOR_NO_DATA = "#9E9E9E"   # that service has no prediction: "102 --"
COLOR_STALE = "#FFB300"     # last good times, the latest fetch failed
COLOR_FAILED = "#FF1744"    # fetches keep failing: "102 ?"

# Populated by configure() from the environment (.env) in main().
CONFIG = {}
CLOCKS = {}


class FetchError(Exception):
    """An arrivals source answered, but with something we can't trust."""


def log(msg):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def warn(msg):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} [warn] {msg}", file=sys.stderr, flush=True)


_background_jobs = set()


def in_background(key, fn, *args):
    """Run fn(*args) on its own thread, so a slow clock or monitor can't hold up
    the next poll. Skipped while the previous job with the same key still runs."""
    if key in _background_jobs:
        return
    _background_jobs.add(key)

    def run():
        try:
            fn(*args)
        finally:
            _background_jobs.discard(key)

    threading.Thread(target=run, daemon=True).start()


# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

def parse_clocks(spec):
    """'ip=kind,ip=kind' -> {ip: kind}"""
    clocks = {}
    for part in filter(None, (p.strip() for p in spec.split(","))):
        ip, _, kind = part.partition("=")
        ip, kind = ip.strip(), kind.strip()
        if kind not in KINDS:
            raise SystemExit(f"CLOCKS: unknown kind {kind!r} for {ip!r} (expected one of {', '.join(KINDS)})")
        if not _HOST_RE.match(ip):
            raise SystemExit(f"CLOCKS: {ip!r} is not a host/IP (optionally :port)")
        clocks[ip] = kind
    return clocks


def parse_healthcheck_url(spec):
    """An http(s) URL, or None when unset. The URL is not echoed: it usually holds a secret ID."""
    spec = spec.strip()
    if not spec:
        return None
    try:
        parts = urlsplit(spec)
        ok = parts.scheme in ("http", "https") and parts.hostname
    except ValueError:
        ok = False
    if not ok:
        raise SystemExit("HEALTHCHECK_URL: expected an http(s):// URL")
    return spec


def parse_quiet_hours(spec):
    """'01:00-05:30' -> (time(1, 0), time(5, 30)); '' -> None."""
    spec = spec.strip()
    if not spec:
        return None
    start, sep, end = spec.partition("-")
    m1, m2 = _HHMM_RE.match(start.strip()), _HHMM_RE.match(end.strip())
    if not (sep and m1 and m2):
        raise SystemExit(f"QUIET_HOURS: expected HH:MM-HH:MM, got {spec!r}")
    return dtime(int(m1[1]), int(m1[2])), dtime(int(m2[1]), int(m2[2]))


def in_quiet_hours(window, now):
    if not window:
        return False
    start, end = window
    t = now.time()
    if start <= end:
        return start <= t < end
    return t >= start or t < end  # window crosses midnight


def _int_env(env, name, default):
    raw = env.get(name, "").strip() or str(default)  # an empty NAME= line means the default
    try:
        value = int(raw)
    except ValueError:
        raise SystemExit(f"{name}: expected an integer, got {raw!r}") from None
    if value <= 0:
        raise SystemExit(f"{name}: must be > 0, got {value}")
    return value


def _bool_env(env, name, default):
    raw = env.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "on", "yes"):
        return True
    if raw in ("0", "false", "off", "no"):
        return False
    raise SystemExit(f"{name}: expected on/off, got {raw!r}")


def load_config(env):
    """Build and validate (CONFIG, CLOCKS) from an environment mapping."""
    poll = _int_env(env, "POLL_SECONDS", 30)
    min_lifetime = 2 * poll + LIFETIME_MARGIN_SECONDS
    cfg = {
        "BUS_STOP_CODE": env.get("BUS_STOP_CODE", "64409").strip(),  # Blk 477A Upp Serangoon Rd
        "SERVICES": [s.strip() for s in env.get("SERVICES", "102,136").split(",") if s.strip()],
        "APP_NAME": env.get("APP_NAME", "sgbus").strip(),
        "POLL_SECONDS": poll,
        "AWTRIX_DURATION_MS": _int_env(env, "AWTRIX_DURATION_MS", 8000),
        "TC002_DURATION": _int_env(env, "TC002_DURATION", 10),  # seconds
        # AWTRIX NG removes a pushed app this long after its last push, so the
        # clocks blank instead of showing old times if this host dies.
        "LIFETIME_SECONDS": _int_env(env, "LIFETIME_SECONDS", max(5 * poll, min_lifetime)),
        "QUIET_HOURS": parse_quiet_hours(env.get("QUIET_HOURS", "")),
        "ARRIVELAH_FALLBACK": _bool_env(env, "ARRIVELAH_FALLBACK", True),
        "HEALTHCHECK_URL": parse_healthcheck_url(env.get("HEALTHCHECK_URL", "")),
        "LTA_ACCOUNT_KEY": (env.get("AccountKey") or "").strip() or None,
    }
    if cfg["LIFETIME_SECONDS"] < min_lifetime:
        raise SystemExit(
            f"LIFETIME_SECONDS: must be at least 2 x POLL_SECONDS + {LIFETIME_MARGIN_SECONDS} ({min_lifetime}) so one "
            f"empty answer or slow poll doesn't blank the clocks, got {cfg['LIFETIME_SECONDS']}"
        )
    if not cfg["ARRIVELAH_FALLBACK"] and not cfg["LTA_ACCOUNT_KEY"]:
        raise SystemExit("ARRIVELAH_FALLBACK=off needs an LTA AccountKey in .env (there'd be no data source)")
    if not _BUS_STOP_RE.match(cfg["BUS_STOP_CODE"]):
        raise SystemExit(f"BUS_STOP_CODE: expected 5 digits, got {cfg['BUS_STOP_CODE']!r}")
    if not cfg["SERVICES"]:
        raise SystemExit("SERVICES: set at least one bus service number")
    bad = [s for s in cfg["SERVICES"] if not _SERVICE_RE.match(s)]
    if bad:
        raise SystemExit(f"SERVICES: invalid service number(s) {bad}")
    if not _APP_NAME_RE.match(cfg["APP_NAME"]):
        raise SystemExit(f"APP_NAME: use letters, digits, _ or - only, got {cfg['APP_NAME']!r}")

    clocks = parse_clocks(env.get("CLOCKS", ""))
    if not clocks:
        raise SystemExit("Set CLOCKS in .env, e.g. CLOCKS=192.168.1.30=awtrix,192.168.1.31=awtrix_tc002")
    if len(cfg["SERVICES"]) > TC002_MAX_SERVICES and any(k in TC002_KINDS for k in clocks.values()):
        raise SystemExit(
            f"SERVICES: a TC002 clock shows at most {TC002_MAX_SERVICES} services, got {len(cfg['SERVICES'])}"
        )
    return cfg, clocks


def configure(env=None):
    global CONFIG, CLOCKS
    if env is None:
        load_dotenv()
        env = os.environ
    CONFIG, CLOCKS = load_config(env)


def _app_path():
    return quote(CONFIG["APP_NAME"], safe="")


# --------------------------------------------------------------------------
# icons
# --------------------------------------------------------------------------

_tc002_icon_cache = {}
_awtrix_icon = {}       # {"name": str | None, "data": the GIF's bytes}, read once
_awtrix_icon_ok = set()  # TC001 clocks that have the current icon
_awtrix_icon_due = {}    # TC001 clock -> time.monotonic() from which to check it again


def awtrix_icon_name():
    """`sgpt_<8 hex>` from the TC001 GIF's SHA-256, or None if the file isn't there."""
    if "name" not in _awtrix_icon:
        try:
            with open(AWTRIX_ICON_PATH, "rb") as f:
                _awtrix_icon["data"] = f.read()
            _awtrix_icon["name"] = "sgpt_" + hashlib.sha256(_awtrix_icon["data"]).hexdigest()[:8]
        except OSError as e:
            warn(f"AWTRIX icon unavailable, pushing text only: {e}")
            _awtrix_icon["name"] = None
    return _awtrix_icon["name"]


def tc002_icon_b64():
    """Base64 of the 16x16 TC002 icon, or None if the file isn't there.

    Loaded lazily (only TC002 clocks need it) and cached. A missing file
    just means pushing without an icon, not a crash at startup.
    """
    if "b64" not in _tc002_icon_cache:
        try:
            with open(TC002_ICON_PATH, "rb") as f:
                _tc002_icon_cache["b64"] = base64.b64encode(f.read()).decode()
        except OSError as e:
            warn(f"TC002 icon unavailable, pushing without it: {e}")
            _tc002_icon_cache["b64"] = None
    return _tc002_icon_cache["b64"]


def ensure_awtrix_icon_on(ip):
    """Upload the transport-symbol icon to one TC001 clock if it's missing there.

    Records whether the clock has it: a push to a clock without the icon sends
    text only, instead of naming an icon the clock can't show."""
    name = awtrix_icon_name()
    if not name:
        return
    try:
        r = requests.get(f"http://{ip}/api/v1/files", params={"dir": "/ICONS"}, timeout=CLOCK_TIMEOUT)
        r.raise_for_status()
        names = {f.get("name") for f in r.json().get("files", []) if isinstance(f, dict)}
        if f"{name}.gif" not in names:
            # the bytes the name was made from, even if the file has changed since
            up = requests.post(
                f"http://{ip}/api/v1/files",
                params={"dir": "/ICONS"},
                files={"file": (f"{name}.gif", _awtrix_icon["data"], "image/gif")},
                timeout=10,
            )
            up.raise_for_status()
            log(f"uploaded {name}.gif to AWTRIX clock ({ip})")
        _awtrix_icon_ok.add(ip)
        _awtrix_icon_due[ip] = time.monotonic() + ICON_RECHECK_SECONDS
    except (requests.RequestException, OSError, ValueError, AttributeError, TypeError) as e:
        _awtrix_icon_ok.discard(ip)
        _awtrix_icon_due[ip] = time.monotonic() + ICON_RETRY_SECONDS
        warn(f"could not ensure AWTRIX icon on {ip}, pushing text only: {e}")


def ensure_awtrix_icon():
    """Check the icon on every AWTRIX TC001 clock (push_awtrix re-checks later)."""
    for ip, kind in CLOCKS.items():
        if kind == "awtrix":
            ensure_awtrix_icon_on(ip)


# --------------------------------------------------------------------------
# fetching arrivals
# --------------------------------------------------------------------------

def _make_api_session():
    # One pooled session for the HTTPS APIs. A single quick retry with
    # backoff on connection errors / 429 / 5xx, on top of the
    # LTA -> arrivelah fallback.
    s = requests.Session()
    retry = Retry(
        total=1,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
        raise_on_status=False,
        # A Retry-After header may ask for hours, and API_TIMEOUT doesn't bound
        # that wait: retry on our own backoff instead, the next poll is soon anyway.
        respect_retry_after_header=False,
    )
    s.mount("https://", HTTPAdapter(max_retries=retry))
    return s


API = _make_api_session()


def round_half_up(value):
    """Round half up, as JavaScript's Math.round does (Python's round() rounds
    half to even), so this script and the n8n workflows agree at x.5."""
    return math.floor(value + 0.5)


def seconds_from_ms(duration_ms):
    """arrivelah's duration_ms -> seconds (>= 0), or None.

    Only a finite JSON number is a duration (not a string, bool, Infinity or
    NaN), the same rule as the n8n workflows' Normalize Arrivelah node."""
    if isinstance(duration_ms, bool) or not isinstance(duration_ms, (int, float)):
        return None
    if not math.isfinite(duration_ms):
        return None
    return max(0.0, duration_ms / 1000)


def seconds_until_iso(iso_str, now=None):
    """LTA's EstimatedArrival -> seconds from now (>= 0), or None."""
    if not iso_str or not isinstance(iso_str, str):
        return None
    try:
        arrival = datetime.fromisoformat(iso_str)
    except ValueError:
        return None
    now = now or datetime.now(arrival.tzinfo)
    try:
        return max(0.0, (arrival - now).total_seconds())
    except TypeError:  # naive vs aware mix
        return None


def _is_timetable_only(monitored):
    """LTA's Monitored flag is 0 when the time comes from the timetable, not a
    tracked bus. LTA sends it as a string, arrivelah as a number. A missing or
    unknown value counts as tracked (no marker)."""
    return str(monitored) == "0"


def _arrivals(buses):
    """[(seconds or None, monitored), ...] -> (etas, first_is_timetable_only).

    Valid ETAs only, soonest first: if NextBus is missing, NextBus2 moves up."""
    valid = sorted((b for b in buses if b[0] is not None), key=lambda b: b[0])
    return [eta for eta, _ in valid], bool(valid) and _is_timetable_only(valid[0][1])


def parse_lta(data, now=None):
    """LTA BusArrival v3 JSON -> ({service_no: [seconds, ...] soonest first},
    {service_no, ...} whose next bus is timetable-only)."""
    services = data.get("Services") if isinstance(data, dict) else None
    if not isinstance(services, list):
        raise FetchError("LTA response has no Services list")
    etas_by_no, timetable = {}, set()
    for svc in services:
        if not isinstance(svc, dict) or not svc.get("ServiceNo"):
            continue
        no = str(svc["ServiceNo"])
        buses = [b for b in (svc.get(k) for k in ("NextBus", "NextBus2", "NextBus3")) if isinstance(b, dict)]
        etas_by_no[no], estimated = _arrivals(
            [(seconds_until_iso(b.get("EstimatedArrival"), now), b.get("Monitored")) for b in buses])
        timetable.discard(no)  # a repeated service: the last row wins, as for its times
        if estimated:
            timetable.add(no)
    return etas_by_no, timetable


def parse_arrivelah(data):
    """arrivelah2 JSON -> the same pair as parse_lta."""
    services = data.get("services") if isinstance(data, dict) else None
    if not isinstance(services, list):
        raise FetchError("arrivelah response has no services list")
    etas_by_no, timetable = {}, set()
    for svc in services:
        if not isinstance(svc, dict) or not svc.get("no"):
            continue
        no = str(svc["no"])
        buses = [b for b in (svc.get(k) for k in ("next", "next2", "next3")) if isinstance(b, dict)]
        etas_by_no[no], estimated = _arrivals(
            [(seconds_from_ms(b.get("duration_ms")), b.get("monitored")) for b in buses])
        timetable.discard(no)  # a repeated service: the last row wins, as for its times
        if estimated:
            timetable.add(no)
    return etas_by_no, timetable


def fetch_lta_etas(bus_stop_code, account_key):
    r = API.get(
        LTA_BUS_ARRIVAL_URL,
        params={"BusStopCode": bus_stop_code},
        headers={"AccountKey": account_key, "accept": "application/json"},
        timeout=API_TIMEOUT,
        # requests strips only Authorization on a cross-host redirect, not a custom
        # AccountKey header, so a redirect must not be followed with the key.
        allow_redirects=False,
    )
    if r.is_redirect:
        raise FetchError(f"LTA answered with a redirect (HTTP {r.status_code}); not following it with the key")
    r.raise_for_status()
    return parse_lta(r.json())


def fetch_arrivelah_etas(bus_stop_code):
    r = API.get(ARRIVELAH_URL, params={"id": bus_stop_code}, timeout=API_TIMEOUT)
    r.raise_for_status()
    return parse_arrivelah(r.json())


def fetch_etas(bus_stop_code):
    """-> (({service_no: [seconds, ...]}, timetable-only services), source). Raises on failure."""
    if CONFIG["LTA_ACCOUNT_KEY"]:
        try:
            return fetch_lta_etas(bus_stop_code, CONFIG["LTA_ACCOUNT_KEY"]), "lta"
        except (requests.RequestException, FetchError) as e:
            if not CONFIG["ARRIVELAH_FALLBACK"]:
                raise FetchError(f"LTA DataMall fetch failed ({e}); arrivelah fallback is off") from e
            warn(f"LTA DataMall fetch failed ({e}), falling back to arrivelah")
    return fetch_arrivelah_etas(bus_stop_code), "arrivelah"


# --------------------------------------------------------------------------
# frames: what the clocks show
# --------------------------------------------------------------------------
#
# A frame is {"lines": [str, ...], "colors": ["#RRGGBB", ...], "color": "#RRGGBB"}:
# one line and color per service, in SERVICES order (rows never reorder), and
# one color for the TC001's single scrolling line.

def eta_text(seconds):
    """ "ARR" at ARRIVING_SECONDS or less, else whole minutes rounded up."""
    secs = round_half_up(seconds)
    if secs <= ARRIVING_SECONDS:
        return "ARR"
    return str(math.ceil(secs / 60))


def service_label(service_no, etas, timetable=False):
    """'102 4/12' (next two), '102 4M' (only one), '102 ARR', '102 --' (none).

    With timetable=True (the next bus isn't tracked live) "~" takes the place
    of the space, '102~4/12': the line stays as wide, so it still fits a TC002."""
    shown = [eta_text(s) for s in (etas or [])[:ARRIVALS_SHOWN]]
    if not shown:
        return f"{service_no} --"
    sep = "~" if timetable else " "
    if len(shown) == 1 and shown[0] != "ARR":
        return f"{service_no}{sep}{shown[0]}M"
    return f"{service_no}{sep}{'/'.join(shown)}"


def frame_color(colors):
    """The TC001's one color: the most important state among the lines."""
    for c in (COLOR_FAILED, COLOR_STALE, COLOR_SOONEST):
        if c in colors:
            return c
    return COLOR_NO_DATA if colors and all(c == COLOR_NO_DATA for c in colors) else COLOR_FRESH


def build_frame(etas_by_no, timetable=frozenset()):
    services = CONFIG["SERVICES"]
    firsts = {no: etas_by_no[no][0] for no in services if etas_by_no.get(no)}
    soonest = min(firsts, key=lambda no: firsts[no]) if firsts else None  # ties: first in SERVICES
    lines, colors = [], []
    for no in services:
        lines.append(service_label(no, etas_by_no.get(no), no in timetable))
        if no not in firsts:
            colors.append(COLOR_NO_DATA)
        elif no == soonest and len(services) > 1:
            colors.append(COLOR_SOONEST)
        else:
            colors.append(COLOR_FRESH)
    return {"lines": lines, "colors": colors, "color": frame_color(colors)}


def stale_frame(last):
    """The last good times, all in the stale color (one failed fetch)."""
    colors = [COLOR_STALE] * len(last["lines"])
    return {"lines": list(last["lines"]), "colors": colors, "color": COLOR_STALE}


def failed_frame():
    """Fetches keep failing: the service numbers with "?", so old times never look live."""
    lines = [f"{no} ?" for no in CONFIG["SERVICES"]]
    colors = [COLOR_FAILED] * len(lines)
    return {"lines": lines, "colors": colors, "color": COLOR_FAILED}


# --------------------------------------------------------------------------
# pushing
# --------------------------------------------------------------------------

def awtrix_payload(ip, frame):
    payload = {
        "text": "  ".join(frame["lines"]),
        "textColor": frame["color"],
        "durationMs": CONFIG["AWTRIX_DURATION_MS"],
        "lifetimeMs": CONFIG["LIFETIME_SECONDS"] * 1000,
        "textCase": "asTyped",
    }
    if ip in _awtrix_icon_ok and awtrix_icon_name():
        payload["icon"] = awtrix_icon_name()
    return payload


def push_awtrix(ip, frame):
    url = f"http://{ip}/api/v1/apps/pushed/{_app_path()}"
    try:
        r = requests.put(url, json=awtrix_payload(ip, frame), timeout=CLOCK_TIMEOUT)
        r.raise_for_status()
    except requests.RequestException:
        _awtrix_icon_due[ip] = 0  # it may come back reset: check the icon once a push works again
        raise
    if time.monotonic() >= _awtrix_icon_due.get(ip, math.inf):
        in_background(f"icon {ip}", ensure_awtrix_icon_on, ip)  # later pushes name the icon if this works


def clear_awtrix(ip):
    url = f"http://{ip}/api/v1/apps/{_app_path()}"
    r = requests.delete(url, timeout=CLOCK_TIMEOUT)
    if r.status_code == 404:  # app not there -> already cleared
        return
    r.raise_for_status()


def tc002_regions(frame, icon_b64):
    # The 52x16 panel would draw a plain text/icon payload at double size on a
    # 26x8 grid, so send a layout: icon in the left 16x16 box, one line per
    # service to its right. A line too long for its box scrolls through it.
    # Without an icon the text gets the full panel width.
    regions = []
    x, width = 0, 52
    if icon_b64:
        regions.append({"id": "icon", "box": [0, 0, 16, 16], "icon": f"data:image/gif;base64,{icon_b64}"})
        x, width = 18, 34
    for i, (line, color) in enumerate(zip(frame["lines"][:2], frame["colors"][:2], strict=True)):
        regions.append({"id": f"line{i + 1}", "box": [x, 8 * i, width, 8], "text": line, "color": color, "align": "start"})
    return regions


def push_awtrix_tc002(ip, frame):
    url = f"http://{ip}/api/v1/apps/pushed/{_app_path()}"
    payload = {
        "durationMs": CONFIG["TC002_DURATION"] * 1000,
        "lifetimeMs": CONFIG["LIFETIME_SECONDS"] * 1000,
        "layout": {"version": 1, "regions": tc002_regions(frame, tc002_icon_b64())},
    }
    r = requests.put(url, json=payload, timeout=CLOCK_TIMEOUT)
    r.raise_for_status()


def push_ulanzi_tc002(ip, frame):
    # Experimental: no longer tested on a live clock. The stock firmware has no
    # lifetime/TTL, so a dead host leaves the last push on screen.
    url = f"http://{ip}/api/custom"
    icon = tc002_icon_b64()
    # icon fills the leftmost 16px column (full panel height); text starts after it
    x = 18 if icon else 1
    text = [
        {"content": line, "fontHeight": 5, "x": x, "y": 1 + 8 * i, "color": color}
        for i, (line, color) in enumerate(zip(frame["lines"][:2], frame["colors"][:2], strict=True))
    ]
    payload = {"duration": CONFIG["TC002_DURATION"], "text": text}
    if icon:
        payload["image"] = [{"data": f"data:image/gif;base64,{icon}", "position": [0, 0]}]
    r = requests.post(url, params={"name": CONFIG["APP_NAME"]}, json=payload, timeout=CLOCK_TIMEOUT)
    r.raise_for_status()


def clear_ulanzi_tc002(ip):
    url = f"http://{ip}/api/custom"
    r = requests.post(url, params={"name": CONFIG["APP_NAME"]}, json={}, timeout=CLOCK_TIMEOUT)
    r.raise_for_status()


PUSHERS = {"awtrix": push_awtrix, "awtrix_tc002": push_awtrix_tc002, "ulanzi_tc002": push_ulanzi_tc002}
CLEARERS = {"awtrix": clear_awtrix, "awtrix_tc002": clear_awtrix, "ulanzi_tc002": clear_ulanzi_tc002}


def _on_all_clocks(verb, handlers, *args):
    """Run handlers[kind](ip, *args) for every clock in parallel.

    Returns the number of clocks that succeeded; a slow or dead clock costs
    at most CLOCK_TIMEOUT and never blocks the others.
    """
    def one(item):
        ip, kind = item
        try:
            handlers[kind](ip, *args)
            return True
        except Exception as e:  # noqa: BLE001 - one bad clock must not stop the rest
            warn(f"{verb} on {ip} ({kind}) failed: {e}")
            return False

    if not CLOCKS:
        return 0
    with ThreadPoolExecutor(max_workers=len(CLOCKS)) as pool:
        return sum(pool.map(one, CLOCKS.items()))


def push_all(frame):
    return _on_all_clocks("push", PUSHERS, frame)


def clear_all():
    return _on_all_clocks("clear", CLEARERS)


# --------------------------------------------------------------------------
# preview: the clock layouts as text, no clock contacted
# --------------------------------------------------------------------------

# 3x5 pixel font close to the clocks' own small font (approximate: the
# firmware's glyphs and spacing differ slightly). 15 bits per glyph, row-major.
_FONT = {
    "0": "111101101101111", "1": "010110010010111", "2": "111001111100111", "3": "111001111001111",
    "4": "101101111001001", "5": "111100111001111", "6": "111100111101111", "7": "111001001010010",
    "8": "111101111101111", "9": "111101111001111", "A": "010101111101101", "B": "110101110101110",
    "C": "011100100100011", "D": "110101101101110", "E": "111100110100111", "F": "111100110100100",
    "G": "011100101101011", "H": "101101111101101", "I": "111010010010111", "J": "001001001101010",
    "K": "101101110101101", "L": "100100100100111", "M": "101111111101101", "N": "110101101101101",
    "O": "010101101101010", "P": "110101110100100", "Q": "010101101110011", "R": "110101110101101",
    "S": "011100010001110", "T": "111010010010010", "U": "101101101101111", "V": "101101101101010",
    "W": "101101111111101", "X": "101101010101101", "Y": "101101010010010", "Z": "111001010100111",
    " ": "000000000000000", "-": "000000111000000", "/": "001001010100100", "?": "111001010000010",
    "~": "000011110000000",
}
_UNKNOWN_GLYPH = "111111111111111"


def text_pixels(text):
    """-> 8 rows of booleans: the text in the 3x5 font, 1 px apart, from row 1."""
    rows = [[] for _ in range(8)]
    for i, ch in enumerate(text.upper()):
        bits = _FONT.get(ch, _UNKNOWN_GLYPH)
        for y in range(8):
            if i:
                rows[y].append(False)
            rows[y].extend(bits[(y - 1) * 3 + x] == "1" if 1 <= y <= 5 else False for x in range(3))
    return rows


def _paint(canvas, x0, y0, width, rows, color):
    """Draw rows (clipped to width) at x0, y0. Returns True if they didn't fit."""
    for y, row in enumerate(rows):
        for x, on in enumerate(row[:width]):
            if on:
                canvas[y0 + y][x0 + x] = color
    return bool(rows and len(rows[0]) > width)


def _ansi(color, text):
    r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    return f"\x1b[38;2;{r};{g};{b}m{text}\x1b[0m"


def render_canvas(canvas, ansi=False):
    out = []
    for row in canvas:
        cells = []
        for px in row:
            if px is None:
                cells.append(".")
            elif px == "icon":
                cells.append("+")
            else:
                cells.append(_ansi(px, "#") if ansi else "#")
        out.append("|" + "".join(cells) + "|")
    border = "+" + "-" * len(canvas[0]) + "+"
    return "\n".join([border, *out, border])


def preview_tc001(frame, icon=True):
    # 32x8; an 8x8 icon on the left with the text from x 9. Longer text scrolls.
    canvas = [[None] * 32 for _ in range(8)]
    x = 0
    if icon:
        for row in canvas:
            row[:8] = ["icon"] * 8
        x = 9
    text = "  ".join(frame["lines"])
    scrolls = _paint(canvas, x, 0, 32 - x, text_pixels(text), frame["color"])
    return canvas, scrolls


def preview_tc002(frame, icon=True):
    # 52x16; the 16x16 icon box, then one 8-px line per service from x 18.
    canvas = [[None] * 52 for _ in range(16)]
    x, width = 0, 52
    if icon:
        for row in canvas:
            row[:16] = ["icon"] * 16
        x, width = 18, 34
    scrolls = False
    for i, (line, color) in enumerate(zip(frame["lines"][:2], frame["colors"][:2], strict=True)):
        scrolls |= _paint(canvas, x, 8 * i, width, text_pixels(line), color)
    return canvas, scrolls


def preview(frame, ansi=False):
    """Both layouts as text art ('+' = icon box), plus which lines would scroll."""
    parts = []
    for name, fn, icon in (
        ("TC001 32x8 (AWTRIX NG)", preview_tc001, bool(awtrix_icon_name())),
        ("TC002 52x16", preview_tc002, bool(tc002_icon_b64())),
    ):
        canvas, scrolls = fn(frame, icon)
        note = " - text too wide, scrolls on the clock" if scrolls else ""
        parts.append(f"{name}{note}\n{render_canvas(canvas, ansi)}")
    legend = ", ".join(f"{t} {c}" for t, c in zip(frame["lines"], frame["colors"], strict=True))
    parts.append(f"lines: {legend}; TC001 color {frame['color']}")
    return "\n\n".join(parts)


# --------------------------------------------------------------------------
# main loop
# --------------------------------------------------------------------------

# Consecutive failed fetches and empty answers across polls, and the last
# frame built from good data (shown in the stale color after one failure).
STATE = {"failures": 0, "empties": 0, "last": None}


def reset_state():
    STATE.update(failures=0, empties=0, last=None)


def next_frame(clear_after=CLEAR_AFTER_EMPTY):
    """Fetch and decide what to show: ("push", frame), ("clear", None) or
    ("keep", None), plus a log note.

    - A failed fetch shows the last good times in the stale color; from the
      STALE_AFTER_FAILURES-th failure in a row, "<service> ?" in red.
    - An answer with no time for any service clears the clocks only after
      clear_after of them in a row (e.g. overnight), so one odd empty response
      doesn't blank the clocks. A failed fetch in between restarts the count.
      Single runs (--once) pass 1: they have no later poll to confirm with.
    """
    try:
        (etas_by_no, timetable), source = fetch_etas(CONFIG["BUS_STOP_CODE"])
    except (requests.RequestException, FetchError) as e:
        STATE["failures"] += 1
        STATE["empties"] = 0
        warn(f"fetch failed ({STATE['failures']} in a row): {e}")
        if STATE["failures"] < STALE_AFTER_FAILURES:
            if STATE["last"] is None:
                return "keep", None, "arrivals unavailable, nothing shown yet"
            return "push", stale_frame(STATE["last"]), "arrivals unavailable - last times as stale"
        return "push", failed_frame(), "arrivals unavailable"
    STATE["failures"] = 0

    if not any(etas_by_no.get(no) for no in CONFIG["SERVICES"]):
        STATE["empties"] += 1
        if STATE["empties"] < clear_after:
            return "keep", None, f"no times for any service (via {source}), {STATE['empties']} in a row - keeping the display"
        STATE["last"] = None
        return "clear", None, f"no scheduled buses (via {source})"
    STATE["empties"] = 0

    frame = build_frame(etas_by_no, timetable)
    STATE["last"] = frame
    return "push", frame, f"via {source}"


def run_once(dry_run=False, clear_after=CLEAR_AFTER_EMPTY):
    """One poll. Returns the frame pushed, None when the clocks were cleared
    or nothing was sent."""
    action, frame, note = next_frame(clear_after)
    if action == "keep":
        log(note)
        return None
    if action == "clear":
        ok = 0 if dry_run else clear_all()
        log(f"{note} - {'would clear' if dry_run else 'cleared'} {ok}/{len(CLOCKS)} clocks")
        return None
    ok = 0 if dry_run else push_all(frame)
    log(f"{note} - {'would push' if dry_run else 'pushed'} to {ok}/{len(CLOCKS)} clocks: {' | '.join(frame['lines'])}")
    return frame


def ping_healthcheck():
    """Tell the uptime monitor (if HEALTHCHECK_URL is set) that this cycle was good.

    A bare GET: no LTA key, no stop code. Failures only log a warning, without
    the URL (requests' messages contain it)."""
    url = CONFIG["HEALTHCHECK_URL"]
    if not url:
        return
    try:
        requests.get(url, timeout=HEALTHCHECK_TIMEOUT).raise_for_status()
    except requests.RequestException as e:
        warn(f"healthcheck ping failed: {type(e).__name__}")


def _raise_keyboard_interrupt(signum, frame):
    raise KeyboardInterrupt


def poll_forever():
    quiet = False
    next_tick = time.monotonic()
    while True:
        if in_quiet_hours(CONFIG["QUIET_HOURS"], datetime.now()):
            if not quiet:
                clear_all()
                reset_state()
                log("quiet hours - clocks cleared, pausing fetches")
                quiet = True
            in_background("healthcheck", ping_healthcheck)  # paused on purpose, not down
        else:
            if quiet:
                log("quiet hours over - resuming")
                quiet = False
            try:
                run_once()
                if not STATE["failures"]:
                    in_background("healthcheck", ping_healthcheck)
            except Exception as e:  # noqa: BLE001 - keep the daemon alive no matter what
                warn(f"unexpected error in poll cycle: {e!r}")

        # Fixed-rate schedule on a monotonic clock: no drift, and if a cycle
        # overruns we skip the missed ticks instead of firing back-to-back.
        next_tick += CONFIG["POLL_SECONDS"]
        now = time.monotonic()
        if next_tick < now:
            next_tick = now
        time.sleep(next_tick - now)


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Push next-bus arrival times to Ulanzi clocks (settings in .env).")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="poll once and exit")
    mode.add_argument("--clear", action="store_true", help="remove the app from every clock and exit")
    mode.add_argument("--check", action="store_true", help="validate .env and print the settings; no network")
    mode.add_argument("--dry-run", action="store_true", help="fetch once and print what would be pushed; clocks untouched")
    mode.add_argument("--preview", action="store_true",
                      help="fetch once and draw both clock layouts in the terminal; clocks untouched")
    return p.parse_args(argv)


def describe_config():
    """The settings with the LTA key and healthcheck URL reduced to set/unset."""
    shown = {k: v for k, v in CONFIG.items() if k not in ("LTA_ACCOUNT_KEY", "HEALTHCHECK_URL")}
    shown["HEALTHCHECK_URL"] = "set" if CONFIG["HEALTHCHECK_URL"] else "not set"
    shown["LTA_ACCOUNT_KEY"] = "set" if CONFIG["LTA_ACCOUNT_KEY"] else "not set (arrivelah only)"
    lines = [f"{k} = {v}" for k, v in shown.items()]
    lines += [f"clock {ip} = {kind}" + (" (experimental)" if kind == "ulanzi_tc002" else "") for ip, kind in CLOCKS.items()]
    return "\n".join(lines)


def main(argv=None):
    args = parse_args(argv)
    configure()
    if args.check:
        print(describe_config())
        print("config OK")
        return
    if args.clear:
        ok = clear_all()
        log(f"cleared {ok}/{len(CLOCKS)} clocks")
        return
    if args.dry_run:
        run_once(dry_run=True, clear_after=1)
        return
    if args.preview:
        action, frame, note = next_frame(clear_after=1)
        if action != "push":
            print(f"{note}: the clocks would {'be cleared' if action == 'clear' else 'keep their display'}")
            return
        print(preview(frame, ansi=sys.stdout.isatty()))
        return
    ensure_awtrix_icon()
    if args.once:
        run_once(clear_after=1)
        if not STATE["failures"]:
            ping_healthcheck()
        return
    # launchd / pm2 stop us with SIGTERM: treat it like Ctrl-C so the
    # clocks get cleared instead of being left showing stale times.
    signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)
    log(
        f"Polling stop {CONFIG['BUS_STOP_CODE']} for services "
        f"{CONFIG['SERVICES']} every {CONFIG['POLL_SECONDS']}s -> {list(CLOCKS)}"
    )
    try:
        poll_forever()
    except KeyboardInterrupt:
        log("stopping, clearing clocks...")
        clear_all()


if __name__ == "__main__":
    main()
