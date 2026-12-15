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
