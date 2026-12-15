# Runbook

How to run the paper loop unattended, and what to do when it talks to you. Written for the owner
six months from now, on Windows or Ubuntu. Terms are defined in the
[glossary](KNOWLEDGE_BASE.md#glossary); how the loop works inside is in
[ARCHITECTURE.md](ARCHITECTURE.md).

Paper trading only. kestrel has no live-money mode, and nothing here is financial advice.

**How to read the commands.** Blocks marked `# PowerShell and bash` run unchanged in both shells.
Where the shells differ there is a PowerShell block and then a bash block; a block marked
`(Windows only)` or `(Ubuntu only)` has no twin. Each command is followed by a `# =>` comment with
the first line it printed when it was run for this page (on 2026-12-15, in a fresh clone); `<...>`
marks a part that depends on your machine, and `(not run here: ...)` marks a command the build
container could not run. kestrel's log lines go to stderr and are not shown.

## First: rehearse

Before anything touches a paper account, replay the loop. A rehearsal runs the real cycle code on a
simulated clock against the mock broker, with synthetic bars for the config's universe and
timeframe. It needs no keys, no verdict and no network, and it exits 1 if the broker, the runner
and the state store disagree at the end.

```shell
# PowerShell and bash
uv run kestrel run --rehearse 7d --config configs/paper_crypto.yaml
# => rehearse sma_cross 1h: 168 cycles (ok 168), 378 orders, 378 fills, 0 halts, 0 drift events, 0 parity drifts, final equity 9,728.86; broker, runner and store match
uv run kestrel run --rehearse 7d --config configs/paper_crypto.yaml --strategy boll_revert --keep-state rehearsal
# => rehearse boll_revert 1h: 168 cycles (ok 168), 21 orders, 21 fills, 0 halts, 0 drift events, 0 parity drifts, final equity 9,828.48; broker, runner and store match
uv run kestrel state show --state-dir rehearsal/state
# => state (rehearsal/state/kestrel.db)
```

`--keep-state rehearsal` keeps the rehearsal's state store in `rehearsal/state`, so you can
practise every state command in this page on it before you need them for real. Add
`--scenario` with a mock scenario YAML to rehearse rejections, partial fills or latency. Rehearse
again after every upgrade and every config change.

## Before the first paper run

1. **Accounts and keys.** Create the paper account or testnet key yourself (see
   [thailand.md](thailand.md) for what each provider offers) and put the keys in `.env`:
   `APCA_API_KEY_ID` and `APCA_API_SECRET_KEY` for Alpaca, or `KESTREL_CCXT_EXCHANGE`,
   `KESTREL_CCXT_API_KEY` and `KESTREL_CCXT_SECRET` for the Binance or Bybit testnet. kestrel
   reads `.env` from the folder you run it in; variables already set in the environment win.
2. **Pick the config.** `configs/paper_crypto.yaml` trades hourly crypto bars through CCXT;
   `configs/paper_equities.yaml` trades daily US equities through Alpaca. Check them:

   ```shell
   # PowerShell and bash
   uv run kestrel config validate
   # => ok   configs/backtest_crypto.yaml
   uv run kestrel config show --config configs/paper_crypto.yaml
   # => # resolved config, fingerprint 001722f27d00c4f635ea41ffa17eeef42550fbaab5eb5247b9227db8d69a4d6b
   ```

3. **Check the machine.** `kestrel doctor` lists which keys are present (never their values), the
   ML extra, the lock and state files, and probes each paper endpoint of the config's adapter once,
   with a 5-second timeout and no keys. A probe reports `reachable (HTTP <code>)`,
   `HTTP 451: blocked from this region; see docs/thailand.md`, or `unreachable: <error>`.

   ```shell
   # PowerShell and bash
   uv run kestrel doctor --offline
   # => kestrel doctor
   uv run kestrel doctor --config configs/paper_crypto.yaml
   # => (not run here: it probes the paper endpoints, which the build container cannot reach)
   ```

4. **Validate the exact config.** `kestrel run` needs a full validation verdict (not a quick one)
   for the same config and strategy, keyed by the config fingerprint above. Any edit to the
   config, or an upgrade that changes a default, changes the fingerprint and needs a fresh
   `kestrel validate`. A `fail` verdict is refused unless you pass
   `--i-understand-this-is-overfit`, which is logged at CRITICAL; nothing overrides a missing or
   quick-only verdict.

   ```shell
   # PowerShell and bash
   uv run kestrel data fetch --config configs/paper_crypto.yaml
   # => (not run here: needs Binance market data)
   uv run kestrel validate --config configs/paper_crypto.yaml --strategy sma_cross
   # => (not run here: needs Binance market data)
   ```

5. **Start in the foreground once** and watch the first cycle before handing it to a supervisor.

## Start, stop, restart

```shell
# PowerShell and bash
uv run kestrel run --config configs/paper_crypto.yaml
# => (not run here: needs your testnet keys and a verdict)
uv run kestrel run --config configs/paper_crypto.yaml --strategy boll_revert
# => (not run here: needs your testnet keys and a verdict)
```

- **Start.** `kestrel run` runs in the foreground, one cycle per bar close plus a few seconds
  (`live.cycle_offset_s`, 5). It takes the instance lock `state/kestrel.lock`, so a second loop on
  the same state folder refuses to start. With a Telegram token it also starts the bot, and it
  schedules the daily report (08:00 in `display_tz` by default) and the weekly HTML report
  (Mondays).
- **Stop.** Press Ctrl+C (exit code 130) or let the supervisor send SIGTERM. Either stops the loop
  cleanly: the Telegram bot stops, pending messages are sent, the lock is released. A stop does
  not flatten anything; open positions stay open at the broker.
- **Restart.** Start it again. On start the loop restores the strategy and risk state and the book
  from the last cycle, looks up the previous run's open orders by client id, reconciles with the
  broker, and logs `missed_bars` if bars closed while it was down. It never replays missed bars.
  A lock left by a dead process (or a recycled process id after a container restart) is detected
  and reclaimed; if a live kestrel still holds it, the new one refuses with
  `another kestrel instance (pid <n>) holds state/kestrel.lock`.

## Upgrade

1. Stop the loop through its supervisor (not `kestrel halt`, which would flatten the book).
2. Back up the state: `kestrel state export` (see [Backing up and restoring](#backing-up-and-restoring-state)).
3. Update the code and the environment: `git pull`, then `uv sync --frozen --all-extras` (the
   layout the supervision files assume). With Docker Compose, `docker compose up -d --build`
   rebuilds the image instead.
4. Run `kestrel config validate` and `kestrel config show` and compare the fingerprint with the old
   one. If it changed, run `kestrel validate` again: the old verdict no longer opens the gate.
5. Rehearse, then start the loop. The first `kestrel run` migrates an older state database in
   place; an older kestrel refuses a newer database, so roll back the state backup with the code.

## Supervision, three ways

kestrel does not supervise itself: `kestrel run` is a foreground process, and a supervisor
restarts it whenever it exits. The files for all three ways live in `deploy/` and at the
repository root. Each opens with a three-line header (what it is, how to install it, how to remove
it) and the layout it assumes; read that header and edit the paths, the user and the config before
installing. Whichever you choose, the folder it runs needs:

- the environment from `uv sync --frozen --all-extras` (or the Docker image, which carries the
  `ml` and `ai` extras);
- `.env` with the paper keys, readable only by the account that runs the loop;
- `kestrel init` run once, plus an `artifacts/` folder, so every folder the loop writes exists;
- a full validation verdict for the config in `reports/` (`kestrel run` refuses without one).

### Ubuntu: systemd

[`deploy/systemd/kestrel.service`](../deploy/systemd/kestrel.service) assumes a system user
`kestrel` that owns the checkout at `/opt/kestrel`. It restarts the loop 10 seconds after every
exit with no start-rate limit (`Restart=always`, `StartLimitIntervalSec=0`), reads
`/opt/kestrel/.env` through `EnvironmentFile`, and is sandboxed (`NoNewPrivileges`,
`ProtectSystem=strict`, `ProtectHome=read-only`) with write access only to the folders the loop
writes. Its header shows how to create the user.

```bash
# bash (Ubuntu only)
sudo cp deploy/systemd/kestrel.service /etc/systemd/system/
# => (no output)
sudo systemctl daemon-reload
# => (no output)
sudo systemctl enable --now kestrel
# => (not run here: the build container has no systemd)
systemctl status kestrel
# => (not run here: the build container has no systemd)
journalctl -u kestrel -f
# => (not run here: the build container has no systemd)
sudo systemctl disable --now kestrel
# => (not run here: the build container has no systemd)
```

The last command stops the loop and removes it from start-up; the unit file's header has the full
removal line.

### Windows: NSSM or Task Scheduler

Two options, both in [`deploy/windows/`](../deploy/windows/), both run from an elevated
PowerShell in the repository folder:

- [`install-nssm.ps1`](../deploy/windows/install-nssm.ps1) installs the loop as a Windows service
  through NSSM (`nssm.exe` on `PATH`, or `-Nssm <path>`). The service restarts 10 seconds after any
  exit, is stopped with Ctrl+C and 90 seconds' grace, writes its console output to
  `logs\service-*.log`, and runs as LocalSystem unless you pass `-Credential` (an owner decision
  from the packaging lane; running as your own account is the alternative). `-Config` picks
  another run config, `-Remove` uninstalls.
- [`kestrel-task.xml`](../deploy/windows/kestrel-task.xml) is a Task Scheduler task for machines
  without NSSM. It starts at boot and again every 5 minutes; a second copy never starts while one
  runs (the task's `IgnoreNew` rule and kestrel's own lock), so a loop that exited is back within
  5 minutes. It runs whether or not you are logged on, without storing a password. Replace the two
  `C:\kestrel` paths in it first.

```powershell
# PowerShell (Windows only)
powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\install-nssm.ps1 -ProjectDir C:\kestrel
# => (not run here: the build container has no Windows)
Get-Service kestrel
# => (not run here: the build container has no Windows)
Register-ScheduledTask -TaskName kestrel -Xml (Get-Content -Raw deploy\windows\kestrel-task.xml) -User $env:USERNAME
# => (not run here: the build container has no Windows)
powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\install-nssm.ps1 -Remove
# => (not run here: the build container has no Windows)
```

Use one of the two, not both. Neither has been run against a real NSSM or Task Scheduler (owner
check); if `Register-ScheduledTask` rejects the file, the packaging lane's alternative is
`schtasks /Create /TN kestrel /XML deploy\windows\kestrel-task.xml /RU %USERNAME% /NP` from a
Command Prompt. A Windows service stop may end the process without the clean SIGTERM path; nothing is
lost, because every cycle is one transaction and the stale lock is reclaimed at the next start.

### A VPS: Docker Compose

[`Dockerfile`](../Dockerfile) builds a two-stage image on `python:3.12-slim` with exactly the
versions in `uv.lock`, the `ml` and `ai` extras, a non-root user (uid 1000), the packaged configs,
and the health check below as its `HEALTHCHECK` (every 5 minutes). No `.env`, state or source code
enters the image. [`docker-compose.yml`](../docker-compose.yml) runs it with `restart: always`,
reads keys from `.env`, mounts the checkout's `configs/` read-only and binds `state/`, `data/`,
`logs/`, `reports/` and `artifacts/` from the folder you run it in, so reports and logs are plain
files on the host. It drops every Linux capability and gives the loop 90 seconds to stop cleanly.

The bound folders are written as uid and gid 1000 (`KESTREL_UID` and `KESTREL_GID` in `.env`
change that): create them first, as that user, or Docker creates them owned by root.
`KESTREL_CONFIG` in `.env` picks another run config for both the loop and the health check. The
service is called `kestrel`, so kestrel commands run in a one-off container with
`docker compose run --rm kestrel <command>`.

```powershell
# PowerShell
mkdir state, data, logs, reports, artifacts -Force
# => (a table of the folders created)
```

```bash
# bash
mkdir -p state data logs reports artifacts
# => (no output)
```

Then validate inside a one-off container (the loop refuses to start without a full verdict), start
it in the background, and watch it:

```shell
# PowerShell and bash
docker compose run --rm kestrel validate --config configs/paper_crypto.yaml
# => (not run here: the build container has no Docker daemon)
docker compose up -d --build
# => (not run here: the build container has no Docker daemon)
docker compose ps
# => (not run here: the build container has no Docker daemon)
docker compose logs -f
# => (not run here: the build container has no Docker daemon)
docker compose down
# => (not run here: the build container has no Docker daemon)
```

`docker compose ps` shows the health; after the first `up` it should read `healthy` within one
cycle (owner check). `docker compose down` leaves `state/`, `data/`, `logs/` and `reports/` in the
folder; `docker compose down --rmi local` also removes the image.

## Health: heartbeat and dead-man alert

After every completed cycle the loop rewrites `state/heartbeat.json` (atomically) with the run id,
the last bar acted on, the cycle time, the cycle status, the cycle count and the process id. Two
watchers use it:

- **Inside the process**, a timer sends one `dead_man` alert (critical, never rate-limited) when no
  cycle has completed for `live.dead_man_bars` bar lengths (3 by default: three hours on hourly
  bars, three days on daily bars).
- **Outside the process**, [`deploy/healthcheck.py`](../deploy/healthcheck.py) catches what the
  timer cannot: a frozen or dead process. It exits 0 when healthy and 1 when not, with one line
  saying why. Healthy means that `live.dead_man_bars` bar closes, plus the cycle offset and the
  order timeout, have not all passed since the last completed cycle (or since the running loop
  started, while it waits for its first bar). It counts bar closes on the market calendar, so the
  nights, weekends and holidays of an equities run are not silence. No heartbeat and no running
  loop is unhealthy. It is the Docker image's `HEALTHCHECK`, and a systemd timer or a scheduled
  task can run it too.

```shell
# PowerShell and bash
uv run python deploy/healthcheck.py --config configs/paper_crypto.yaml
# => (not run here: needs a running loop; prints one line, exit 0 healthy or 1 not)
```

`--max-age-s 10800` replaces the calendar rule with a fixed limit in seconds. To look at the
heartbeat yourself:

```powershell
# PowerShell
Get-Content state\heartbeat.json
# => {"cycle_ts": "<time>", "cycles": <n>, "last_bar_ts": "<time>", "pid": <pid>, "run_id": "<run id>", "schema_version": 1, "status": "ok"}
((Get-Date) - (Get-Item state\heartbeat.json).LastWriteTime).TotalMinutes
# => (minutes since the last completed cycle)
```

```bash
# bash
cat state/heartbeat.json
# => {"cycle_ts": "<time>", "cycles": <n>, "last_bar_ts": "<time>", "pid": <pid>, "run_id": "<run id>", "schema_version": 1, "status": "ok"}
echo $(( ($(date +%s) - $(stat -c %Y state/heartbeat.json)) / 60 ))
# => (minutes since the last completed cycle)
```

## Halt and resume

A halt flattens the book and stops trading until it is cleared. It can come from the risk layer or
from you, and there is one active halt per state database:

| Halt | Set by | Flattens | Clears |
| --- | --- | --- | --- |
| Daily loss | A loss of `risk.max_daily_loss` (3%) from the start-of-day equity | Yes | By itself at the next day: UTC for crypto, the New York date for equities |
| Drawdown | A fall of `risk.max_drawdown` (15%) from the peak equity | Yes | Only by you, with `kestrel resume` or `/resume` |
| Adapter error streak | `risk.max_consecutive_adapter_errors` (5) failed broker calls in a row | No: it stops and notifies | Only by you |
| Manual | `kestrel halt` or Telegram `/halt` | Yes | Only by you |

On the command line, the reason you give is the password for resuming: `kestrel resume` needs it
typed back (case and spacing do not matter), as `kestrel state show` prints it. Practise on the
rehearsal's state first; for the real loop, leave out `--state-dir` (or give the config with
`--config`).

```shell
# PowerShell and bash
uv run kestrel halt --reason "manual stop" --state-dir rehearsal/state
# => halt flag set: manual stop
uv run kestrel resume --reason "wrong reason" --state-dir rehearsal/state
# => error: resume refused: --reason does not match the active halt's reason; type it back as `kestrel state show` prints it (case and spacing do not matter)
uv run kestrel resume --reason "manual stop" --state-dir rehearsal/state
# => halt cleared; limits re-arm on the next cycle
```

A running loop sees a halt within 30 seconds while it waits for the next bar, and flattens at once;
otherwise at the start of its next cycle. Neither command ever creates a state database: in a
folder where no loop has run they exit 1 with `error: no kestrel state database at
state/kestrel.db`.

## Telegram

Telegram is optional. With `KESTREL_TELEGRAM_TOKEN` and `KESTREL_TELEGRAM_CHAT_ID` in `.env`,
`kestrel run` starts a long-polling bot (no public webhook) that answers only that chat id; anyone
else gets no reply and is logged once. No command places an order.

| Command | Answers with |
| --- | --- |
| `/status` | Run, strategy, last cycle, halt state |
| `/equity` | Equity, day and week PnL, drawdown from peak |
| `/positions` | Open positions with quantity, average cost and value |
| `/trades [n]` | The last `n` trades (10 by default, at most 30) |
| `/signals` | The strategy's latest target weights |
| `/halt <reason>` | Sets the halt flag; the loop flattens |
| `/resume <reason>` | Clears it when the reason matches the active halt's |
| `/report` | The latest weekly HTML report as a file |
| `/help` | The list above |

Messages are plain text with fixed-width tables, at most 40 lines, with times in `display_tz`.

| Provider fact | Source |
| --- | --- |
| A bot token comes from Telegram's own bot for creating bots (BotFather) | owner check: Telegram's docs were not reachable from the build container |
| `/help` renders as a fixed-width table on a phone; a message from another account gets no reply | owner check: never run against Telegram, 2026-12-15 |

## Alerts: what each means and what to do

Alerts go to the console and, when configured, to Telegram. Each type is sent at most once per 15
minutes (`notify.rate_limit_minutes`), except `halt` and `dead_man`; the next alert of a type says
how many were suppressed.

| Alert | Severity | Means | Do this |
| --- | --- | --- | --- |
| `halt` | critical | The book was flattened and trading stopped (see the halt table) | Read the reason with `kestrel state show`; find the cause in the logs; resume only when you understand it |
| `dead_man` | critical | No cycle completed for `live.dead_man_bars` bar lengths | Check the process, the network and the logs; restart through the supervisor |
| `reconcile_drift` | warning | The broker's positions or cash differ from the local book by more than 1% of equity; the broker's figures were taken | Look for manual trades on the account or orders that filled while the loop was down |
| `adapter_error_streak` | warning | Several broker calls failed in a row; at 5 the loop halts without selling | Run `kestrel doctor`; check the provider's status and your keys |
| `stale_data` | warning | The newest bar was late or missing for 3 cycles in a row; those bars were skipped | Check the data source and the network; one stale bar now and then is normal |
| `parity_drift` | warning | The live targets differ from a backtest of the same bars (I4) | Treat as a bug: a strategy must decide the same way live and in a backtest; open an issue with the log lines |
| `budget_80pct` | info | The AI integration used 80% of its monthly token budget | Raise `integrations.llm.monthly_token_budget` or let it fall back to plain reports |
| `daily_report`, `weekly_report` | info | The scheduled summaries | Read them |
| `info` | critical for a crash | The loop caught an unexpected error, logged it and exited for the supervisor to restart | Read the traceback in the log file; if it repeats, stop the loop |

## Reading the logs

Commands that do work write JSON lines to `logs/kestrel-YYYY-MM-DD.jsonl` (one file per UTC day,
the newest 30 kept) and to stderr: readable on a terminal, JSON otherwise. Every line carries
`event`, `level`, `logger`, `timestamp` (UTC) and the run context `run_id`, `cycle_id`, `bar_ts`,
`strategy` and `market`; order events also carry the client order id. Secrets never appear: fields
and values that look like keys, tokens or passwords are masked before they are written.

Levels: DEBUG (feature values and adapter payloads, off by default), INFO (cycle summaries and
orders), WARNING (skipped bars, drift, degraded integrations), ERROR (adapter failures), CRITICAL
(halts, the overfit override, crashes). `kestrel -q` shows warnings only on stderr, `-v` INFO, and
`--debug` DEBUG plus tracebacks. Rehearsals show warnings by default.

```powershell
# PowerShell
Select-String -Path logs\kestrel-*.jsonl -Pattern '"level": "(warning|error|critical)"'
# => (matching lines, prefixed with the file name and line number)
Get-Content logs\kestrel-2026-12-15.jsonl -Tail 5
# => (the last five log lines of that day)
```

```bash
# bash
grep -E '"level": "(warning|error|critical)"' logs/kestrel-*.jsonl
# => (matching lines, prefixed with the file name)
tail -n 5 logs/kestrel-2026-12-15.jsonl
# => (the last five log lines of that day)
```

Useful events: `runner_started`, `cycle_summary`, `missed_bars`, `reconcile_drift`, `stale_data`,
`order_timeout`, `risk_breach`, `halt_requested`, `resumed`, `llm_degraded`, `fetch`.

## Backing up and restoring state

`kestrel state export` writes a consistent single-file copy of the state database while the loop
runs (it opens the database read-only and uses SQLite's backup API). It refuses to overwrite a file
unless you add `--overwrite`. Practise on the rehearsal's state; for the real loop leave out
`--state-dir`.

```shell
# PowerShell and bash
uv run kestrel state export backups/kestrel-2026-12-15.db --state-dir rehearsal/state
# => exported: backups/kestrel-2026-12-15.db
```

Schedule it daily. [`deploy/schedules/`](../deploy/schedules/) has both forms: crontab lines in
[`state-backup.cron`](../deploy/schedules/state-backup.cron) (with a Docker Compose variant) and a
scheduled task in [`state-backup.ps1`](../deploy/schedules/state-backup.ps1). Each writes
`state/backups/kestrel-YYYY-MM-DD.db` once a day just after midnight and deletes backups older than
30 days. Logs need no schedule: the log handler keeps the newest 30 daily files itself. Copy
`state/backups/` off the machine if the backups must survive a disk failure.

```powershell
# PowerShell
powershell -NoProfile -ExecutionPolicy Bypass -File deploy\schedules\state-backup.ps1 -ProjectDir C:\kestrel
# => (not run here: the build container has no Windows)
```

```bash
# bash
crontab -e
# => (opens your crontab in an editor: paste the two lines from deploy/schedules/state-backup.cron)
```

To restore: stop the loop; move `state/kestrel.db` and any `state/kestrel.db-wal` and
`state/kestrel.db-shm` aside; copy the backup to `state/kestrel.db`; start the loop. It reconciles
with the broker before it acts, so positions that changed since the backup are corrected from the
broker's record. Also worth copying while no command runs: `state/ledger.db` (the trial ledger,
which keeps the deflated Sharpe honest), `configs/` and `reports/`.

## Topping up testnet balances

Testnet and paper balances are fake money, and how they are refilled is each provider's rule.
None of it could be confirmed from the installed SDKs, so every row below is an owner check. The
flatten and cancel paths touch only the symbols in your universe: other testnet assets are left
alone and logged as `flatten_skipped`.

| Provider | How balances are refilled | Source |
| --- | --- | --- |
| Binance spot testnet | Unconfirmed: a fixed set of test balances per key, reset from time to time | owner check: not stated in ccxt 4.5.97, 2026-12-10 |
| Bybit testnet | Unconfirmed: test coins requested from its web interface | owner check: not stated in ccxt 4.5.97, 2026-12-10 |
| Alpaca paper | Unconfirmed: the paper account can be reset from the dashboard | owner check: not stated in alpaca-py 0.45.0, 2026-12-15 |

A Binance testnet account may hold many pre-funded assets; they appear as positions outside the
universe and are ignored. Confirm the rules once and replace the "Unconfirmed" lines.

## Reports and run folders

Each `kestrel backtest` and `kestrel validate` writes `reports/<run_id>/`. The run id is
`<strategy>-<market>-<start>-<end>-<config hash>`, so the same config always lands in the same
folder, and a later validation re-renders that report.

| File | Holds |
| --- | --- |
| `report.html` | The self-contained report (no external requests, under 5 MB, one column under 600 px) |
| `metrics.json` | The numbers, schema 2 (below) |
| `validation.json` | The verdict and every check, schema 2 (see [CONTRACTS.md](CONTRACTS.md#validation-result-kestrelvalidationschema-schema-version-2)) |
| `run.json` | Provenance: kestrel version, Git commit, Python, platform, lock hash, config and data fingerprints |
| `data_manifest.json` | The bars used: series, source, rows, first and last bar, SHA-256, filled bars |
| `result.json`, `equity.parquet`, `trades.parquet`, `round_trips.parquet`, `regimes.parquet`, `events.jsonl` | The saved backtest, enough to re-render without re-running |
| `diagnostics.json`, `narrative.json` | Only when present: the `xs_rank` purged cross-validation, the AI narrative |

The report's sections, in order: the verdict banner (pass, caution, fail, or a grey "not validated"
with provisional numbers), the headline metrics, the equity curve over drawdown, monthly returns,
performance by regime, the trade list (sortable, the latest 1 000 fills), the parameter sensitivity
heatmap, the walk-forward table, the Monte Carlo drawdown panel, the robustness checks (trial count,
cost stress, lookahead audit, bootstrap), the configuration, the data manifest and the provenance.

`metrics.json` (schema 2) has sorted keys, floats rounded to 12 significant digits, `null` for NaN
or infinity, ASCII and LF line endings:

| Key | Value |
| --- | --- |
| `schema_version` | `2` |
| `run_id`, `strategy` | The run id and strategy name |
| `market`, `timeframe` | From the run config, else `null` |
| `params` | The strategy parameters |
| `metrics` | Every metric (see [KNOWLEDGE_BASE.md](KNOWLEDGE_BASE.md#risk-vocabulary)) |
| `banners` | Diagnostic notices shown above the numbers |
| `verdict` | `pass`, `caution`, `fail`, or `null` without a validation of this run |
| `provisional` | `true` when `verdict` is `null` |
| `validation` | The validation document without its timestamp, or `null` |
| `validation_note` | Why a supplied validation was not attached, else `null` |
| `config` | The full resolved config |
| `n_events`, `n_trades`, `n_round_trips` | Counts |

`kestrel report` regenerates `report.html` from the saved files without re-running anything, and
gives the same bytes; use it after an upgrade or to change the time zone.

```shell
# PowerShell and bash
uv run kestrel report --run-id sma_cross-crypto-20220101-20251231-81406ca5
# => report: reports/sma_cross-crypto-20220101-20251231-81406ca5/report.html
uv run kestrel data check --config configs/quickstart_synthetic.yaml
# => cache check: data/cache
```

## Command reference

Generated from `kestrel --help` by `uv run python scripts/checks/04c.py --write`; every command has
`--help` with an example, and read commands take `--json` for exactly one JSON document on stdout.
`kestrel explain` and `kestrel strategies describe` appear only when `--config` points at a config
that enables `integrations.llm` and its key is set.

<!-- generated:commands -->

| Command | What it does |
| --- | --- |
| `kestrel backtest` | Run one backtest and write its report folder. |
| `kestrel config` | Show and check run configs. |
| `kestrel config show` | Print a run config as kestrel resolves it: defaults filled, --strategy applied. |
| `kestrel config validate` | Check run configs: fields, every params_by_name block, and the universe. |
| `kestrel data` | Fill and check the bar cache. |
| `kestrel data check` | Validate the configured cache, print gaps, and optionally cross-check another source. |
| `kestrel data fetch` | Fill the bar cache for a universe; a repeated request fetches nothing. |
| `kestrel doctor` | Check the environment: keys present (never values), paper endpoints, cache, disk, state. |
| `kestrel explain` | Explain a run in plain language (AI integration only). |
| `kestrel features` | List the feature registry. |
| `kestrel features list` | List the feature families strategies can request (from the registry). |
| `kestrel halt` | Set the halt flag; the running loop flattens on its next check (within 30 s). |
| `kestrel init` | Create configs/, .env, data/, state/, reports/ and logs/ and write a doctor report. |
| `kestrel report` | Regenerate a run's report.html from its saved files, without re-running (D09). |
| `kestrel resume` | Clear the halt flag; the reason must match the active halt's reason. |
| `kestrel run` | Start the paper loop in the foreground, or rehearse it offline with --rehearse. |
| `kestrel state` | Inspect and back up the live state store. |
| `kestrel state export` | Write a consistent single-file backup of the state database (I8), read-only on it. |
| `kestrel state show` | Print positions, cash, last cycle, halt status and recent trades (read-only). |
| `kestrel strategies` | List strategies and print parameter schemas. |
| `kestrel strategies describe` | Draft a strategy page (AI integration only). |
| `kestrel strategies list` | List registered strategies and whether their optional extra is installed. |
| `kestrel strategies schema` | Print a strategy's parameter schema (JSON); documentation gaps go to stderr. |
| `kestrel sweep` | Grid backtests over a process pool; writes sweep.csv and heatmap.html. |
| `kestrel trials` | Show trials per strategy (distinct parameter sets) and the latest recorded runs. |
| `kestrel trials reset` | Delete a strategy's recorded trials. |
| `kestrel validate` | Run the full validation suite; writes validation.json and re-renders the report. |

<!-- /generated:commands -->

Global options go before the command: `--debug`, `-v`/`--verbose`, `-q`/`--quiet`, `--version`.

## Working on the code

Install the Git hooks once per clone; every commit then runs ruff, the formatter, `mypy`,
`import-linter`, the secrets scan, the lock check and the template sync on the files it touches,
with the versions pinned in `uv.lock`, so local results match CI.

```shell
# PowerShell and bash
uv run pre-commit install
# => pre-commit installed at .git/hooks/pre-commit
uv run pre-commit run --all-files
# => (one line per hook, each Passed or Failed)
```

The developer loop and the CI jobs are in the [README](../README.md#development). Security
problems, above all any way to reach a live endpoint, are reported privately as
[`SECURITY.md`](../SECURITY.md) describes, not in a public issue.

## Troubleshooting

By exit code, then by the start of the message kestrel prints on stderr:

| Exit | Message starts with | Meaning | Do this |
| --- | --- | --- | --- |
| 1 | `error: refusing to start: no validation verdict for` | No full verdict for this exact config and strategy | Run the `kestrel validate` command the message names, with the same `--config` and `--strategy` |
| 1 | `error: refusing to start: the validation verdict for this config is FAIL` | The last verdict is `fail` | Read the reasons in the report; change the strategy; override only deliberately |
| 1 | `error: no kestrel state database at` | No loop has run with this state folder | Use `--state-dir` or `--config` to point at the right one |
| 1 | `error: resume refused: --reason does not match` | The reason differs from the active halt's | Type the reason as `kestrel state show` prints it |
| 1 | `error: another kestrel instance (pid` | A loop already holds the lock | Stop it first, or delete the lock if that process is not kestrel |
| 1 | `error: the ccxt adapter needs` or `error: the alpaca adapter needs` | Keys missing for the configured adapter | Add the named variables to `.env` |
| 1 | `error: KESTREL_CCXT_EXCHANGE is` | The keys belong to another exchange than `adapter.exchange` | Make the two agree |
| 1 | `error: refusing non-paper` | An endpoint outside the paper allowlist | Nothing to configure: kestrel has no live mode |
| 1 | `error: invalid config` | A field is wrong; the next lines name it | Fix the YAML; `kestrel config validate` checks every config |
| 2 | `Error: No such option` or `Error: Missing option` | A usage error (the CLI library also exits 2) | Check `kestrel <command> --help` |
| 2 | `error: <series>: <n> gap(s), <m> missing bar(s)` | Bars are missing in the cache | Fetch again; for a venue with real outages set `data.allow_gaps: true` |
| 2 | `error: duplicate timestamp`, `NaN price`, `OHLC inconsistency` | Corrupt bars | `kestrel data check`, then delete that series from `data/cache` and fetch again |
| 3 | `error: provider <name> blocked from this region` | The provider refuses your location | See [thailand.md](thailand.md); use another provider or a VPS region |
| 3 | `error: market closed` | An Alpaca equities order outside regular hours | Nothing: equities orders wait for the session |
| 4 | a risk breach | A hard limit halted the book | See [Halt and resume](#halt-and-resume) |
| 130 | none | Interrupted with Ctrl+C | Start again; nothing is lost |

`No such command 'explain'` means the AI commands are not registered: pass `--config` with
`integrations.llm.enabled: true`, and set the key. Add `--debug` before the command for a traceback;
the log file always has it, redacted.
