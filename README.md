# Control Panel

Flask control panel for the a-bot VM. Runs on port 9000 (Tailscale-only).

## Deploy to VM

```bash
# On the VM — clone once
git clone git@github.com:dataSci-rigo/control_panel.git ~/apps/panel

# After any update — pull and restart
cd ~/apps/panel
git pull
sudo systemctl restart app-panel
```

## Check logs

```bash
sudo journalctl -u app-panel -n 60 --no-pager
```

## Claude API meter

`claude_meter.py` is a pass-through proxy on 127.0.0.1:8791 (unit `app-claude-meter`) that records
every Anthropic API call made on the VM: which service, model, tokens, list-price cost, and the start
of the system prompt as a feature label. Nothing in the apps changes: a systemd drop-in sets
`ANTHROPIC_BASE_URL` for every `app-*` and `fidata-*` unit, and the caller is identified from the
TCP connection (socket -> pid -> cgroup -> unit). The page is at `/claude/`.

```bash
# laptop: commit + push panel first, then
python env_sync.py deploy_panel                  # pull + restart the panel (adds /claude/)
python env_sync.py service_load claude-meter     # install + start the meter

# VM: route the apps through it (refuses if the meter isn't answering)
cd ~/apps/panel
sudo venv/bin/python claude_meter.py dropin on --restart   # restarts app-* one at a time
venv/bin/python claude_meter.py dropin status              # which services are metered
venv/bin/python claude_meter.py report --days 7            # spend by service/model/feature
venv/bin/python claude_meter.py calls -n 30                # latest calls

# take it out of the path again
sudo venv/bin/python claude_meter.py dropin off --restart
```

While the drop-in is on, a stopped meter means the apps' Claude calls fail (the unit restarts
always). Not metered: Message Batches. Data: `data/claude_meter.db` (git-ignored; API keys are
never stored). Tests: `conda run -n p312 python -m pytest test_claude_meter.py -q`.

### On the laptop

Same script, own database, user unit `claude-meter` (`systemd/claude-meter.service`), page at
http://127.0.0.1:8791/_meter/. Instead of a drop-in, a startup hook in each conda env that has the
`anthropic` package (base, p312, p314, rs313, jobapply) points `ANTHROPIC_BASE_URL` at the meter
when Python starts, unless it already points at this machine (the portal's budget proxy, a test's
fake server). It does so even while the meter is down, so blocked models can't be reached
directly; with the meter stopped, Claude calls fail. That covers services (jobbot,
braindump-local) and scripts run by hand or by a Claude Code session, which show as
`terminal · script.py` / `claude-code · script.py`. The portal's own budget proxy forwards
through the meter too (no direct fallback). Claude Code itself is not metered (not Python, and
on the subscription).

```bash
ln -s ~/Documents/panel/systemd/claude-meter.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now claude-meter
python claude_meter.py hook on          # writes claude_meter_hook.pth + _claude_meter_hook.py per env
python claude_meter.py hook status
python claude_meter.py hook off         # removes them again (and with them the blocking)
```

Long-running processes pick the hook up when restarted (`systemctl --user restart portal jobbot
jobbot-telegram`).

### Blocking models

```bash
python claude_meter.py block add claude-opus-5-5 claude-fable   # on the laptop since 2026-10-30
python claude_meter.py block remove claude-opus-5-5
python claude_meter.py block status    # list, hook state, blocked attempts, direct connections
```

Entries are prefixes (`claude-fable` covers every Fable model and dated id; note `claude-opus-5`
would also cover Opus 5.5). A request naming a blocked model, alone or inside a Message Batch, gets
a 403 `permission_error`, which the SDKs don't retry; it is never forwarded and is recorded as
`blocked: <model>` (the page shows the count). The list lives in `data/claude_meter_policy.json`,
per machine, and changes apply to the next request without a restart. `block status` also lists
processes holding a connection to api.anthropic.com around the meter (Claude Code and browsers
left out: claude.ai shares the API's address).
