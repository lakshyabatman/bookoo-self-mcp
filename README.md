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
This sets up a venv, generates a token in `brewd.env` and installs the `brewd` systemd service.
It ends with `{"ok":true,"scale_connected":...}` and prints your token.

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

## 4. Cloud backup in Azure DocumentDB (optional)

Each brew is copied to an Azure DocumentDB cluster (MongoDB-compatible) right after it's saved,
and again whenever it's edited, cleaned or deleted. Recipes, beans, waters and gear go to
`brewd.library` (one document each, e.g. `recipe:v60`) whenever one is added or changed. The copy is one document per brew in `brewd.brews`
(row, phases, raw curve), keyed by the brew's start time. An upload is tried once: if the Pi or
Azure is offline it's logged and skipped, and the brew stays in SQLite. Brews saved before you set
this up are not uploaded.

**What you need:** an Azure subscription (the free tier is one cluster per subscription, 32 GB,
no end date), a [free-tier region](https://learn.microsoft.com/azure/documentdb/free-tier) near you,
and the Pi's public IP (`curl -s https://ifconfig.me` on the Pi).

**Create the cluster** at [portal.azure.com](https://portal.azure.com):
1. **Create a resource** → search **Azure DocumentDB** → **Create**.
2. **Cluster tier** → **Configure** → **Free tier** → **Save**.
3. **Basics:** a resource group (e.g. `brewd`), a cluster name, a free-tier region, MongoDB 8.0,
   an admin username and a long random password.
4. **Networking:** **Public access**, then **+ Add firewall rule** with the Pi's IP as start and end.
5. **Review + create** → **Create** (a few minutes).

**Connect brewd:**
1. Cluster → **Connection strings** → copy the URI and put your password in place of `<password>`,
   URL-encoded if it has symbols: `python3 -c 'import sys,urllib.parse;print(urllib.parse.quote_plus(sys.argv[1]))' '<password>'`.
2. Add it to `~/brewd/brewd.env`:
   `BREWD_MONGO_URL=mongodb+srv://<user>:<password>@<cluster>.global.mongocluster.cosmos.azure.com/?tls=true&authMechanism=SCRAM-SHA-256&retrywrites=false&maxIdleTimeMS=120000`
3. Update `~/brewd` to this version the way you installed it (unzip the new `brewd.zip` over it, or
   `git pull`), then run `~/brewd/.venv/bin/pip install -r ~/brewd/requirements.txt` (adds pymongo)
   and `sudo systemctl restart brewd`.

Brew once and check the brew appears in the cluster's **Data Explorer**. If it doesn't,
`journalctl -u brewd | grep "cloud copy"` shows why. A changed home IP shows up as a timeout there:
update the firewall rule. While the cloud is unreachable, uploads are skipped for a minute at a time
rather than retried, and a brew deleted then keeps its cloud copy. `get_brew`/`list_brews` show
`cloud_synced_at` (null = not uploaded or changed since); ask Claude to *"sync my brews to the
cloud"* to upload those, including brews from before this was set up. If a brew is gone from the
Pi, `get_brew` with its id reads the cloud copy instead (marked `source: "cloud"`). A free cluster
pauses after 60 days with no activity.

This replaces the old nightly local backup. On a Pi installed before, remove its cron job once:
`crontab -l | grep -v brews.db | crontab -` (re-running `install.sh` does the same).

## Daily use (just talk to Claude)

- *"Save a recipe: V60 NEO, 15 g, 250 g water at 94 °C, bloom 50 g at 0:00, pour to 150 g at 0:45,
  to 250 g at 1:15, done by 3:00. Timemore 64S at 7.2, Comp Safe water."*
- *"Arm the V60 recipe with the Kenya Kiambu, grind 7.0"* → brew; it's tagged automatically.
- *"Arm it and start the timer"* → resets, tares and starts the scale for you.
- *"How did that brew go vs the recipe?"* · *"Last shot was 18 g in, sour, 3/5"*
- *"Compare my last 5 Switch brews"* · *"Best-rated washed coffees this month and their grind"*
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

## What's on the scale (detection assumes this)

| Method | On the scale | Notes |
|---|---|---|
| Espresso | cup only, tared | time-to-first-drip = first 0.5 g |
| Pour-over / Switch | brewer + server, tared | drawdown end = when you stop the timer |
| AeroPress | AeroPress on server, tared | press shows as extra grams (force) |

## Tools exposed

`scale_status` · `arm_brew` · `disarm` · `scale_command` · `scale_setting` · `clean_brew` ·
`delete_brew` · `save_recipe` ·
`list_recipes` · `save_library_item` (bean/water/gear) · `list_library` · `list_brews` ·
`get_brew` · `annotate_brew` · `brew_stats` · `sync_to_cloud`

## Ops

```bash
sudo systemctl restart brewd       # after editing code/env
journalctl -u brewd -n 100         # logs
~/brewd/.venv/bin/python ~/brewd/brewd.py --reprocess   # re-run phase detection after improving phases.py
sqlite3 ~/brewd/brews.db 'select id, started_at, method, metrics from brews order by id desc limit 5'
```
Backups: each brew is copied to Azure DocumentDB (step 4); there is no local backup any more, so
without step 4 nothing is backed up. Recipes and the bean/water/gear library are copied too. The token lives in `~/brewd/brewd.env`.
Rotate it by editing the file, restarting, and updating the header in Claude.
