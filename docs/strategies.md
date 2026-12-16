# Strategies

One page per reference strategy: the hypothesis, the parameters, the markets it should and should
not suit, and how it fails. Then the feature families a strategy can use, and how to write your
own. Terms are defined in the [glossary](KNOWLEDGE_BASE.md#glossary).

## Read this first

The three reference strategies exist to exercise the system: a trend rule, a mean-reversion rule
with time exits and a regime filter, and a machine-learning ranker with walk-forward retraining.
They are not recommendations, and nothing on this page is financial advice. Expect the validation
layer to mark most of them `caution` or `fail` on real data. That is the correct outcome: a
strategy earns a `pass` only when its edge survives selection, costs, resampling and time.

On the quickstart's synthetic random walk all three fail, each for its own reasons. These are the
quick verdicts that `kestrel backtest` attaches by default (run on 2026-12-15 in a fresh
`kestrel init` folder, daily bars from 2022-01-01 to 2025-12-31, five symbols):

| Strategy | Sharpe | Total return | Max drawdown | Round trips | Quick verdict and first reason |
| --- | --- | --- | --- | --- | --- |
| `sma_cross` | 0.31 | 19.5% | -40.4% | 404 | `fail`: deflated Sharpe probability 0.73, below 0.90 |
| `boll_revert` | 0.05 | 0.5% | -6.7% | 21 | `fail`: only 21 round trips, below the minimum of 30 |
| `xs_rank` | 0.60 | 58.5% | -33.9% | 222 | `fail`: deflated Sharpe probability 0.88, below 0.90 |

To reproduce one line, and to read the full list of reasons:

```shell
# PowerShell and bash
uv run kestrel backtest --config configs/quickstart_synthetic.yaml --strategy boll_revert
# => boll_revert: boll_revert-crypto-20220101-20251231-c7490f51
uv run kestrel strategies list
# => strategies
```

Every parameter table below is generated from the strategy's own schema by
`uv run python scripts/checks/04c.py --write`, so it cannot drift from the code; the check fails if
it does. `uv run kestrel strategies schema <name>` prints the same schema as JSON. The ranges in
the tables are what the code accepts; the sane ranges in the text are where the idea still makes
sense on daily bars.

## sma_cross

**Hypothesis.** Prices trend: an asset whose short moving average sits above its long one tends to
keep rising for a while. Hold every symbol whose fast simple moving average is strictly above its
slow one, at equal weight, and nothing else.

**Behaviour.** Long when `SMA(fast) > SMA(slow)`; a tie or a missing value takes no position. When
more symbols qualify than `max_positions` allows, the widest relative spreads are kept. Features:
`sma_<fast>` and `sma_<slow>`, so warm-up is `slow` bars per symbol. No state to restore.

<!-- generated:params:sma_cross -->

| Parameter | Type | Default | Allowed range | What it does |
| --- | --- | --- | --- | --- |
| `fast` | integer | `20` | 2 to 200 | Fast SMA window in bars |
| `slow` | integer | `50` | 3 to 400 | Slow SMA window in bars; must exceed fast |
| `max_positions` | integer | `20` | 1 to 200 | Cap on simultaneous longs; the widest fast-over-slow spreads are kept |

<!-- /generated:params:sma_cross -->

**Sane ranges.** `fast` 5 to 50 and `slow` 20 to 200, with `slow` at least twice `fast`; closer
windows cross on noise. `max_positions` up to the size of the universe.

**Where it should work.** Long, persistent trends with few reversals: the crypto bull markets of
the reference period, or a single strongly trending stock. On the quickstart its return splits
cleanly by trend regime: a Sharpe of 2.24 on bars where the price was above its 200-bar average,
and -1.26 on bars below it.

**Where it should not.** Sideways, choppy markets, where every crossing is a whipsaw that pays fees
twice. Sharp V-shaped reversals, where both averages lag. As a long-only rule it is flat, not short,
in a bear market, so it protects capital at best.

**Known failure modes.**

- Turnover and fees: on the quickstart it turns the book over about nine times a year, and fees
  take 21.5% of its gross profit. The no-trade band (`risk.rebalance_band`, 0.02) already cut the
  trade count from 3 666 to 542.
- Crypto symbols move together, so five equal-weight longs are close to one bet, and equal weight
  ignores that some symbols are far more volatile than others.
- The parameter surface is a sharp peak on the quickstart: one neighbouring parameter pair keeps
  only 13% of the centre's Sharpe. A real trend edge would show a plateau.

## boll_revert

**Hypothesis.** Short-term overreactions revert: a close below the lower Bollinger band with a low
RSI is more often followed by a bounce back towards the mean than by further falls, at least when
volatility is not extreme.

**Behaviour.** Enter long when the close is below the lower band and the Wilder RSI is below
`rsi_entry`. Exit at the middle band, or once `max_hold_bars` bars have closed after the entry bar,
whichever comes first; an exit and a fresh entry on the same bar resolve to flat. When the
volatility regime filter is on, entries are blocked in the high-volatility tercile and while the
regime is unknown. Free slots go to the lowest RSI first; each position gets
`weight_per_position`. The bar counters are strategy state and survive a restart.

<!-- generated:params:boll_revert -->

| Parameter | Type | Default | Allowed range | What it does |
| --- | --- | --- | --- | --- |
| `window` | integer | `20` | 5 to 200 | Bollinger window in bars |
| `k` | number | `2.0` | above 0 to 5 | Band width in population standard deviations |
| `rsi_window` | integer | `14` | 2 to 100 | Wilder RSI window in bars |
| `rsi_entry` | number | `30.0` | above 0, below 100 | Enter only when RSI is below this |
| `max_hold_bars` | integer | `10` | 1 to 200 | Time exit: flat once this many bars have closed after the entry bar |
| `max_positions` | integer | `5` | 1 to 50 | Cap on simultaneous positions |
| `weight_per_position` | number | `0.2` | above 0 to 1 | Target weight per position; weight_per_position * max_positions &lt;= 1 |
| `disable_in_high_vol` | boolean | `true` | true or false | Skip entries when the volatility regime is high (tercile 2) or unknown |
| `vol_regime_window` | integer | `20` | 5 to 200 | Volatility window of the regime filter in bars |
| `vol_regime_lookback` | integer | `250` | 20 to 1000 | Trailing bars the volatility tercile is ranked over |

<!-- /generated:params:boll_revert -->

**Sane ranges.** `window` 10 to 50, `k` 1.5 to 3.0, `rsi_window` 7 to 21, `rsi_entry` 20 to 35,
`max_hold_bars` 5 to 20 on daily bars. Keep `weight_per_position * max_positions` at or below 1
(kestrel refuses more). `vol_regime_lookback` of about a year of bars (250 daily) keeps the
terciles stable.

**Where it should work.** Range-bound markets with stable, moderate volatility, and liquid
instruments where a dip is noise rather than news.

**Where it should not.** Trending markets, where a close below the lower band is the start of a
move, not the end of one ("catching a falling knife"). Crashes, which the volatility filter is
there to sit out.

**Known failure modes.**

- Too few trades to judge: on the quickstart it made 21 round trips in four years, under the 30
  the verdict needs, so it fails before any other check matters.
- Thin edges: its quickstart Sharpe of 0.05 turns negative when fees and slippage double, which
  the cost stress check reports as a `fail`.
- Long warm-up: the regime filter needs `vol_regime_window + vol_regime_lookback` bars (270 by
  default) before the first entry is allowed.

## xs_rank

**Hypothesis.** Relative strength persists across assets: ranking a universe by recent momentum,
volatility and volume carries some information about which assets will do relatively better over
the next few weeks. The model ranks; it does not forecast prices.

**Behaviour.** A LightGBM regressor predicts the cross-sectional rank of each symbol's
`horizon`-bar forward return from 16 registry features: returns over 5, 20 and 60 bars, volatility
over 20 and 60 bars, the volume z-score, and the per-timestamp rank and z-score of the momentum and
volatility columns. It trains only on samples whose labels ended before the decision bar, with an
embargo of `horizon` bars, so no label overlaps the bar being decided. It retrains every
`retrain_every` decision bars, rebalances every `rebalance_every`, and holds the top `top_k` names
at `1 / top_k` each. Each fold's model and a JSON note go to `artifacts/models/<run_id>/` and are
reloaded after a restart. It needs the `ml` extra: `uv sync --extra ml`, or
`pip install 'kestrel[ml]'` for a wheel.

<!-- generated:params:xs_rank -->

| Parameter | Type | Default | Allowed range | What it does |
| --- | --- | --- | --- | --- |
| `horizon` | integer | `20` | 1 to 120 | Label horizon in bars; also the embargo between the last training label and the decision bar |
| `retrain_every` | integer | `60` | 5 to 1000 | Retrain cadence in decision bars; the model is frozen in between |
| `rebalance_every` | integer | `5` | 1 to 250 | Rebalance cadence in decision bars (5 = weekly on daily bars) |
| `top_k` | integer | `5` | 1 to 100 | Hold the top-k predicted names, each at weight 1/top_k (the rest is cash) |
| `min_train_bars` | integer | `250` | 50 to 5000 | Bars of history each symbol needs (after feature warm-up) before it trades |
| `n_estimators` | integer | `200` | 10 to 2000 | Boosting rounds per model |
| `learning_rate` | number | `0.05` | above 0 to 1 | Shrinkage applied to each boosting round |
| `num_leaves` | integer | `15` | 2 to 255 | Maximum leaves per tree |
| `seed` | integer | `42` | 0 to 2,147,483,647 | LightGBM seed; a second seed source next to backtest.seed, which does not reach the model |
| `model_dir` | string | `"artifacts/models"` | 1 to 260 characters | Folder for booster files; each run writes to &lt;model_dir&gt;/&lt;run_id&gt;/ |

<!-- /generated:params:xs_rank -->

**Sane ranges.** `horizon` 5 to 40 bars; `retrain_every` at least `horizon` (60 to 120 on daily
bars); `rebalance_every` between 1 and `horizon`; `top_k` well below the universe size, or the
model selects nothing (with the default `top_k` of 5, the five-symbol quickstart universe holds
every name, so selection only shows with more symbols or a smaller `top_k`); `min_train_bars` 250
to 1 000; `learning_rate` 0.01 to 0.1 with `n_estimators` 100 to 500; `num_leaves` 7 to 31.

**Where it should work.** Wide universes (20 symbols or more) with real dispersion between assets,
and periods where relative momentum persists.

**Where it should not.** Small universes, where ranking is close to holding everything; markets
where everything moves together, so the ranks are noise; regime breaks, where the last 250 bars
teach the wrong lesson.

**Known failure modes.**

- Weak signal: the purged k-fold rank correlation (information coefficient) on the quickstart
  averages 0.011, with folds from -0.021 to 0.051. That is what noise looks like, and on real data
  a good cross-sectional signal is rarely much stronger.
- Overfitting through the hyperparameters: every change of `n_estimators`, `num_leaves` or
  `learning_rate` is another trial, and the trial ledger counts it against the deflated Sharpe.
- Speed: quick validation on the 20-symbol spec workload takes about 66 seconds, because each
  walk-forward window retrains the model.
- Resolved, 2026-12-15: an earlier build reported a lookahead-audit failure for `xs_rank` on the
  quickstart bars. It was not a lookahead. The strategy could not be deep-copied, so the audit
  compared one window's targets with another's (defect D28). The audit now passes on 20 cuts, and
  the reset path never let a model see later data.

## Feature families

A strategy names the features it needs in `requires`, for example `sma_20` or `boll_20_2`.
Every feature is computed causally: a value at bar `t` uses data up to and including bar `t`'s
close, and each family declares its lookback so the engine can warm up each symbol. Recursive
families (exponential smoothing) also get a settling allowance. This table is generated from the
registry, the same data `uv run kestrel features list` prints:

<!-- generated:features -->

| Family | Example | Lookback (bars) | Recursive | What it computes |
| --- | --- | --- | --- | --- |
| `adx` | `adx_14` | 70 | yes | Average directional index (Wilder) |
| `boll` | `boll_20_2` | 20 | no | Bollinger bands: mid, upper, lower (population std) |
| `dollar_volume` | `dollar_volume` | 1 | no | Bar notional traded: close * volume |
| `ema` | `ema_20` | 60 | yes | Exponential moving average of close (span n, adjust=False) |
| `macd` | `macd_12_26_9` | 105 | yes | MACD line, signal and histogram |
| `ret` | `ret_20` | 21 | no | Simple return over n bars |
| `ret_log` | `ret_log_20` | 21 | no | Log return over n bars |
| `rsi` | `rsi_14` | 57 | yes | Relative strength index (Wilder) |
| `sma` | `sma_20` | 20 | no | Simple moving average of close |
| `trend_regime` | `trend_regime_200` | 200 | no | 1 when close is above its n-bar SMA, else 0 |
| `vol` | `vol_20` | 21 | no | Rolling volatility of 1-bar log returns, annualised by bars per year |
| `vol_regime` | `vol_regime_20_250` | 270 | no | Volatility tercile (0 low, 1 mid, 2 high) of vol_n within its trailing m bars |
| `volz` | `volz_20` | 20 | no | Z-score of volume against its rolling mean (population std) |
| `zscore` | `zscore_20` | 20 | no | Z-score of close against its rolling mean (population std) |

<!-- /generated:features -->

Default parameters: `adx` 14, `boll` 20 and 2, `macd` 12, 26 and 9, `rsi` 14, `trend_regime` 200,
`vol_regime` 20 and 250. Families without a default (`sma`, `ema`, `ret`, `vol`, `zscore` and
others) always take their window in the name.

## Writing your own

1. Copy `src/kestrel/_templates/strategy_template.py` to `src/kestrel/strategies/<name>.py`,
   rename the class, and set a unique `name`.
2. Add `<name>` to the import line in `src/kestrel/strategies/__init__.py`. There is no plugin
   loader; the import registers the class.
3. Give every parameter a `description` and a range (`ge`, `le`, `gt` or `lt`): the CLI prints
   them and validates YAML before a run. `kestrel strategies schema <name>` lists any gaps on
   stderr.
4. Keep `on_bar` deterministic: no clock, no unseeded randomness, no input or output that changes
   a decision. Return weights in `[0, 1]` whose positive sum is at most 1; omitted symbols mean 0.
   A negative weight is clamped to 0 and counted as a clamped short.
5. If the strategy keeps state between bars, return plain JSON types from `state()` and restore
   them exactly in `load_state()`, or a restarted paper loop will behave differently.
6. Add a `params_by_name.<name>` block to the configs you use, then backtest, validate, and
   rehearse it.

```shell
# PowerShell and bash
uv run kestrel features list
# => features (parameters and outputs with --json)
uv run kestrel strategies schema sma_cross
# => {
```

The validation suite includes a lookahead audit that re-runs your strategy on truncated and
perturbed bars and fails it if an earlier decision changes; see
[KNOWLEDGE_BASE.md](KNOWLEDGE_BASE.md#lookahead-bias).
