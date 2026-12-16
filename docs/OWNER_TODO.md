# Owner TODO

Decisions and actions that are the owner's to make. The agent continued with the default each time.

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
