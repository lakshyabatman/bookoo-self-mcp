# brewd

One service on the Pi: it keeps a Bluetooth connection to the Bookoo, records every brew into
SQLite, works out phases (bloom/pours/drawdown, preinfusion, steep/press), scores brews against
recipes, and serves it all to Claude as an MCP connector.

```
Bookoo ──BLE──▶ brewd (Pi: SQLite + MCP on 127.0.0.1:8765) ◀── Tailscale Funnel (HTTPS :443) ◀── Claude
```

## 1. Install on the Pi

```bash
# copy brewd.zip to the Pi (e.g. scp brewd.zip pi@<pi-ip>:~), then:
cd ~ && unzip brewd.zip && cd brewd
bash install.sh
```
This sets up a venv, generates a token in `brewd.env`, installs the `brewd` systemd service
and a nightly DB backup. It ends with `{"ok":true,"scale_connected":...}` and prints your token.

Close the BOOKOO phone app and wake the scale. Within ~15 s:
```bash
journalctl -u brewd -f        # expect: "connecting to BOOKOO_SC_U..." then "connected"
curl -s localhost:8765/health # scale_connected: true
```

## 2. Expose it with Tailscale Funnel

Claude connects from Anthropic's cloud, so the URL must be public HTTPS on port 443.
Funnel does that without opening your router; the token keeps it private.

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up                     # open the printed link, log in
sudo tailscale funnel --bg 8765       # first time: follow the link to enable HTTPS + Funnel
tailscale funnel status               # shows https://<pi-name>.<tailnet>.ts.net
```

Put that hostname (no `https://`) into `brewd.env` and restart:
```bash
nano ~/brewd/brewd.env                # BREWD_PUBLIC_HOST=<pi-name>.tailXXXX.ts.net
sudo systemctl restart brewd
```

Test from your laptop/phone (off the tailnet is fine):
```bash
curl https://<host>/health                                   # {"ok":true,...}
curl -X POST https://<host>/mcp                              # 401 — good, token required
```
Public DNS for a new Funnel name can take up to ~10 min.

## 3. Add to Claude

Claude → Customize → Connectors → **+** → *Add custom connector*
- URL: `https://<host>/mcp`
- Authentication: no OAuth; add a **request header** `Authorization` = `Bearer <your token>`

Then try: *"what's my scale reading?"*

## Daily use (just talk to Claude)

- *"Save a recipe: V60 NEO, 15 g, 250 g water at 94 °C, bloom 50 g at 0:00, pour to 150 g at 0:45,
  to 250 g at 1:15, done by 3:00. Timemore 64S at 7.2, Comp Safe water."*
- *"Arm the V60 recipe with the Kenya Kiambu, grind 7.0"* → brew; it's tagged automatically.
- *"Arm it and start the timer"* → resets, tares and starts the scale for you.
- *"How did that brew go vs the recipe?"* · *"Last shot was 18 g in, sour, 3/5"*
- *"Compare my last 5 Switch brews"* · *"Best-rated washed coffees this month and their grind"*
- *"TDS was 1.38"* → extraction yield, with a verdict · *"What should I change next?"*
- *"Show me my brew wrapped for the year"* (or last month / 3 months) — stale metrics are
  re-derived and broken brews (no curve, empty scale, uncleaned spikes) are left out and named

- *"Quieten the scale"* · *"Stop the scale sleeping while I prep"* (raises auto-off to 30 min)
- *"I knocked the scale at 2:30 — clean that up"* · *"Delete that brew, it was a mistrigger"*

Brewing without arming is fine: the method is auto-detected (espresso / pour-over / AeroPress),
and you can correct it after: *"that was the Switch"*.

Knock the scale or swirl the brewer and the curve gets a spike, which skews the metrics and can
even make the method detect wrong. brewd flags those on save, so Claude can offer to drop them;
nothing changes until you say yes. Raw samples are never deleted — exclusions are recorded, so
cleaning is reversible and re-running detection later still works.

Arming also pushes the dose to the scale, so if you've put it in **ratio mode** it shows the live
ratio without you keying the dose in. The scale's mode itself (weight / flow / ratio) can only be
changed with the button on the scale — there's no Bluetooth command for it.

## Extraction yield

Give Claude a refractometer reading and the log stops guessing:

> *"That V60 read 1.38 TDS"* → `20.2% EY — in the 18-22% sweet spot. At 1.38% TDS it's on target
> for strength.`

    EY% = (beverage mass x TDS%) / dose

The awkward part is the beverage mass, and brewd is explicit about it rather than hiding an
assumption in a number:

| What's on the scale | Beverage mass |
|---|---|
| Espresso (cup on the scale) | the recorded yield — measured, no assumption |
| V60 / Switch / AeroPress (brewer on the scale) | water poured **minus** `dose x LRR`, the water the wet bed keeps (2.0 g/g for a cone, 2.1 immersion, 1.7 pressed) |

So a pour-over EY is an estimate, and it says so in `beverage_basis`. Weigh the cup and tell
Claude (*"the cup came to 228 g"*) and the estimate is replaced by the measurement. An espresso
TDS entered as `1.4` instead of `14` gets flagged rather than silently producing a 3% EY.

Extraction appears on every brew in `get_brew` / `list_brews`, and `brew_stats` adds an
`extraction` block (average EY, which side of the window you sit on, the most textbook shot).

## Dial-in advisor

> *"What should I change on the Kenya?"*

