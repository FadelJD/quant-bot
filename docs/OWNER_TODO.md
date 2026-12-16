# Owner TODO

Decisions and actions that are the owner's to make. The agent continued with the default each time.

## Start a paper run (2026-12-16)

kestrel 0.1.0 is release-ready: built, install-tested and documented, but never run against a
real paper account. These six steps, in this order, start your first paper run. The agent did
none of them: each needs your account, your keys or your machine. The commands use
`configs/paper_crypto.yaml` (hourly crypto through a CCXT testnet); for daily US equities through
Alpaca use `configs/paper_equities.yaml` instead. To run a strategy other than the config's default, add
`--strategy <name>` to `kestrel run --rehearse` (step 4), `kestrel validate` (step 5) and
`kestrel run` (step 6), the same strategy each time; `kestrel data fetch` takes no strategy.

1. [ ] **Create the paper account or the testnet key.** Either an Alpaca paper account (one key
   pair covers US equities and crypto), or an API key on the Binance spot testnet or the Bybit
   testnet (OKX is not supported: its demo mode uses the live host). What each offers from
   Thailand, and what is still unconfirmed, is in `docs/thailand.md`. For Bybit, set
   `adapter.exchange: bybit` in the config.
2. [ ] **Set the environment variables (names only; never commit or share the values).** Put them
   in `.env` in the folder you run kestrel from (`kestrel init` created it from `.env.example`;
   Git ignores it), or set them in your shell or service unit, where they win over `.env`.
   - Alpaca paper: `APCA_API_KEY_ID`, `APCA_API_SECRET_KEY`.
   - Binance or Bybit testnet: `KESTREL_CCXT_EXCHANGE` (`binance` or `bybit`, the same as the
     config's `adapter.exchange`), `KESTREL_CCXT_API_KEY`, `KESTREL_CCXT_SECRET`.
   - Optional: `KESTREL_TELEGRAM_TOKEN` and `KESTREL_TELEGRAM_CHAT_ID` (phone alerts and
     commands), `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` (report narrative), `KESTREL_NEWS_API_KEY`
     (headlines), `KESTREL_DISPLAY_TZ` (default `Asia/Bangkok`).
   - `KESTREL_INTEGRATION` is only for the contract tests (wave 5 section below); leave it unset
     for a paper run.
3. [ ] **Check the machine:** `uv run kestrel doctor --config configs/paper_crypto.yaml`. It must
   list your keys as present (it never prints values) and the paper endpoint of your adapter as
   `reachable`. A region block or an unreachable endpoint stops here; see `docs/thailand.md`.
4. [ ] **Rehearse:** `uv run kestrel run --rehearse 7d --config configs/paper_crypto.yaml`. It
   needs no keys and no network. Read the summary line: it must end with `broker, runner and store
   match`, show `0 halts` and exit 0. Add `--keep-state rehearsal` to practise `kestrel state
   show`, `halt` and `resume` on the result (`docs/runbook.md`, "First: rehearse").
5. [ ] **Validate the exact config:** `uv run kestrel data fetch --config configs/paper_crypto.yaml`,
   then `uv run kestrel validate --config configs/paper_crypto.yaml`. Read the verdict and its
   reasons in the report. `kestrel run` needs this full verdict for the same config and strategy;
   it refuses a `fail` unless you pass `--i-understand-this-is-overfit` (logged at CRITICAL), and
   any later config edit needs a fresh `kestrel validate`.
6. [ ] **Start the loop:** `uv run kestrel run --config configs/paper_crypto.yaml`, once in the
   foreground to watch the first cycle, then under the supervisor you choose: systemd on Ubuntu
   (`deploy/systemd/kestrel.service`), NSSM or Task Scheduler on Windows
   (`deploy/windows/install-nssm.ps1`, `deploy/windows/kestrel-task.xml`), or Docker Compose on a
   VPS (`docker-compose.yml`). `docs/runbook.md`, "Supervision, three ways", has the commands;
   `deploy/schedules/` backs up the state. The spec's last success criterion is yours: a 7-day
   paper run with zero unhandled exceptions, and every order kestrel thinks it placed matching the
   broker's record.

The provider facts the build environment could not verify, and the real-fixture fetch, are in the
sections below; check them before or during the first run.

## Open decisions (spec section 21) (2026-12-16)

Each was taken with the spec's default and logged in `DECISIONS.md` (B05, B12). Change any of them
by telling the agent, or by editing the files named.

- [ ] Name: `kestrel`. Default taken: `kestrel`; it is set in `pyproject.toml` (`[project] name`)
  and the `src/kestrel` folder only. No tag was made (B01).
- [ ] First paper account: Alpaca or a CCXT testnet. Default taken: both adapters are built; you
  pick at run time with `adapter.kind` (`configs/paper_equities.yaml` uses Alpaca,
  `configs/paper_crypto.yaml` the Binance spot testnet).
- [ ] AI provider. Default taken: Anthropic first, OpenAI second, both optional and off
  (`integrations.llm.enabled: false`).
- [ ] Hosting for the unattended run: home PC or a Singapore VPS. Default taken: all three
  supervision options are documented in `docs/runbook.md`; nothing was deployed.
- [ ] `xs_rank` in 0.1.0 or 0.2.0. Default taken: shipped in 0.1.0 behind the `ml` extra. It
  builds and trains on every CI leg, Windows included, so it is not marked experimental (B05).
- [ ] Universe lists. Default taken: the top 20 crypto pairs and 30 US large caps by market cap at
  build time, dated 2026-11-05 in `configs/universes/` (`as_of`). Confirm or replace them; the
  matching item below stays open until you do.

## Earlier entries (2026-11-05 to 2026-12-10)

- [ ] 2026-11-05: Confirm the name `kestrel`. Default used: `kestrel`.
- [x] 2026-11-05: Branch model. Resolved 2026-12-10: `main` and `develop` created by the agent under the brief; lanes on `feat/<plan>`.
- [ ] 2026-11-05: Market data hosts are blocked from the build container. Run `uv run python scripts/fetch_fixtures.py` locally to replace the synthetic fixtures with real Binance (and, with an Alpaca paper key, IEX) bars.
- [ ] 2026-11-05: Confirm the 20 crypto pairs and 30 US tickers in `configs/universes/`.
- [ ] 2026-11-05: Choose the first paper account (Alpaca or a CCXT testnet). Both adapters are built; pick at run time via `adapter.kind`.
- [ ] 2026-11-05: AI provider preference. Default: Anthropic first, OpenAI second, both optional and off.
- [ ] 2026-11-05: Hosting for the unattended run (home PC or Singapore VPS). No deployment performed.
- [x] 2026-11-05: The build was stopped before testing. Resolved: the unattended run under `docs/BRIEF.md` is executing the plans; see `STATUS.md`.

## Owner checks from wave 2 (provider facts not verifiable from the installed SDKs; 2026-12-15)

- [ ] Rebalance band: at 0.02 the synthetic quickstart trades fall 6.5x (3 617 to 554), not the 10x the plan estimated. 10x needs about 0.06. Default kept: 0.02 (B08). See `docs/handoff/02d.md`.
- [ ] Binance: 36-character client order id limit and allowed characters; hosts `api1` to `api4`.
- [ ] Alpaca: 128-character client order id limit; pattern-day-trader error text; 422 on a duplicate client id; 500-order page limit; crypto position symbol format, fees and minimum order value.
- [ ] Alpaca free data tier: request rate (kestrel assumes 200 a minute), daily history depth (spec says 2016), the 15-minute SIP rule; whether a daily crypto bar spans the UTC day.
- [ ] History depth for 1h and 1d bars on Binance and Bybit (not in ccxt).
- [ ] Testnet balance refills on Binance and Bybit.
- [ ] Bitkub public API host.
- [ ] That Binance and Bybit testnets and Alpaca paper accept requests from a Thai connection.
- [ ] yfinance hides HTTP errors: from a blocked region it returns "no bars", not a region error.
- [ ] Real fixtures: run `uv run python scripts/fetch_fixtures.py` on a machine with network (Binance spot filters for `market_meta.json` come from it too).
- [ ] Telegram, first real run: `/help` renders a fixed-width table; a message from another account gets no reply; `/halt test` then `/resume test`.

## Owner checks from wave 3 (2026-12-15)

- [ ] Deflated Sharpe: confirm the worked example in Bailey and López de Prado (2014), "The Deflated Sharpe Ratio". kestrel gives 0.900397; the paper's figure was recalled as 0.9004 but the paper was not reachable offline.
- [ ] `xs_rank` quick validation on 20 symbols takes 66 s (plan budget 30 s; full mode 132 s is within its 3-minute budget). Accept, or ask for a faster retraining cadence in quick mode.
- [ ] Windows live loop: the read-only SQLite URI and how an NSSM or Task Scheduler stop behaves (if SIGTERM is not delivered, the stale lock is reclaimed at the next start).
- [ ] First paper run: `kestrel halt --reason test` while waiting for the next bar should flatten within 30 s; `kestrel resume --reason test` clears it.
- [ ] OpenAI (optional AI provider): the request and response shape and the default model id were not verifiable offline.
- [ ] NewsAPI (optional): free-tier terms and the API-key header were not verifiable offline.
- [ ] Anthropic narrative (optional): check live behaviour on first enable; fill in `integrations.llm.price_table` if you want a spend estimate (kestrel ships no prices).

## Owner checks from wave 4 (2026-12-15)

- [ ] Run `kestrel doctor` once on your machine: the paper-endpoint probes (Alpaca paper, Binance and Bybit testnets) never ran here because every host is blocked. Probe failures are reported, never fatal.
- [ ] Windows cmd and PowerShell consoles: output is ASCII by construction; CI runs the README PowerShell quickstart on Windows, but an interactive console was never seen.
- [ ] NSSM and Task Scheduler supervision (`deploy/windows/`) were never run for real; `docker compose up -d` health should be confirmed after the first start.
- [ ] Turn on GitHub private vulnerability reporting for the repository (`SECURITY.md` points to it).
- [ ] After you merge the release PR, consider making `main` the default branch (the agent does not change repository settings).
- [ ] Telegram: create the bot with BotFather and confirm the replies render on your phone.
- [ ] Every row marked "owner check" in `docs/thailand.md`, and the regulatory note there before any use with real money.

## Owner checks from wave 5 (2026-12-16)

- [ ] Contract tests against your paper accounts (never run by the agent: no keys). With paper keys in the environment or `.env`: `KESTREL_INTEGRATION=1 uv run pytest -m contract`. They place and cancel a small paper order; read `tests/README.md` first.
- Windows lock subprocess and SIGTERM tests (05g) are not an owner item: they run on CI's two Windows legs and pass there.

## Owner checks from the final verification (2026-12-16)

- [ ] Protect `develop` and `main` in the repository settings (Settings, Branches or Rulesets): require a pull request and every CI check to pass before merging (all 13 jobs: the four `test` jobs, `benchmark`, `docker build`, both `core without extras`, both `wheel via pipx`, `dependencies` and both `deploy files`). Today CI runs on pull requests and on manual dispatch only, and nothing stops a direct push; the agent may not change repository settings. During the build, documentation and check-script commits went straight to `develop` and were covered by a manual CI run on `develop` and by the final pull request's run.
