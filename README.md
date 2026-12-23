# Ulanzi SG Bus — next-bus display

Shows next-arrival times for bus services **102** and **136** at the bus
stop outside **Blk 477A, Upper Serangoon Road** (bus stop code `64409`,
confirmed live — both services appear in that stop's arrival data) on two
Ulanzi pixel clocks: a TC001 (32×8) running AWTRIX NG and a TC002 (52×16)
running either AWTRIX NG or the stock Ulanzi firmware. Change the stop and
services in the config to use it anywhere in Singapore.

## Is there an SMRT app / public API for this?

- **SMRT itself** has an app (**SMRTConnect**) that shows real-time SMRT
  train/bus arrivals, but it's a consumer app with no public API — nothing
  to poll programmatically.
- **The actual public API** is **LTA DataMall**'s Bus Arrival API (v3),
  which covers *all* operators (SBST, SMRT, Go-Ahead, Tower Transit) for
  every bus stop in Singapore — SMRT doesn't run its own separate arrivals
  API.

## Data source

Fetches straight from LTA DataMall — the actual source, not a third-party
mirror:

```
GET https://datamall2.mytransport.sg/ltaodataservice/v3/BusArrival?BusStopCode=<code>
Header: AccountKey: <your key>
```

Confirmed live against stop `64409` (both services 102/SBST and 136/GAS
returned, with per-bus `EstimatedArrival` timestamps). Needs a free
`AccountKey` from [datamall.lta.gov.sg](https://datamall.lta.gov.sg),
stored in `.env` (gitignored) as:

```
AccountKey=xxxxxxxxxxxxxxxxxxxxxx==
```

(The `SDKAccountKey` from the *Extended OBU Library SDK* guide is a
different credential for ERP2.0 on-board-unit telematics — unrelated to
Bus Arrival, not used here.)

**Automatic fallback:** if the direct LTA call fails for any reason (key
revoked, LTA outage, network issue, or a response with no `Services`
list), the script falls back to
**[arrivelah2.busrouter.sg](https://github.com/cheeaun/arrivelah)**, a
free, no-key proxy in front of the same underlying API — no manual
intervention needed, it just logs a warning and keeps the display running
off the mirror until LTA is reachable again. arrivelah never sees your
LTA key, but it does see which stop you query; set `ARRIVELAH_FALLBACK=off`
(feeder) or `ARRIVELAH_FALLBACK` to `false` in the n8n **Config** node to
use LTA only. With the fallback off, an LTA failure goes straight to the
stale/failed states below.

## Supported clocks

Each clock needs its own push format. `bus_feeder.py` takes the kind per clock
in `CLOCKS`; for n8n, import the workflow file that matches your TC002:

| Clock | `CLOCKS` kind | Push API | n8n workflow |
|---|---|---|---|
| TC001 (or any 32×8) on AWTRIX NG | `awtrix` | `PUT /api/v1/apps/pushed/<name>` `{"text", "icon", "durationMs", "textCase"}`, `DELETE /api/v1/apps/<name>` to clear | both |
| TC002 on AWTRIX NG 1.2.2+ (recommended) | `awtrix_tc002` | same API, sent as a full-panel `layout`: icon in `[0,0,16,16]`, one service per line in `[18,0,34,8]` / `[18,8,34,8]` | `n8n_bus_workflow.json` |
| TC002 on the stock Ulanzi firmware (**experimental**) | `ulanzi_tc002` | `POST /api/custom?name=<name>` `{"duration", "text":[...], "image":[...]}`, `POST {}` to clear | `n8n_bus_workflow.ulanzi-firmware.json` |

A TC002 on AWTRIX NG would draw a plain text/icon payload at double size on a
26×8 grid, hence the `layout`.

**The stock-firmware path is experimental.** It is no longer tested against a
live clock (the author's TC002 now runs AWTRIX NG); it is kept because it
worked, and its payload is covered by unit tests only. That firmware also has
no `lifetimeMs`, so if the feeder host dies the last push stays on screen.
Prefer AWTRIX NG on a TC002.

## Usage

```bash
python3 -m venv venv && venv/bin/pip install -r requirements.txt

cp .env.example .env                        # then fill it in
venv/bin/python3 bus_feeder.py --check      # validate .env and print the settings (no network)
venv/bin/python3 bus_feeder.py --dry-run    # fetch once, print what would be pushed, touch no clock
venv/bin/python3 bus_feeder.py --preview    # fetch once, draw both clock layouts in the terminal
venv/bin/python3 bus_feeder.py --once       # single push, then exit
venv/bin/python3 bus_feeder.py              # poll loop (every 30s by default)
venv/bin/python3 bus_feeder.py --clear      # remove the app from every clock
```

Config is validated at startup: a malformed `BUS_STOP_CODE`, `SERVICES`,
`APP_NAME`, `CLOCKS` entry or `QUIET_HOURS` exits with an error saying which
one is wrong. A TC002 (either kind) shows two lines, so more than two
`SERVICES` with a TC002 in `CLOCKS` is an error too.

**When the data goes away** (see **Display format** for the colors):

- If both LTA and arrivelah fail, the clocks show the last good times in
  amber for one poll; from the second failed poll on they show `102 ?` /
  `136 ?` in red until a fetch works again.
- An answer with no time for any service clears the clocks only after two
  such answers in a row (e.g. overnight), so one odd empty response doesn't
  blank them. A failed fetch in between restarts the count. `--once` has no
  later poll to confirm with, so it clears on the first empty answer.
- To be told about it, set `HEALTHCHECK_URL` (feeder: `.env`, n8n: **Config**
  node) to the ping URL of an uptime monitor such as healthchecks.io. It gets
  a plain GET after each cycle that got an answer from LTA or arrivelah, and
  in quiet hours, so the monitor can alert when the pings stop. It says
  nothing about the clocks themselves. The ping carries no LTA key and no stop
  code. Off by default. Anyone with the URL can fake a ping, and in n8n it is
  stored in the workflow, so blank it before sharing an export.
- If the feeder or n8n host itself dies, AWTRIX NG removes the app by itself
  `LIFETIME_SECONDS` after the last push (`lifetimeMs`, default 5 polls =
  2.5 min), so old times never sit on the clock. The stock TC002 firmware
  has no such timer.
- The n8n workflows do the same (the **Stale State** node and **Build
  Lines**, counting with workflow static data, which n8n keeps for active
  production executions only, not for manual test runs).

**Missing icon files** never stop a push:

- TC001 (`awtrix`): if `icons/transport_icon_8.gif` is missing, or its upload
  to the clock failed, the push is text only (no `icon` field).
  The feeder checks the clock again when it comes back after a failed push,
  hourly, and 5 minutes after a failed check, so a clock that was off at
  startup or was reset gets its icon back.
- TC002 (`awtrix_tc002`, `ulanzi_tc002`): if `icons/transport_icon_16.gif` is
  missing, the push has no icon and the text uses the full width.

Config is via environment variables (all optional, shown with defaults):

| Var | Default | Meaning |
|---|---|---|
| `BUS_STOP_CODE` | `64409` | Blk 477A Upp Serangoon Rd |
| `SERVICES` | `102,136` | comma-separated bus service numbers |
| `CLOCKS` | — (required) | comma-separated `ip=kind` pairs, kind `awtrix`, `awtrix_tc002` or `ulanzi_tc002`, e.g. `192.168.1.30=awtrix,192.168.1.31=awtrix_tc002` |
| `APP_NAME` | `sgbus` | app/slot name on every clock |
| `POLL_SECONDS` | `30` | loop interval |
| `AWTRIX_DURATION_MS` | `8000` | how long the AWTRIX NG clock shows the app per cycle |
| `TC002_DURATION` | `10` | same, in seconds, for a TC002 |
| `QUIET_HOURS` | — (off) | e.g. `01:00-05:30` (local time, may cross midnight): clear the clocks once and skip LTA calls inside the window |
| `LIFETIME_SECONDS` | 5 × `POLL_SECONDS` | AWTRIX NG drops the app this long after the last push (at least 2 × `POLL_SECONDS` + 40 s, so one empty answer or slow poll can't blank it) |
| `ARRIVELAH_FALLBACK` | `on` | `off` = LTA only, never query arrivelah (needs `AccountKey`) |
| `HEALTHCHECK_URL` | — (off) | uptime-monitor URL to ping after each good poll |

`AccountKey` and the variables above are read from `.env` (via
`python-dotenv`) — see **Data source** above.

## Keeping it running

Two ways to run this on a schedule:

1. **`bus_feeder.py`'s own poll loop** — under `launchd`, `pm2`, or a
   `tmux`/`screen` session. Log lines are timestamped and flushed
   immediately, so they show up in launchd/pm2 logs. Stopping it with
   SIGTERM (what launchd and pm2 send) or Ctrl-C clears the clocks first.
   A bad response or a dead clock logs a warning and the loop keeps
   going; clocks are pushed in parallel with a 3 s timeout each.

   Example service files are in [`deploy/`](deploy/). Both set
   `TZ=Asia/Singapore`, because `QUIET_HOURS` uses the host's local time: on
   a host or container running in UTC the window would be 8 hours off. Edit
   the paths in the file first, then:

   ```bash
   # macOS (launchd): deploy/com.example.sgbus.plist
   mkdir -p ~/Library/LaunchAgents
   cp deploy/com.example.sgbus.plist ~/Library/LaunchAgents/
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.sgbus.plist

   # Linux (systemd): deploy/sgbus.service
   sudo cp deploy/sgbus.service /etc/systemd/system/
   sudo systemctl daemon-reload && sudo systemctl enable --now sgbus
   ```
2. **n8n** (what the author runs): reimplements the exact same fetch
   → normalize → build-lines → push-to-both-clocks pipeline as JS Code
   nodes, on a **Schedule Trigger (every 30 seconds)**, workflow
   **"SG Bus - Next Arrival (102/136)"**. LTA DataMall is the primary
   fetch node, with the same arrivelah2.busrouter.sg fallback wired in
   via the HTTP node's `onError: continueErrorOutput` branch (also taken
   when LTA answers without a `Services` list), behind the **Arrivelah
   Fallback On?** switch. The LTA node doesn't follow redirects, so the key
   header is never sent to another host.

   **Runs can't overlap.** Every HTTP node has a timeout: 5 s for LTA (no
   retry, the fallback is the retry), 5 s twice with 0.5 s between for
   arrivelah, 3 s per clock, 2 s for the optional healthcheck ping. Every
   request timing out on the longest path costs 23.5 s, the workflow's **execution timeout** is 25 s, and the trigger
   fires every 30 s. `tests/test_n8n_code_nodes.py` checks that budget, so
   raising a timeout in the JSON fails CI. n8n caps the execution timeout at
   `EXECUTIONS_TIMEOUT_MAX` (default 1 h), so 25 s is allowed as-is. After
   import, check **Workflow settings → Timeout Workflow** shows 25 s.
   A failed push or clear (e.g. app already gone, clock off) doesn't fail the run.

   After import:
   - Set `CLOCK_IP` (TC001) and `CLOCK2_IP` (TC002) in the **Config** node,
     and `ARRIVELAH_FALLBACK` to `false` if you want LTA only.
   - The LTA key is **not** stored in the workflow. Create an n8n
     credential of type **Header Auth** with name `AccountKey` and your
     key as the value, then select it on the **Fetch LTA Bus Arrival**
     node (it shows a credential warning until you do). This keeps the
     key out of exports and out of anything that can read the workflow.
   - Leave **Available in MCP** off for this workflow; nothing needs it.

   | File | Contents | Committed to git? |
   |---|---|---|
   | `n8n_bus_workflow.json` | placeholders, TC002 on AWTRIX NG, no icon | yes — safe to publish |
   | `n8n_bus_workflow.ulanzi-firmware.json` | placeholders, TC002 on the stock Ulanzi firmware, no icon | yes — safe to publish |
   | `n8n_bus_workflow.local.json` | your real IPs and inline icon (key lives in the n8n credential) | **no** — gitignored |

   Import `n8n_bus_workflow.local.json` if you want to re-deploy this
   exact workflow with your IPs and icon already filled in; import
   `n8n_bus_workflow.json` if you're starting fresh. Either way, pick
   the Header Auth credential on the LTA node after import. Regenerate
   the `.local.json` any time the public one changes by copying it and
   substituting your clock IPs. For a different polling cadence, change
   the interval on the **Every 30s** node and set `POLL_SECONDS` in the
   **Config** node to the same number: the apps' `lifetimeMs` comes from it.

### Why the clock sometimes reads a couple minutes off from MyTransport

The display shows a **static snapshot from the last push** — it doesn't
count down between refreshes the way a live app does. Right after a push
it's accurate; right before the *next* one, it's stale by up to one full
poll interval, and it's always stale in the same direction (showing
*more* time remaining than actually true, since real time has passed
since the last calculation). At the original 2-minute interval that meant
occasionally seeing "18MIN" on the wall when MyTransport (recalculating
live, in your hand, the instant you look) already said 16. Verified this
wasn't a math or data-source problem first — pulled `arrivelah`'s
[`server.js`](https://github.com/cheeaun/arrivelah/blob/master/server.js)
and confirmed it does a plain `new Date(EstimatedArrival) - now`, no
offset applied — and a fresh direct LTA fetch against stop `64409`
matched the expected minutes exactly at the moment it was fetched.

Fix: dropped the interval to **30 seconds** (LTA's own feed refreshes
every 20s, so this stays well within that), capping worst-case staleness
at half a minute instead of two. Minutes are also rounded **up** (see
**Display format**), so a fresh push never shows less time than the
real wait. It can't be made perfectly live without either polling every
few seconds (unnecessary API load) or the clock firmware supporting an
actual countdown timer (neither AWTRIX NG nor the stock TC002 firmware
do; see [#5](https://github.com/aashishvanand/ulanzi-sg-bus/issues/5) for
the firmware proposal).

## Display format

Two lines (one scrolling line on the TC001), e.g.:
```
102 4/12
136 ARR/9
```

- **Next two buses** per service, in minutes: `4/12`. LTA's `NextBus`,
  `NextBus2` and `NextBus3` (arrivelah's `next`, `next2`, `next3`) are
  sorted, so if `NextBus` is empty the next later bus moves up. With only
  one bus known it's `4M`.
- **Rounding:** `ARR` at 60 s or less (MyTransport's own "Arr" wording),
  otherwise whole minutes **rounded up**: 61 s → `2`, 4 min 10 s → `5`.
  The display then never understates the wait; it only ages between polls.
  (Seconds are rounded half up first, the same in Python and JavaScript.)
- **Rows never reorder**: services stay in `SERVICES` order. The soonest
  one is shown in green instead.
- **`~`** instead of the space (`102~4/12`): the *next* bus isn't tracked
  live, its time is only an estimate from the timetable (`Monitored` is `0`
  in LTA's answer, `monitored` in arrivelah's). It replaces the space so the
  line stays as wide and still fits a TC002. A later bus that is
  timetable-only is not marked until it becomes the next one.
- **`--`**: that service has no prediction right now.

Each state has its own color (the TC001 shows one color for its whole
line: the most important state):

| State | Shows | Color |
|---|---|---|
| fresh | `102 4/12` | white `#FFFFFF` |
| soonest service | `136 ARR/9` | green `#00C853` |
| no prediction for a service | `102 --` | grey `#9E9E9E` |
| stale: the latest fetch failed, last good times | `102 4/12` | amber `#FFB300` |
| failed: two or more fetches in a row failed | `102 ?` | red `#FF1744` |
| no buses at all (twice in a row) | app removed | — |
| host down | app removed after `LIFETIME_SECONDS` (AWTRIX NG) | — |

`bus_feeder.py --preview` fetches once and draws both layouts in the
terminal with an approximation of the clocks' 3×5 font, in color on a
terminal, and says when a line is too wide and would scroll. With the
16 px icon, a TC002 line has 34 px: `102 4/12` (31 px) fits, `102 ARR/12`
scrolls.

**When *both* services have no data (e.g. overnight when neither 102 nor
136 is running), the app is removed from both clocks entirely** rather
than sitting there showing a stale/blank `-- / --`. `bus_feeder.py`
checks this after every fetch (`run_once()`) and calls `clear_all()`
instead of pushing; the n8n workflow does the same via an **"Any Bus
Scheduled?"** IF node between **Build Lines** and the payload builders,
routing to a **Clear Clock (AWTRIX)** / **Clear Clock 2 (TC002)** branch
when neither service has data. It's checked per-cycle, so the app
reappears on its own the moment either service starts running again in
the morning.

## Icon

Both clocks show the Singapore Public Transport symbol next to the
arrival times, generated from a reference photo (`icon.jpeg`) via
`generate_transport_icon.py`:

- **TC001 (AWTRIX NG)**: uploaded once to the device's `/ICONS` folder and
  referenced by ID in every push. The ID is `sgpt_` plus the first 8 hex
  digits of the GIF's SHA-256, so `ensure_awtrix_icon()` uploads it only if
  that exact picture is missing.
- **TC002**: the 16×16 icon travels inline in *every* push, so nothing
  has to be uploaded to that clock: as a `data:image/gif;base64,…` URL in
  the layout's icon box on AWTRIX NG, or in `image[]` on the stock
  firmware. The text starts at `x: 18` to leave room for it.

**Not committed to git**: this mark is trademarked/non-free (see its own
[Wikimedia Commons licensing](https://commons.wikimedia.org/wiki/File:Singapore_Public_Transport_logo.jpg)),
used here only for a personal display. `icon.jpeg`,
`icons/transport_icon_8.gif`, and `icons/transport_icon_16.gif` are all
gitignored. On a fresh clone `bus_feeder.py` pushes text only until you
drop in your own `icon.jpeg` and run the generator, which needs Pillow
(`venv/bin/pip install -r requirements-dev.txt`, then
`venv/bin/python3 generate_transport_icon.py`).
The public n8n templates are text-only too (no icon reference at all,
since there's no safe default to ship).

**Two different generation strategies, one per resolution** — the actual
logo is wide (~1.86:1) and detailed, and it turns out a single
algorithmic downscale doesn't work well at both sizes:

- **16x16** (TC002): crop to the mark's bounding box, fit it into the
  square *preserving aspect ratio* (letterboxed — squishing it to fill
  the square distorts the shape too much at this size), then
  hard-threshold back to exactly two flat colors (letting the quantizer
  pick from LANCZOS's anti-aliased edge tones produced a muddy result).
  This reads as a close match to the real mark.
- **8x8** (AWTRIX): every algorithmic attempt — squish or letterbox —
  reads as an unrecognizable scribble or collapses into a plain cross at
  this resolution; there just isn't enough detail budget for the real
  curves. So it's **hand-authored** instead (`ICON_8_GRID` in
  `generate_transport_icon.py`): a simple zigzag wave motif in the same
  color, chosen over three candidates for legibility rather than literal
  fidelity.

**Device-side icon caching, worth knowing if you ever regenerate one of
these**: replacing the icon *file* on the AWTRIX clock under the same
filename did not refresh what was actually shown on the panel — the
firmware appears to cache the decoded bitmap in memory keyed by the icon
name, independent of on-disk content. The fix each time was a new
icon id (`transport_icon` → `sgpt_mark` → `sgpt_wave`) rather than
re-uploading under the same name. The id is now derived from the file's
content, so a regenerated icon gets a new id by itself. Old icon files stay
in the clock's `/ICONS` folder; delete them there if space matters. The
icon id in your own `n8n_bus_workflow.local.json` is still set by hand.

## Network

The clocks' HTTP APIs (AWTRIX NG and the stock Ulanzi firmware) have no
authentication or TLS: anything that can reach a clock on the network can
overwrite or clear its apps and upload files. Keep the clocks on an
isolated IoT VLAN, and firewall it so only the host running
`bus_feeder.py`/n8n can reach them on port 80 (and 7001 for the stock
firmware).

## Development

```bash
venv/bin/pip install -r requirements-dev.txt
venv/bin/ruff check . --exclude venv
venv/bin/pytest -q
venv/bin/pip-audit -r requirements.txt
```

CI (`.github/workflows/ci.yml`) runs the same checks, checks the n8n templates
are valid JSON, and scans the whole git history with
[Gitleaks](https://github.com/gitleaks/gitleaks) (default rules plus an LTA
AccountKey rule in `.gitleaks.toml`). Actions are pinned to commit SHAs;
Dependabot keeps them and the pip pins current.

Open work is tracked as
[GitHub issues](https://github.com/aashishvanand/ulanzi-sg-bus/issues)
rather than in a `TODO.md`: one issue per item, each closable on its own.
For work done in this repo, branch per issue (e.g.
`privacy/genericize-default-stop` for #3) and put a closing keyword such
as `Closes #3` in the PR description, so merging the PR closes the
issue (a plain `#3` reference links it but does not close it).
