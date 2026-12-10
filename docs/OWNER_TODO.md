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