`suggest_dial_in` reads back what's logged for one bean/recipe and ranks what to change, using
the strongest signal available:

1. **measured EY** — under 18% says finer, over 22% says coarser. Needs `tds`.
2. **tasting notes** — sour/thin/lemony vs bitter/drying/astringent, when there's no refractometer.
3. **ratings against grind** — move back toward whatever you actually scored highest.
4. **shot time** — a 19 s espresso is a grind problem whatever it tastes like. Espresso only:
   for a brewer on the scale nothing moves during drawdown, so the recorded drawdown is mostly
   how long until you pressed stop, not how fast the bed ran.

Grind and ratio are kept strictly apart: **grind and time move extraction, ratio moves strength.**
A weak-but-correctly-extracted cup gets a ratio suggestion and an explicit *leave the grind alone*.

It is honest about its own limits. Every suggestion carries the brew ids it came from and a
confidence; `varied` lists what else changed across those brews and `caveat` appears when more
than one thing moved, because then it isn't a controlled comparison; `conflict` appears when the
signals disagree, with the losing one shown; and `to_sharpen_this` says what to start recording.
Grind advice is expressed on your own dial, in the step size you actually use — with the caveat
that it assumes a lower number is finer.

## Housekeeping

Naming an unknown bean, water or piece of gear in *any* tool creates it — that's what makes
*"arm the V60 with the Kenya Kiambu"* work with no setup step, and it also means every typo and
every coffee you never got round to brewing becomes a permanent row. Those rows pile up in
`list_library`, which is exactly the context Claude reads before answering a question.

So brewd sweeps itself once a day (`BREWD_RETENTION_DAYS`, default 15, `0` to disable). After
the window it removes:

- **bare orphan library rows** — a name and nothing else, referenced by no brew and no recipe
- **an expired `armed` slot** — normally cleared when a brew lands; if no brew ever lands it
  would sit there indefinitely. Swept on its own `expires_at`, since that TTL is yours
- **samples or phases whose brew is gone** — they cascade on delete so there should never be
  any; this is the net underneath a row that got through on a connection without
  `foreign_keys = ON`, and the one case with no waiting period

It never sweeps **recipes**, or **library rows carrying detail you typed** (a roaster, a water's
mineral content, notes). A water profile you actually measured is not clutter, and deleting it
on a timer would be a data loss you never asked for — those come back under
`needs_a_decision` so Claude can offer to remove them, and nothing happens until you say yes.
**No brew is ever touched**: everything swept is either unreferenced or already unreachable.

> *"Anything worth tidying up?"* → preview · *"Yes, clear those out"* → applied

`cleanup_storage` defaults to a preview, so Claude shows you the list before anything goes.
On upgrade, rows that predate the new `created_at` column are dated to the day of the upgrade,
not back-dated — a library built up over months gets a full window rather than being swept on
the first run.

## What's on the scale (detection assumes this)

| Method | On the scale | Notes |
|---|---|---|
| Espresso | cup only, tared | time-to-first-drip = first 0.5 g |
| Pour-over / Switch | brewer + server, tared | drawdown end = when you stop the timer |
| AeroPress | AeroPress on server, tared | press shows as extra grams (force) |

Espresso also gets `flow_cv` and `decline_pct`: how much the flow wandered once the ramp was
over, measured on the weight derivative rather than the scale's own (firmware-smoothed) flow
field, with the dead tail after the pump stops trimmed off. A shot can hit 36 s and 38 g and
still have channelled — that's what shows it. Over `flow_cv` 0.25 the brew is marked
`flow_unstable`, so Claude can raise distribution or puck prep rather than just the grind.

## Tools exposed

Scale: `scale_status` · `arm_brew` · `disarm` · `scale_command` · `scale_setting`

Brews: `list_brews` · `get_brew` · `annotate_brew` · `clean_brew` · `delete_brew` · `brew_stats` ·
`suggest_dial_in`

Library: `save_recipe` · `list_recipes` · `delete_recipe` · `save_library_item` (bean/water/gear) ·
`list_library` · `delete_library_item` · `cleanup_storage`

The deletes keep your history: removing a recipe or a bean unlinks it from the brews that used it
rather than taking them with it, and refuses until `force=True` so Claude can tell you what it's
about to touch first. `delete_brew` is the one exception — that really does remove the samples.

## Ops

```bash
sudo systemctl restart brewd       # after editing code/env
journalctl -u brewd -n 100         # logs
~/brewd/.venv/bin/python ~/brewd/brewd.py --reprocess   # re-run phase detection after improving phases.py
                                                       # (needed after an update that bumps DETECTOR_VERSION)
~/brewd/.venv/bin/python ~/brewd/brewd.py --cleanup    # preview the retention sweep
~/brewd/.venv/bin/python ~/brewd/brewd.py --cleanup --apply
sqlite3 ~/brewd/brews.db 'select id, started_at, method, metrics from brews order by id desc limit 5'
```
New columns are added by `db.init()` on startup, so an update needs no manual migration — but
run `--reprocess` after one that bumps `DETECTOR_VERSION`, or old brews keep their old metrics.
Extraction yield is derived on read, so a changed LRR assumption needs no reprocess at all.
The daily retention sweep runs inside the service (one process, nothing to install in crontab);
only the nightly DB backup uses cron.

Backups: `~/brewd/backups/` (nightly, 14 days). The token lives in `~/brewd/brewd.env`.
Rotate it by editing the file, restarting, and updating the header in Claude.
