# Knowledge base

The facts and failure modes kestrel is designed around, each with a short worked example. Where an
example has numbers, they were produced by this codebase on 2026-12-15 on the quickstart's
synthetic bars (five random-walk symbols, daily, 2022-01-01 to 2025-12-31) unless stated
otherwise; you can reproduce them from a fresh `kestrel init` folder. Nothing here is financial
advice. The [glossary](#glossary) is at the end.

## Why most trading bots fail

### Lookahead bias

**What it is.** Using information from bar `t+1` to decide at bar `t`. Common sources: computing an
indicator on the whole series and then slicing it, filling an order at the close of the bar that
produced it, and prices adjusted with splits that had not happened yet.

**Defence.** Features are computed causally and declare their lookback; the engine decides at a
bar's close and fills at the next bar's open; a static scan bans backward-looking pandas calls in
`features/`; and the validation suite runs a lookahead audit (addition I3) on every strategy.
`fill_at: this_close` exists for diagnostics only and stamps a warning banner on the report.

**Worked example.** A deliberately leaky strategy that holds every symbol whose *next* close is
higher, run through the normal engine on the quickstart bars, reaches a Sharpe ratio of 10.95 and
turns 100 000 into about 523 million, with a worst drawdown of 5.5%. The real `sma_cross` on the
same bars has a Sharpe of 0.31. The lookahead audit (addition I3) re-runs a strategy on bars cut
off after each of 20 sample dates (10 in quick mode), and again with the later bars scaled by 1.37,
and fails it if any earlier target weight changes: the leaky strategy fails at its first cut,
2022-02-01, while `sma_cross` passes all 20. Lookahead does not always flatter, it only makes the
numbers wrong: filling `sma_cross` at the decision bar's close instead of the next open moved its
Sharpe from 0.309 to 0.303.

### Survivorship bias

**What it is.** A universe chosen today contains only survivors. A static list of today's top 20
coins, backtested from 2020, ignores every coin that died on the way.

**Defence.** kestrel's universes are static lists, which is a known limitation: each file carries
an `as_of` date and a `note` saying so, and point-in-time universes are a version 2 item.

**Worked example.** Two of the five quickstart symbols lost money over the period (-49.6% and
-70.3% buy and hold). Dropping them with hindsight, as a universe chosen today would, lifts
`sma_cross` from a Sharpe of 0.31 to 0.43, its return from 19.5% to 28.0%, and its worst drawdown
from -40.4% to -33.0%, without changing a line of the strategy.

### Overfitting and selection bias

**What it is.** Try 200 parameter sets and report the best. The winner's Sharpe is partly skill and
partly the luck of being the maximum of many noisy estimates.

**Defence.** The deflated Sharpe ratio, fed with the real number of variants tried; walk-forward
analysis; the sensitivity surface; embargoed cross-validation. The trial ledger (addition I1)
records every backtest, sweep point and validation per strategy in `state/ledger.db`, so the
deflated Sharpe reads how many variants you actually tried instead of trusting a flag.

**Worked example.** A 48-point sweep of `sma_cross` (`fast` 5 to 30 in steps of 5, `slow` 30 to
100 in steps of 10):

```shell
# PowerShell and bash
uv run kestrel sweep --config configs/quickstart_synthetic.yaml --param fast=5:30:5 --param slow=30:100:10
# => sweep sma_cross
```

The best pair, `fast` 30 and `slow` 50, has a Sharpe of 0.63 against a median of 0.35 across the
grid. Taken alone, its probability of beating zero is 0.897. Validated after the sweep, its
deflated Sharpe is 0.731 (47 valid trials in the ledger), below the 0.90 fail line. Passing
`--n-trials 1` does not help: the ledger counts 47, overrides the smaller number and logs
`n_trials_understated`. `kestrel trials reset --strategy sma_cross --yes` clears the count, and
warns that the deflated Sharpe gets less strict; use it only when the earlier trials no longer
apply.

### Ignoring costs

**What it is.** Fees, spread, slippage and market impact turn many positive backtests negative.

**The 0.1% arithmetic.** A crypto taker fee of 0.10% on a strategy that turns its whole book over
once a day costs 365 x 0.10% = 36.5% of equity a year. Compounded, `(1 - 0.001) ** 365 = 0.694`:
30.6% of the account gone to fees, before slippage, and twice that if each daily turn is a sale
and a purchase.

**Defence.** Realistic default costs (10 basis points per fill for crypto, 2 for equities, plus
slippage), fees reported as a share of gross profit, and the cost stress check (addition I2),
which re-runs the backtest with fees and slippage doubled and fails a strategy whose Sharpe changes
sign.

**Worked example.** The quickstart `sma_cross` at four fee levels, everything else unchanged:

| Fee per fill | Sharpe | Total return | Fees paid | Fees as a share of gross profit |
| --- | --- | --- | --- | --- |
| 0 bps | 0.39 | 29.2% | 0 | 0% |
| 10 bps (default) | 0.31 | 19.5% | 6 260 | 21.5% |
| 20 bps | 0.23 | 11.2% | 12 044 | 45.6% |
| 40 bps | 0.07 | -3.8% | 22 434 | 104.0% |

At the default costs the cost stress check takes the Sharpe from 0.31 to 0.19: still positive, so
it passes. `boll_revert` does not survive it: its 0.05 becomes -0.01, which is a `fail`.

### Liquidity

**What it is.** A backtest can buy 10% of a day's volume at the opening price. A real order that
size moves the price against you, or does not fill.

**Defence.** Each order fills at most `backtest.max_participation` (5%) of the previous bar's
volume; the rest is cancelled and logged, never carried. Slippage is
`min(cap, base + impact_k * notional / dollar volume)` with `base` 5 bps, `impact_k` 0.1 and a
50 bps cap, measured on the previous bar so the fill cannot see its own bar's volume (D19).

**Worked example**, from kestrel's fill model at the default settings, a price of 100 and a
previous bar of 10 000 units (a dollar volume of 1 000 000):

| Order | Filled | Slippage | Fill price | Fee | Cancelled |
| --- | --- | --- | --- | --- | --- |
| Buy 100 units | 100 | 5 + 0.1 x 10 000 / 1 000 000 = 15 bps | 100.15 | 10.02 | 0 |
| Buy 1 000 units | 500 (5% of 10 000) | 5 + 50 = 55 bps, capped at 50 bps | 100.50 | 50.25 | 500 |

### Regime dependence

**What it is.** A trend strategy fitted on a bull market looks brilliant and dies in the next bear
market.

**Defence.** Every report breaks performance down by regime (price above or below its 200-bar
average; volatility tercile), and walk-forward windows cross regimes.

**Worked example.** The quickstart `sma_cross`, split by regime label:

| Regime | Bars | Sharpe | Return over those bars |
| --- | --- | --- | --- |
| Price above its 200-bar average | 593 | 2.24 | +136.1% |
| Price below its 200-bar average | 669 | -1.26 | -42.0% |
| Low volatility (lowest tercile) | 576 | 1.11 | +41.4% |
| Middle volatility | 380 | 0.50 | +10.1% |
| High volatility (top tercile) | 236 | -0.22 | -5.4% |

The overall Sharpe of 0.31 hides one strategy that works in rising markets and one that loses in
falling ones. A regime label needs history (200 bars for the trend label, 270 for the
volatility label), which is why each group of rows covers fewer than the 1 461 bars.

### Operational failure

**What it is.** The bot crashes at 3 am, restarts, and buys again.

**Defence.** Every order carries a deterministic client order id, so a retry after a timeout finds
the existing order instead of sending a second; every cycle reconciles with the broker before it
acts; every cycle is one SQLite transaction; a lock stops a second instance; and the parity monitor
(addition I4) runs a shadow backtest step on each cycle's bars and alerts if the live targets
differ. Rehearsals (addition I5) and the heartbeat with its dead-man alert (addition I6) let you
exercise and watch all of it.

**Worked example.** The order for `sma_cross` buying BTC/USDT on the bar of 2026-12-15 has the
canonical id `kst-sma_cross-BTC-USDT-20261215T000000-0` (40 characters). Binance and Bybit accept
36, so the adapter sends `kst-sma_cross-BTC-U-bb623aeed27a1c57`, a readable prefix plus 16
characters of its SHA-256; Alpaca accepts the canonical id unchanged. The mapping is deterministic,
so after a restart the stored canonical id still matches what the broker reports. The live loop's
crash tests kill a cycle after each of its seven steps and inside the final transaction, then
restart it: every restart leaves a consistent book and replays nothing.

## Why linear regression on prices does not work

Short-horizon returns are close to white noise; realistic out-of-sample R-squared for return
prediction is in the low thousandths. A model that fits well in sample is fitting noise.

**Worked example.** On the first quickstart symbol, an ordinary least-squares regression of the
next day's log return on the previous five days' returns explains 0.63% of the variance in the
first half of the data (727 days) and -0.54% in the second half (728 days): worse than predicting
the first half's average return. Regressing the price on yesterday's price instead gives an
R-squared of 0.992, which only says that tomorrow's price is close to today's (the slope is 0.994).

Regression and gradient boosting earn their place where there is persistent structure:
cross-sectional ranking (which asset is relatively stronger, the job of `xs_rank`), regime
classification, and volatility forecasting. Even there the signal is small: `xs_rank`'s purged
cross-validated rank correlation on the quickstart averages 0.011. Deep sequence models on raw
prices are out of scope for this reason, not for lack of compute.

## Validation methods

Each method below runs in `kestrel validate` (full mode) and, with fewer windows and resamples, in
the quick validation that `kestrel backtest` attaches by default. The numbers are from the full
validation of the quickstart `sma_cross`, verdict `fail`:

![Terminal output of kestrel validate on the quickstart config: the metrics table, verdict fail, and its four reasons](img/validate_terminal.png)

**Walk-forward analysis.** The bars from the first tradable bar to the end are cut into
`n_windows + 1` slices (6 windows by default, rolling or anchored). Each window is tuned on its
in-sample slice (by Sharpe, when a grid is given) and scored on the following out-of-sample slice,
so the out-of-sample slices tile the period without overlap. kestrel reports the out-of-sample
Sharpe per window, `OOS/IS = mean(OOS Sharpe) / mean(IS Sharpe)` and the fraction of windows with a
positive out-of-sample return. Below 0.3 fails, below 0.5 is a caution. Quickstart: in-sample mean
0.16, out-of-sample mean 0.63, four of six windows positive (the six out-of-sample Sharpes run from
-0.77 to 2.81, which is what luck looks like).

**Purged k-fold cross-validation with embargo** (López de Prado). For time-ordered samples whose
labels look `h` bars ahead, each contiguous test fold `[t0, t1]` drops from training every sample
`i` whose label window overlaps it (`i <= t1` and `i + h >= t0`: the purge), and the `h` samples
after the fold (`t1 < i <= t1 + h`: the embargo). With 100 samples, 5 folds and `h = 5`, the third
fold tests samples 40 to 59 and trains on 70: samples 35 to 39 are purged and 60 to 64 embargoed.
`xs_rank` reports its out-of-fold rank correlation this way.

**Deflated Sharpe ratio** (Bailey and López de Prado, 2014). With per-bar Sharpe `SR`, `T`
returns, skew `g3` and kurtosis `g4` (not excess), `Z` the standard normal distribution, `N`
trials whose Sharpes have variance `V`, and `gamma` Euler's constant:

```text
PSR(SR*) = Z( (SR - SR*) * sqrt(T - 1) / sqrt(1 - g3 * SR + (g4 - 1) / 4 * SR^2) )
E[max SR] = sqrt(V) * ( (1 - gamma) * Zinv(1 - 1/N) + gamma * Zinv(1 - 1/(N e)) )
DSR = PSR(E[max SR])
```

The paper's own example (100 trials, an annualised Sharpe of 2.5 on 1 250 daily returns, skew -3,
kurtosis 10) gives 0.900397 in kestrel's implementation: after 100 trials a 2.5 Sharpe is only
about 90% likely to be real. Below 0.90 fails, below 0.95 is a caution. The trial ledger (I1)
supplies `N`, and `V` once at least five trials exist. Quickstart: 0.73 with one trial.

