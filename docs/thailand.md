# Running from Thailand

kestrel's owner lives in Chiang Mai, so it has to work from a Thai residential connection, run by a
Thai resident, without workarounds. This page records what was verified at build time, where each
fact came from and when, and what the owner still has to confirm. Terms are defined in the
[glossary](KNOWLEDGE_BASE.md#glossary).

**How these facts were checked.** The build container could reach PyPI and GitHub only: every
exchange, broker and documentation site was blocked, and no blocked host was retried. Provider
facts were therefore read from the installed SDK source (ccxt 4.5.97 and alpaca-py 0.45.0 under
`.venv/lib/python3.12/site-packages/`, read on 2026-12-10 and again on 2026-12-15), and market hours
from pandas_market_calendars 5.7.1 and the tzdata 2026f time-zone database. A URL in a Source cell
is a documentation page cited inside that SDK source, not a page fetched by the build. Anything
that could not be confirmed this way is marked **owner check**. `scripts/checks/04c.py`
(`sdk-facts`) re-reads the key values from the installed SDKs every time it runs.

Nothing on this page is legal, tax or financial advice.

## Summary (spec section 3)

| Need | kestrel's default | What was verified | Source |
| --- | --- | --- | --- |
| Crypto paper trading | CCXT sandbox: Binance spot testnet, Bybit testnet as the alternative | Both have a separate testnet host in ccxt; kestrel allows only those hosts | `ccxt/binance.py` lines 220-233 and `ccxt/bybit.py` lines 177-183, ccxt 4.5.97, 2026-12-10 |
| Crypto paper trading, fallback | None: OKX is not supported | ccxt's OKX demo mode sends orders to the live host with a header, which can never pass kestrel's testnet-host rule | `ccxt/okx.py` lines 202, 217-219 and 8029-8035, ccxt 4.5.97, 2026-12-10 |
| Testnets usable from a Thai connection | - | Not verifiable offline | owner check |
| Crypto historical data | Binance public REST through CCXT, no key | Up to 1000 bars per request | `ccxt/binance.py` lines 1690-1694 and 5043-5046, ccxt 4.5.97, 2026-12-10 |
| Crypto data, cross-check | Kraken public REST (`kestrel data check --against kraken`) | Only the latest 720 bars, so a cross-check, not a backfill | `ccxt/kraken.py` lines 536-540, ccxt 4.5.97, 2026-12-10 |
| US equities paper | Alpaca paper account | The paper endpoint is `https://paper-api.alpaca.markets` | `alpaca/common/enums.py` lines 21-30, alpaca-py 0.45.0, 2026-12-10 |
| Alpaca paper open to Thai residents with an email only | - | Not verifiable offline | owner check |
| Thai exchange awareness | `BitkubAdapter` stub that refuses to start | ccxt has no Bitkub class, so any adapter would be written from scratch | `ccxt/__init__.py` (no `bitkub` exchange), ccxt 4.5.97, 2026-12-15 |
| Hosting | Your PC, or a VPS in Singapore | kestrel is not latency-sensitive (one decision per bar close) | owner check for any latency or provider-region claim |
| Time | Store UTC, display `Asia/Bangkok` | Bangkok is UTC+7 all year; NYSE opens 21:30 or 20:30 Bangkok time | tzdata 2026f and `pandas_market_calendars` 5.7.1 NYSE schedule, 2026-12-15 |
| Regulatory note | Documented, not enforced | Not verifiable offline | owner check: see the warning below |

## Crypto paper trading

kestrel's safety gate (`src/kestrel/execution/safety.py`) accepts only binance and bybit, and for
each only a hard-coded list of sandbox hosts. After `set_sandbox_mode(True)` it walks every URL the
exchange object will call, and repeats the check before every request.

| Fact | Value | Source |
| --- | --- | --- |
| How ccxt enters sandbox mode | Copies `urls["test"]` over `urls["api"]`; raises `NotSupported` without a test entry | `ccxt/base/exchange.py` lines 3571-3596, ccxt 4.5.97, 2026-12-10 |
| Binance spot testnet host | `testnet.binance.vision` | `ccxt/binance.py` lines 220-233, ccxt 4.5.97, 2026-12-10 |
| Binance futures testnet host | `testnet.binancefuture.com` (allowed by the gate; kestrel trades spot only) | `ccxt/binance.py` lines 220-233, ccxt 4.5.97, 2026-12-10 |
| Binance demo-trading hosts | `demo-api.binance.com` and its futures twins: refused, they are not testnets | `ccxt/binance.py` lines 234-246, ccxt 4.5.97, 2026-12-10 |
| Bybit testnet host | `api-testnet.bybit.com` (ccxt builds `https://api-testnet.{hostname}` with hostname `bybit.com`) | `ccxt/bybit.py` lines 43 and 177-183, ccxt 4.5.97, 2026-12-10 |
| Bybit demo host | `api-demo.bybit.com`: refused | `ccxt/bybit.py` lines 192-198, ccxt 4.5.97, 2026-12-10 |
| OKX demo trading | Host `www.okx.com` (the live host) plus the header `x-simulated-trading: 1`; not supported | `ccxt/okx.py` lines 202, 217-219 and 8029-8035, ccxt 4.5.97, 2026-12-10 |
| Bybit client order id limit | 36 characters (`orderLinkId`) | `ccxt/bybit.py` lines 4161 and 4497, ccxt 4.5.97, 2026-12-10 |
| Binance client order id limit | 36 characters is what kestrel assumes; not stated in ccxt | owner check |
| How testnet balances are refilled | See the [runbook](runbook.md#topping-up-testnet-balances) | owner check |
| The testnets accept requests from a Thai connection | - | owner check |

## Market data

| Fact | Value | Source |
| --- | --- | --- |
| Binance spot OHLCV per request | 1000 bars (500 by default) | `ccxt/binance.py` lines 1690-1694 and 5043-5046, ccxt 4.5.97, 2026-12-10; ccxt cites https://developers.binance.com/en/docs/catalog/core-trading-spot-trading/api/rest-api/market#klines |
| Bybit OHLCV per request | 1000 bars (200 by default when a start time is given) | `ccxt/bybit.py` lines 1407-1411 and 2792-2805, ccxt 4.5.97, 2026-12-10; ccxt cites https://bybit-exchange.github.io/docs/v5/market/kline |
| Kraken OHLC | The latest 720 bars only | `ccxt/kraken.py` lines 536-540, ccxt 4.5.97, 2026-12-10 |
| ccxt rate limits (milliseconds between requests) | Binance 50, Bybit 20, Kraken 1000 | `ccxt/binance.py` line 47, `ccxt/bybit.py` line 42, `ccxt/kraken.py` line 45, ccxt 4.5.97, 2026-12-15 |
| How ccxt reports a block | HTTP 429 becomes `RateLimitExceeded`; 451 and 403 become `ExchangeNotAvailable` | `ccxt/base/exchange.py` lines 255-272, ccxt 4.5.97, 2026-12-10 |
| How far back 1h and 1d history goes on Binance and Bybit | Not in ccxt | owner check |
| Alpaca free equities feed | `iex` (SIP is a paid feed; `delayed_sip` is SIP 15 minutes late) | `alpaca/data/enums.py` lines 56-70, alpaca-py 0.45.0, 2026-12-10 |
| Alpaca data paging and retries | 10 000 bars a page; 429 and 504 retried 3 times, 3 seconds apart | `alpaca/common/rest.py` line 375 and `alpaca/common/constants.py` lines 11-13, alpaca-py 0.45.0, 2026-12-10 |
| Alpaca free-tier request rate | kestrel assumes 200 requests a minute; not in alpaca-py | owner check |
| Alpaca daily history depth (the spec says 2016) | Not in alpaca-py | owner check |
| yfinance from a blocked region | yfinance hides HTTP errors, so a block shows as "no bars" rather than a region error; kestrel uses it for research only and refuses it for live runs | owner check |

When a provider refuses your location, kestrel stops with a readable error instead of a stack
trace: `provider <name> blocked from this region; see docs/thailand.md` (exit code 3). It
recognises HTTP 451, and HTTP 403 with location wording such as "restricted location" or "not
available in your country".

## US equities on Alpaca paper

kestrel accepts exactly one Alpaca trading URL, `https://paper-api.alpaca.markets`, builds the
client with `paper=True`, and re-checks the client's base URL before every order. The live
endpoint `https://api.alpaca.markets` is on kestrel's list of refused URLs.

| Fact | Value | Source |
| --- | --- | --- |
| Paper and live trading URLs | `TRADING_PAPER` is the paper URL above; `TRADING_LIVE` is `https://api.alpaca.markets` | `alpaca/common/enums.py` lines 21-30, alpaca-py 0.45.0, 2026-12-10 |
| The paper client | `TradingClient(api_key, secret_key, paper=True)` uses the paper URL unless `url_override` is given; kestrel never passes one | `alpaca/trading/client.py` lines 53-86, alpaca-py 0.45.0, 2026-12-10 |
| Paper accounts are open worldwide and need only an email | - | owner check |
| Alpaca live brokerage is limited by jurisdiction and KYC | Out of scope: kestrel has no live mode | owner check |
| Pattern-day-trader rule and its error text | kestrel trades equities daily, which stays clear of it | owner check |
| Crypto symbols, fees and minimum order value on Alpaca | kestrel uses its own crypto defaults | owner check |

## Thai exchanges

Bitkub is the Thai-licensed exchange the owner may want for THB pairs later. There is no Bitkub
sandbox, so kestrel ships only a stub, `src/kestrel/execution/bitkub_adapter.py`, whose constructor
raises `NotImplementedError` with the intended read-only interface documented. A real adapter is a
version 2 item.

| Fact | Value | Source |
| --- | --- | --- |
| ccxt support for Bitkub | None in ccxt 4.5.97 | `ccxt/__init__.py`, ccxt 4.5.97, 2026-12-15 |
| Bitkub public API host `api.bitkub.com` | Named in the stub's message; not verifiable offline | owner check |
| Bitkub is the largest Thai-licensed exchange | From the spec | owner check |
| Binance TH is a separately licensed entity with THB pairs and its own API | From the spec | owner check |

## Hosting

The loop makes one decision per bar close and starts five seconds after it, so network latency
does not matter in this version. Run it on your own PC (Windows or Ubuntu) or on a small VPS; the
[runbook](runbook.md#supervision-three-ways) covers systemd, NSSM or Task Scheduler, and Docker
Compose.

| Fact | Value | Source |
| --- | --- | --- |
| A Singapore region (`ap-southeast-1`) has the lowest latency from Thailand to the exchanges | From the spec; irrelevant at one decision per bar | owner check |
| Exchanges accept traffic from the chosen VPS region | Some providers block some cloud regions | owner check: run `kestrel doctor` on the VPS |

## Time zones

kestrel stores every timestamp in UTC and shows them in `display_tz` (default `Asia/Bangkok`;
override with the `KESTREL_DISPLAY_TZ` variable or the config). Bangkok has no daylight saving, so
it is UTC+7 all year, but New York changes its clocks: in 2026 on 8 March and 1 November. The NYSE
regular session therefore moves by an hour in Bangkok time:

| Period in 2026 | New York | NYSE opens (Bangkok) | NYSE closes (Bangkok) | Source |
| --- | --- | --- | --- | --- |
| Until Friday 6 March | EST, UTC-5 | 21:30 | 04:00 the next day | `pandas_market_calendars` 5.7.1 NYSE schedule and tzdata 2026f, 2026-12-15 |
| Monday 9 March to Friday 30 October | EDT, UTC-4 | 20:30 | 03:00 the next day | `pandas_market_calendars` 5.7.1 NYSE schedule and tzdata 2026f, 2026-12-15 |
| From Monday 2 November | EST, UTC-5 | 21:30 | 04:00 the next day | `pandas_market_calendars` 5.7.1 NYSE schedule and tzdata 2026f, 2026-12-15 |
| Early closes, Friday 27 November and Thursday 24 December | EST, UTC-5 | 21:30 | 01:00 the next day | `pandas_market_calendars` 5.7.1 NYSE schedule and tzdata 2026f, 2026-12-15 |

What that means for the loop:

- A daily crypto bar runs from 00:00 to 24:00 UTC, so it closes at 07:00 Bangkok time and the daily
  crypto cycle runs at about 07:00:05. The daily Telegram report follows at 08:00.
- A daily equities bar is stamped with its session date at 00:00 UTC and closes at the NYSE close,
  04:00 or 03:00 Bangkok time the next morning (01:00 on early-close days). kestrel reads the
  exchange calendar, so holidays and early closes need no configuration.
- Alpaca equities orders go out only during regular hours; outside them kestrel refuses with
  `market closed` rather than queue an order for the next session.

## Regulatory note

**This is a warning, not advice.** Thailand's Securities and Exchange Commission (the Thai SEC)
licenses and regulates digital-asset businesses such as exchanges and brokers. A personal research
bot that trades fake money on paper accounts is not a business, and kestrel cannot trade real money
at all. Before any use with real money, by you or for anyone else, check the current rules with the
Thai SEC or a qualified adviser; running a trading bot for other people, or with their money, is a
different matter from running one for yourself. None of this was verifiable from the build
container.

| Claim | Source |
| --- | --- |
| The Thai SEC licenses digital-asset exchanges and brokers | owner check: the SEC's site was not reachable from the build container, 2026-12-15 |
| A personal paper bot needs no licence; operating one for others does | owner check: from the spec, not verified |

## Owner checks, in one list

1. The Binance spot testnet, the Bybit testnet and Alpaca paper accept requests from your Thai
   connection, and from your VPS region if you use one: run `kestrel doctor` on each machine.
2. Alpaca paper accounts are open to you with an email only.
3. How Binance and Bybit testnet balances are refilled, and how an Alpaca paper account is reset.
4. Binance's client order id limit (kestrel sends at most 36 characters from `[A-Za-z0-9_-]`).
5. How far back 1h and 1d history goes on Binance and Bybit; Alpaca's free request rate and
   daily history depth.
6. Bitkub's public API host, and whether a Thai exchange adapter is worth building.
7. The regulatory note above, before any use with real money.
