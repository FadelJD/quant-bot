# Security policy

## Paper trading only

kestrel trades on paper and sandbox accounts only. There is no live-money mode and no setting or
flag that turns one on:

- every broker and exchange adapter refuses to start unless its endpoint is on a hard-coded
  allowlist of paper and testnet URLs (Alpaca paper, and the Binance and Bybit testnets), and
  checks again before each request;
- `kestrel run` refuses to start without a full validation verdict for the exact config, and
  refuses a `fail` verdict unless the owner overrides it explicitly (the override is logged);
- keys are read from environment variables (or a local `.env`) at runtime, are never written to a
  file by kestrel, and are redacted from logs and reports.

If you find a way to make kestrel send an order to a live (real-money) endpoint, treat it as a
security issue, even when it needs an unusual config.

## Supported versions

Only the newest commit on the `develop` branch is supported. There are no releases yet.

## Reporting a vulnerability

Please report privately, not in a public issue:

1. Use GitHub's private vulnerability reporting: the repository's **Security** tab, then
   **Report a vulnerability**
   (<https://github.com/FadelJD/quant-bot/security/advisories/new>).
2. If that form is not available, open an issue titled "Security contact request" with no
   details, and the owner will reply with a private channel.

Include what you did, what happened, what you expected, and the kestrel commit. Never include a
real API key, token or account number, even an expired one: describe it instead.

You can expect an acknowledgement within 7 days. Fixes land on `develop` with a note in the
change log.

## Scope

In scope: anything that reaches a live endpoint, leaks a secret (logs, reports, error messages,
`kestrel doctor`, the Docker image), bypasses the paper-only allowlist or the run gate, or lets a
Telegram chat other than the configured one control the bot.

Out of scope: losses on a paper account, the behaviour of third-party exchanges and brokers, and
anything that needs an attacker to already control the machine or its `.env`.