**Parameter sensitivity.** Up to three numeric parameters are moved by plus and minus 20%: a 3 by
3 grid over the first two plus the third alone, 11 points in full mode (a five-point star in quick
mode). A real edge is a plateau; an overfit one is a spike, flagged when a neighbour keeps less
than 50% of the centre's Sharpe. Quickstart: the centre (`fast` 10, `slow` 30) has 0.31, the
neighbour (`fast` 8, `slow` 24) only 0.04, or 13%: a sharp peak.

**Monte Carlo trade shuffle.** The order of trades is luck. kestrel shuffles the round-trip profits
1 000 times and reports the 5th-percentile and median maximum drawdown, and the probability of
ruin: of reaching `risk.max_drawdown` (15%). Above 5% is a caution. Quickstart: the 5th-percentile
drawdown is -32.1%, the median -20.7%, and 90.6% of the shuffles reach -15%.

**Block bootstrap.** Returns are resampled in contiguous blocks of 20 bars, keeping their
autocorrelation, 1 000 times, for a 95% confidence interval on the Sharpe ratio. An interval that
includes zero is a caution. Quickstart: -0.65 to 1.32.

**Cost stress (I2).** The backtest is re-run with fees and every slippage term doubled. A Sharpe
that falls below half of the base is a caution; one that changes sign fails. See
[Ignoring costs](#ignoring-costs).

**Lookahead audit (I3).** See [Lookahead bias](#lookahead-bias).

**Overfit pattern.** Two checks catch a memorised strategy that the others can miss. Implausible:
a Sharpe above 5, or a hit rate above 90% over at least 30 round trips. Memorised: on
block-resampled price paths the median Sharpe keeps less than 25% of an original Sharpe above 1.0.
The overfit test fixture, a lookup table of the best in-sample days, scores a Sharpe of 13.0 and
would pass the deflated Sharpe, walk-forward and bootstrap checks on their own; it fails as both
implausible and memorised (from the validation lane's recorded run, `docs/handoff/03a.md`).

**The verdict.** `fail` when any check fails: fewer than 30 round trips, a deflated Sharpe below
0.90, OOS/IS below 0.3, no out-of-sample edge, an implausible or memorised result, a lookahead
mismatch, or a cost-stress sign change. `caution` when any check is marginal. `pass` otherwise.
Fail reasons are listed first, each with its number and threshold. On 20 random walks traded with
coin-flip signals the verdict was never `pass`; on a planted, regime-switching drift it was.

## Market mechanics the code must respect

| Topic | Crypto | US equities | Source |
| --- | --- | --- | --- |
| Hours | 24/7; bar boundaries in UTC | NYSE 09:30 to 16:00 New York time, with early closes and holidays, read from the exchange calendar | `pandas_market_calendars` 5.7.1 NYSE schedule, 2026-12-15 |
| Annualisation | 365 bars a year for daily bars, 8 760 for hourly | 252 for daily bars, 1 638 for hourly | `src/kestrel/config.py` `annualisation_factor`, 2026-12-15 |
| kestrel's default costs | 10 bps per fill, plus slippage | 2 bps per fill (a half-spread; no commission) | `src/kestrel/config.py` `FeeConfig` and `SlippageConfig`, 2026-12-15 |
| Venue fees | Maker and taker fees typically 0.02% to 0.1%; testnets mimic them | Commission-free on retail APIs; the cost is the spread and order-flow effects | owner check: from the spec, not verifiable offline |
| Lot rules | Minimum notional, step size and tick size per market from `load_markets` | Whole shares, or fractional market orders; a $1 minimum on Alpaca | owner check for the Alpaca minimum; the crypto rules come from ccxt `load_markets` when you fetch real fixtures |
| Settlement | Instant | T+1 since May 2024, which affects cash available for re-buying on paper too | owner check: from the spec, not verifiable offline |
| Pattern day trader | Not applicable | Four or more day trades in five business days with under $25 000 equity restricts a margin account; paper accounts simulate it. kestrel's equities config rebalances daily to stay clear | owner check: from the spec, not verifiable offline |
| Shorting | Perpetual futures; out of scope | Needs margin and a borrow; out of scope | kestrel spec section 2 (`docs/SPEC.md`), 2026-11-05 |
| Data gaps | Exchange outages leave missing bars; a gap raises a `DataError` unless `data.allow_gaps` is set | Halts and delistings; daily gaps are checked against the NYSE calendar | `src/kestrel/data/schema.py`, 2026-12-15 |

## Access from Thailand

The spec lists which exchanges serve Thai users, which run testnets, which hold a Thai licence,
and who may open an Alpaca paper account. The build could not reach any provider, so those claims
were checked against the installed SDKs where possible and otherwise left as owner checks:
[thailand.md](thailand.md) has each one with its source and date.

## Risk vocabulary

Notation from `reporting/metrics.py`: `E_i` is equity at bar `i`'s close, `r_i = E_i / E_(i-1) - 1`
the per-bar returns, `C_0` the initial cash and `A` the bars per year. The last column is the
quickstart `sma_cross` (default quick run).

| Term | Means | Formula in kestrel | Quickstart |
| --- | --- | --- | --- |
| CAGR | Compound annual growth | `(E_last / E_0) ** (A / (n - 1)) - 1` | 4.56% |
| Volatility | Annualised standard deviation of returns | `std(r, ddof=1) * sqrt(A)` | 23.0% |
| Sharpe ratio | Return per unit of risk, risk-free rate 0 | `mean(r) / std(r, ddof=1) * sqrt(A)` | 0.31 |
| Sortino ratio | Return per unit of downside risk | `mean(r) / sqrt(mean(min(r, 0) ** 2)) * sqrt(A)` | 0.44 |
| Max drawdown | Worst fall from a running peak | `min(E_i / max(E_0 .. E_i) - 1)` | -40.4% |
| Drawdown duration | Longest run of bars below a previous peak | count of consecutive bars with drawdown below 0 | 989 bars |
| Calmar ratio | Growth per unit of worst loss | `CAGR / abs(max drawdown)` | 0.11 |
| Exposure | Average share of equity in positions | `mean(market value_i / E_i)` | 60.5% |
| Turnover | How often the book is traded, per year | `(buys + sells) / 2 / mean(E) / ((n - 1) / A)` | 9.05 |
| Hit rate | Share of winning round trips | `wins / round trips` (FIFO matched) | 59.4% |
| Profit factor | Gross wins over gross losses | `sum(win PnL) / abs(sum(loss PnL))`; none when there are no losses | 1.07 |
| Fees share | How much of the gross profit fees took | `fees / abs(E_last - C_0 + fees + slippage)` | 21.5% |
| Volatility targeting | Sizing each position so the book aims at a target volatility | `risk.sizing: vol_target`: weight `(target_vol / n) / vol_i`, capped | not used by the quickstart |
| Kelly fraction | The bet size that maximises long-run growth if the edge were known exactly; documented, not implemented | `f* = mean(r) / var(r)` | 1.34 (it would lever up 1.34 times on an edge that may be noise, which is why kestrel does not use it) |
| Value at risk | A loss level exceeded on only 5% of days; documented, not implemented | historical: the negative of the 5th percentile of daily returns | 1.90% of equity on one day |

The quickstart ran in the default record mode, so risk breaches are recorded, not enforced: it
breached the 3% daily-loss limit 13 times and the 15% drawdown limit 5 times. With
`kestrel backtest --enforce-halts` each breach would flatten the book as the live loop does.

## Reading list

- Marcos López de Prado, *Advances in Financial Machine Learning* (2018). Purged cross-validation,
  the embargo and labelling: most backtest errors are leaks of the future into training.
- David H. Bailey and Marcos López de Prado, "The Deflated Sharpe Ratio: Correcting for Selection
  Bias, Backtest Overfitting and Non-Normality" (2014). A Sharpe ratio means little until you know
  how many were tried.
- David H. Bailey, Jonathan Borwein, Marcos López de Prado and Qiji Jim Zhu, "Pseudo-Mathematics
  and Financial Charlatanism" (2014). With enough trials, an excellent in-sample backtest is close
  to guaranteed and close to worthless.
- Ernest P. Chan, *Quantitative Trading* (2008, second edition 2021). The practical pitfalls:
  lookahead, survivorship, costs and over-fitting, from someone who has paid for them.
- Narasimhan Jegadeesh and Sheridan Titman, "Returns to Buying Winners and Selling Losers:
  Implications for Stock Market Efficiency" (1993). Cross-sectional momentum in US stocks over
  three to twelve months: the effect `xs_rank` looks for.
- Tobias J. Moskowitz, Yao Hua Ooi and Lasse Heje Pedersen, "Time Series Momentum" (2012). An
  asset's own past return predicts its future return across asset classes: the idea behind trend
  rules such as `sma_cross`.
- Andrew W. Lo and A. Craig MacKinlay, "When Are Contrarian Profits Due to Stock Market
  Overreaction?" (1990). Short-term reversal profits come partly from cross-asset lead and lag,
  not only overreaction: a caution for mean-reversion rules such as `boll_revert`.
- Yukun Liu and Aleh Tsyvinski, "Risks and Returns of Cryptocurrency" (2021). Crypto returns load
  on crypto-specific factors such as momentum and investor attention, not on stock-market factors.
- Campbell R. Harvey, Yan Liu and Heqing Zhu, "... and the Cross-Section of Expected Returns"
  (2016). Hundreds of published factors, most of them false discoveries: a new signal needs a much
  higher bar than a t-statistic of 2.
- Provider documentation: the ccxt manual, the Alpaca API reference and the
  `pandas_market_calendars` documentation. kestrel's provider facts were read from the installed
  SDKs instead; see [thailand.md](thailand.md).

## Glossary

| Term | Meaning here |
| --- | --- |
| Bar | One OHLCV candle; `ts` is its open time in UTC |
| Target weight | Fraction of equity a strategy wants in a symbol, 0 to 1 |
| Cycle | One scheduled pass of the live loop at a bar close |
| Reconcile | Replace local state with the broker's positions and balances |
| Halt | Flatten everything and stop trading until resumed |
| Paper | A broker-simulated account with fake money and real prices |
| Sandbox or testnet | An exchange's separate fake-money environment |
| Walk-forward | Sequential train-then-test windows across time |
| Embargo | A gap after a test fold so labels cannot leak |
| Deflated Sharpe | Sharpe adjusted for how many things you tried |
| Regime | A labelled market state (trend or chop, high or low volatility) |
| Universe | The list of symbols a strategy may trade |
| Round trip | A buy matched first-in, first-out with the sell that closes it; hit rate and profit factor count these, not fills |
| Trial | One distinct parameter set tried for a strategy, recorded in the trial ledger |
| Verdict | `pass`, `caution` or `fail` from the validation suite, with its reasons |
| Quick validation | The lighter validation `kestrel backtest` attaches by default; `kestrel run` needs a full one |
| Run id | `<strategy>-<market>-<start>-<end>-<config hash>`, the name of a run's report folder |
| Config fingerprint | A SHA-256 over the whole resolved config; verdicts and the run gate are keyed by it |
| Rehearsal | The live loop replayed offline on a simulated clock and the mock broker (`kestrel run --rehearse`) |
| Parity drift | Live targets that differ from a backtest of the same bars (I4) |
| Heartbeat | The file the loop rewrites after every cycle, for supervisors and the dead-man alert (I6) |
| Lookahead | Using information a decision could not have had at the time |
| Survivorship bias | Testing only on assets that survived to the day the universe was chosen |
| Slippage | The difference between the reference price and the price actually paid |
| Basis point (bp) | One hundredth of a percent: 10 bps is 0.10% |
