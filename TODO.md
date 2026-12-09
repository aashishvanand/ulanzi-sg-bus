# TODO

What's left from the 2026-11 (DeepSeek) and 2026-12-05 reviews. Everything
that can be done in the repo is done; these need you, the live n8n
instance, the clocks, or upstream firmware.

## Needs you

- [ ] **Network:** confirm the clocks' VLAN (`10.0.20.0/24`) only accepts
      port 80/7001 traffic from the feeder/n8n host (see README "Network").
- [ ] **n8n host:** restrict the editor, keep n8n updated, and enable MFA/SSO
      where available. The host holds the LTA credential and can control
      every clock.
- [ ] **Privacy:** decide whether to genericize the README and the default
      stop (`64409`, Blk 477A Upper Serangoon Rd). It's also in the git
      history, so changing it now only helps going forward.
- [ ] *(optional)* Nothing in this repo uses `SDKAccountKey`, `n8nurl` or
      `n8n` in `.env`. The `add-airline-icons` skill reads its own copies
      from the Ulanzi Feeder repo. `n8nurl`/`n8n` are only used to deploy the
      workflow (2026-11-07 and 2026-12-09). Delete them, or keep them for future deploys.

## Firmware / upstream

- [ ] Propose an on-device countdown from an absolute arrival timestamp to
      AWTRIX NG, with periodic ETA corrections from the host, to reduce
      visible staleness without very frequent polling.
- [ ] Device-side data expiry on the stock Ulanzi TC002 firmware. AWTRIX NG
      pushes now carry `lifetimeMs`, but the stock firmware has no TTL. The
      alternative is to drop the experimental `ulanzi_tc002` path.
- [ ] Report the AWTRIX icon-cache bug upstream: a file replaced under the
      same name keeps showing the old bitmap. Content-hashed names stay as
      the host-side workaround.
- [ ] Verify Wi-Fi reconnect, NTP resynchronization, watchdog behavior, config
      backup, and rollback across firmware upgrades.
