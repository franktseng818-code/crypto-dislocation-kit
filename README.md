# crypto-dislocation-kit

Two small, dependency-free Python tools for crypto perpetual traders and quants:

1. **Cross-exchange price dislocation monitor**: live mark-price and trade-price dislocation across Binance, Bitget, Bybit and OKX USDT perpetuals, from the [SealedAccord Cross-Exchange Price Dislocation API](https://rapidapi.com/TsengFrank/api/sealedaccord-cross-exchange-price-dislocation-api) (free BASIC tier: 1,000 requests/day) or the public leaderboard.
2. **Zero-lookahead backtest audit CLI**: checks your own OHLCV + signals/trades CSVs for lookahead bias, same-bar stop/target optimism, fee/slippage fragility and dependence on a few outlier trades.

Python 3.9+, standard library only. MIT licensed.

## Install

```bash
git clone https://github.com/franktseng818-code/crypto-dislocation-kit.git
cd crypto-dislocation-kit
pip install -r requirements.txt   # no third-party packages required
python3 -m unittest discover -s tests -v
```

## 1. Dislocation monitor

```bash
# Public leaderboard JSON, no key needed
python3 examples/dislocation_monitor.py --public

# Via RapidAPI (free key from the listing above)
export RAPIDAPI_KEY=your_key_here
python3 examples/dislocation_monitor.py

# Options
python3 examples/dislocation_monitor.py --public --top 5 --min-bps 50
python3 examples/dislocation_monitor.py --public --watch 600          # refresh every 10 min
python3 examples/dislocation_monitor.py --public --json > lb.json     # raw JSON
python3 examples/dislocation_monitor.py --public --severe-exit-code   # exit 3 if a severe (>=50 bps) event is listed
```

Example output (`--public --top 3`, captured 2026-12-19 Taipei time; the window rolls, so yours will differ):

```
================================================================================================
 Observed Price Dislocation  |  source: public leaderboard
 generated: 2026-12-18T19:05:28Z  (5.8 min ago)
 window:    2026-12-17 20:00:00 -> 2026-12-18 19:05:45 UTC   symbols compared: 54
================================================================================================

Venue scoreboard (deviation vs median of the other venues, 5 s buckets)
  venue    | mark p50 mark p95 mark p99  mark max >=50bps/1k | trade p95 trade p99 trade max >=50bps/1k
  binance  |     3.34    25.24    46.41    513.83       7.32 |     26.66     50.48    486.52      10.34
  bitget   |     3.28    33.88    56.43    301.32      17.50 |     38.29     60.88    230.23      22.50
  bybit    |     3.29    28.40    78.93    339.26      29.73 |     30.40     76.39    504.28      33.71
  okx      |     2.81    20.62    50.43    236.32      10.17 |     22.06     59.51    449.99      14.93

Top mark-price deviation events
   #  venue    symbol      time (UTC)                  venue px       ref px   dev bps  dur s  flag
   1  binance  RIVER       2026-12-18 05:15:04.999      1.04192        0.991    513.83     50  SEVERE
   2  binance  POWER       2026-12-18 16:10:59.999     0.115491      0.11996    372.51    190  SEVERE
   3  bybit    POWER       2026-12-18 16:10:59.999      0.12112     0.117146    339.26     35  SEVERE

Top trade-price dislocation events
   #  venue    symbol      time (UTC)                  venue px       ref px   dev bps  dur s  flag
   1  bybit    INIT        2026-12-18 09:23:25.393        0.271      0.25799    504.28     40  SEVERE
   2  binance  INIT        2026-12-18 02:26:08.872      0.27805      0.26515    486.52     30  SEVERE
   3  okx      INIT        2026-12-18 02:26:09.798      0.25616      0.26823    449.99     20  SEVERE

Thresholds: notable >= 15 bps, severe >= 50 bps.
Observed numeric differences between venues; not findings of fault by any exchange. Not financial advice.
```

How dislocation is measured (from the API's methodology):

- Data is aligned to 5-second buckets.
- **Mark deviation**: a venue's mark price vs the median of the *other* venues' marks in the same bucket.
- **Trade dislocation**: a venue's lowest/highest public trade in the bucket vs the median of the other venues' lowest/highest trades.
- Notable ≥ 15 bps, severe ≥ 50 bps. Events are de-duplicated to one per venue, symbol and 5-minute window.

### 5-second buckets for one symbol and hour

```bash
python3 examples/fetch_hour_buckets.py --public --list              # available UTC hours and symbols
python3 examples/fetch_hour_buckets.py --public BTC                 # latest complete hour
python3 examples/fetch_hour_buckets.py --public 20261218_18 ETH --csv eth.csv
RAPIDAPI_KEY=... python3 examples/fetch_hour_buckets.py 20261218_18 SOL
```

Calls `GET /{hour}/{symbol}.json` (`hour` = `YYYYMMDD_HH` UTC) and prints per-venue mark deviation, mark-vs-index divergence and trade excursions for that hour, plus the largest deviations with timestamps. Temporary 5xx responses are retried with backoff.

| Endpoint | Content |
| --- | --- |
| `GET /leaderboard.json` | Rolling ~24 h venue scoreboard, top mark-deviation and trade-dislocation events |
| `GET /index.json` | Available UTC hours and symbols |
| `GET /{hour}/{symbol}.json` | 5-second bucket rows (mark, index, last, trade low/high per venue) |
| `GET /health` | Service status |

Live leaderboard in the browser: <https://sealed-accord.pages.dev/forensics/leaderboard/>

## 2. Zero-lookahead backtest audit

```bash
# Signals mode (default): each signal is filled at the OPEN of the bar after the signal bar
python3 tools/zero_lookahead_audit.py --ohlcv examples/sample_ohlcv.csv --signals examples/sample_signals.csv

# The same signals, but claiming a fill at the signal bar's own close (lookahead)
python3 tools/zero_lookahead_audit.py --ohlcv examples/sample_ohlcv.csv --signals examples/sample_signals_lookahead.csv

# Trades mode: audit the fills your own backtester recorded
python3 tools/zero_lookahead_audit.py --mode trades --ohlcv examples/sample_ohlcv.csv --signals examples/sample_trades_optimistic.csv

# Costs, JSON export, per-trade listing
python3 tools/zero_lookahead_audit.py --ohlcv bars.csv --signals sig.csv --fee-bps 4 --slippage-bps 3 --json report.json --show-trades
```

### Checks

| Check | What it looks for | FAIL when |
| --- | --- | --- |
| `lookahead` | Fills on or before the signal bar: `entry_time` inside the signal bar, or a claimed `entry_price` that only traded on the signal bar | any trade |
| `same_bar_sl_tp` | Bars whose range touches both stop-loss and take-profit, where OHLC cannot tell which came first. Conservative = stop first, optimistic = target first | optimistic expectancy > 0 but conservative ≤ 0 (otherwise WARN) |
| `cost_sensitivity` | Expectancy gross, after 1x costs, after 2x costs (fee + slippage per side, round trip) | expectancy ≤ 0 at 1x, or ≤ 0 at 2x costs |
| `top5_removal` | Expectancy after removing the best 5% of trades (net of 1x costs) | expectancy ≤ 0 without them |
| `sample_size` | Trade count | WARN if fewer than `--min-trades` (default 20) |

Exit code is `0` for PASS / PASS_WITH_WARNINGS and `1` for FAIL (`--strict` makes warnings fail).

### Input formats

OHLCV: `timestamp,open,high,low,close[,volume]`. Timestamps can be ISO-8601 (naive = UTC) or epoch seconds/milliseconds. Timestamps are treated as **bar open times**.

Signals mode: `timestamp,side[,stop_loss,take_profit | stop_loss_pct,take_profit_pct][,max_bars][,exit_time][,entry_time,entry_price]`. `side` is `long`/`short` or `buy`/`sell`. If you add `entry_time`/`entry_price` (the fill your backtest claims), they are checked for lookahead; the simulation itself always re-prices at next-bar open.

Trades mode: `signal_time,entry_time,side,entry_price,exit_price[,exit_time][,stop_loss,take_profit]`.

Stops and targets that gap through are filled at the bar open. Positions still open after `max_bars` (default 48) exit at that bar's close. Overlapping signals are skipped unless `--allow-overlap`.

### Example output: clean next-bar signals

```
========================================================================
 Zero-Lookahead Backtest Audit  v1.0.0   mode=signals
========================================================================
 Bars: 1500  (interval ~60 min)   Signals: 39   Trades evaluated: 39   Skipped: 0
 Entry assumption: open of the bar after the signal bar
 Costs: fee 5 bps + slippage 2 bps per side  -> round trip 0.140% (1x)
------------------------------------------------------------------------
 scenario                           trades  expect/trade    win%     PF
 gross (conservative SL first)          39       +0.504%    53.8   1.73
 gross (optimistic TP first)            39       +0.812%    61.5   2.41
 net 1x costs (conservative)            39       +0.364%    53.8   1.48
 net 2x costs (conservative)            39       +0.224%    51.3   1.27
 net 1x costs, top 5% removed           37       +0.256%    51.4   1.32
------------------------------------------------------------------------
 [PASS] lookahead            0 of 39 trades filled on/before the signal bar
 [WARN] same_bar_sl_tp       3 trades touch SL and TP in the same bar; optimistic vs conservative expectancy gap +0.308% per trade
 [PASS] cost_sensitivity     edge survives 2x costs (+0.364% -> +0.224% per trade)
 [PASS] top5_removal         expectancy without best 2 trade(s): +0.256% per trade; top 5% contribute 10.8% of gross profit
========================================================================
 VERDICT: PASS_WITH_WARNINGS
========================================================================
```

### Example output: injected lookahead

```
========================================================================
 Zero-Lookahead Backtest Audit  v1.0.0   mode=signals
========================================================================
 Bars: 1500  (interval ~60 min)   Signals: 39   Trades evaluated: 39   Skipped: 0
 Entry assumption: open of the bar after the signal bar
 Costs: fee 5 bps + slippage 2 bps per side  -> round trip 0.140% (1x)
------------------------------------------------------------------------
 scenario                           trades  expect/trade    win%     PF
 gross (conservative SL first)          39       +0.504%    53.8   1.73
 gross (optimistic TP first)            39       +0.812%    61.5   2.41
 net 1x costs (conservative)            39       +0.364%    53.8   1.48
 net 2x costs (conservative)            39       +0.224%    51.3   1.27
 net 1x costs, top 5% removed           37       +0.256%    51.4   1.32
------------------------------------------------------------------------
 [FAIL] lookahead            39 of 39 trades use information from the signal bar or later
 [WARN] same_bar_sl_tp       3 trades touch SL and TP in the same bar; optimistic vs conservative expectancy gap +0.308% per trade
 [PASS] cost_sensitivity     edge survives 2x costs (+0.364% -> +0.224% per trade)
 [PASS] top5_removal         expectancy without best 2 trade(s): +0.256% per trade; top 5% contribute 10.8% of gross profit
------------------------------------------------------------------------
 Lookahead violations (first 10):
   row 2 @ 2026-10-02 00:00 UTC: claimed entry_time is on/before the signal bar
   row 3 @ 2026-10-03 08:00 UTC: claimed entry_time is on/before the signal bar
   row 4 @ 2026-10-04 22:00 UTC: claimed entry_time is on/before the signal bar
   row 5 @ 2026-10-06 05:00 UTC: claimed entry_time is on/before the signal bar
   row 6 @ 2026-10-07 22:00 UTC: claimed entry_time is on/before the signal bar
   row 7 @ 2026-10-09 11:00 UTC: claimed entry_time is on/before the signal bar
   row 8 @ 2026-10-11 06:00 UTC: claimed entry_time is on/before the signal bar
   row 9 @ 2026-10-13 06:00 UTC: claimed entry_time is on/before the signal bar
   row 10 @ 2026-10-14 18:00 UTC: claimed entry_time is on/before the signal bar
   row 11 @ 2026-10-16 01:00 UTC: claimed entry_time is on/before the signal bar
========================================================================
 VERDICT: FAIL
========================================================================
```

The bundled sample CSVs are **synthetic** (generated by `examples/generate_samples.py`), included only so the CLI runs out of the box.

### Limits

- Lookahead detection relies on what the CSV records. A signal that was itself computed with future data (for example a centred rolling window or a resample that leaks the next bar) cannot be seen from timestamps alone.
- Same-bar stop/target ordering needs lower-timeframe or tick data to resolve; this tool reports the conservative/optimistic gap instead.
- Single instrument, 1x notional, no funding. It audits execution assumptions, not strategy logic.

## Independent audit service

If you want a full audit of a strategy (lookahead, execution assumptions, costs, robustness) with a written report, see the [sample zero-lookahead audit report](https://sealed-accord.pages.dev/services/sample-audit/) and [SealedAccord services](https://sealed-accord.pages.dev/services/).

## Data disclaimer

Dislocation figures are observed numeric differences between venues in recorded public market data. They are not findings of fault, error or manipulation by any exchange. Not financial or legal advice.

## License

[MIT](LICENSE)
