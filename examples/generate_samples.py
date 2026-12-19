#!/usr/bin/env python3
"""Regenerate the bundled sample CSVs (deterministic, SYNTHETIC data).

The bars are simulated, not real market data. They exist only so the audit CLI
has something to run on out of the box.

Writes:
  sample_ohlcv.csv               1-hour synthetic bars
  sample_signals.csv             clean signals: decided on the bar close, filled at the next bar open
  sample_signals_lookahead.csv   same signals, but each claims a fill at the signal bar's own close
                                 (entry_time == signal time) -> lookahead
  sample_trades_optimistic.csv   completed trades whose backtest assumed take-profit first
                                 whenever one bar touched both stop-loss and take-profit
"""
import csv
import os
import random
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
FMT = "%Y-%m-%d %H:%M:%S"


def build_bars():
    rng = random.Random(7)
    start = datetime(2026, 10, 1, tzinfo=timezone.utc)
    bars = []
    price = 100.0
    trend = 1
    since_switch = 0
    next_signal_in = 0
    i = 0
    while len(bars) < 1500:
        since_switch += 1
        if since_switch > rng.randint(60, 110):
            trend = -trend
            since_switch = 0
        o = price
        burst = 0.0
        if next_signal_in <= 0 and rng.random() < 0.08:
            burst = 0.012 * trend
            next_signal_in = 30
        next_signal_in -= 1
        c = o * (1 + rng.gauss(0.0012 * trend, 0.006) + burst)
        h = max(o, c) * (1 + abs(rng.gauss(0, 0.003)))
        l = min(o, c) * (1 - abs(rng.gauss(0, 0.003)))
        bars.append([start + timedelta(hours=i), o, h, l, c])
        price = c
        i += 1
    return rng, bars


def main():
    rng, bars = build_bars()
    n = len(bars)

    # Breakout signals computed from data up to and including bar i (its close).
    signals = []
    i = 24
    while i < n - 40:
        hh = max(b[2] for b in bars[i - 24:i])
        ll = min(b[3] for b in bars[i - 24:i])
        side = 1 if bars[i][4] > hh else (-1 if bars[i][4] < ll else 0)
        if side:
            signals.append((i, side))
            entry = bars[i + 1][1]
            if rng.random() < 0.15:  # wide bar that touches both SL (-1.5%) and TP (+2.5%)
                j = i + 1 + rng.randint(0, 3)
                bars[j][2] = max(bars[j][2], entry * 1.03)
                bars[j][3] = min(bars[j][3], entry * 0.97)
            i += 30
        i += 1

    for b in bars:  # keep OHLC consistent
        b[2] = max(b[2], b[1], b[4])
        b[3] = min(b[3], b[1], b[4])

    def dump(name, header, rows):
        with open(os.path.join(HERE, name), "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(header)
            w.writerows(rows)

    dump("sample_ohlcv.csv", ["timestamp", "open", "high", "low", "close", "volume"],
         [[t.strftime(FMT), f"{o:.4f}", f"{h:.4f}", f"{l:.4f}", f"{c:.4f}", rng.randint(800, 5000)]
          for t, o, h, l, c in bars])

    side_word = lambda s: "long" if s == 1 else "short"
    dump("sample_signals.csv", ["timestamp", "side", "stop_loss_pct", "take_profit_pct", "max_bars"],
         [[bars[i][0].strftime(FMT), side_word(s), "1.5", "2.5", "24"] for i, s in signals])

    dump("sample_signals_lookahead.csv",
         ["signal_time", "entry_time", "side", "stop_loss_pct", "take_profit_pct", "max_bars", "entry_price"],
         [[bars[i][0].strftime(FMT), bars[i][0].strftime(FMT), side_word(s), "1.5", "2.5", "24",
           f"{bars[i][4]:.4f}"] for i, s in signals])

    # Trades mode: filled at next open, exited at TP/SL; whenever a bar touched both,
    # the backtest recorded the take-profit (optimistic assumption).
    rows = []
    for i, side in signals:
        e = i + 1
        entry = bars[e][1]
        sl = entry * (1 - side * 0.015)
        tp = entry * (1 + side * 0.025)
        exit_idx, exit_px = None, None
        for j in range(e, min(n, e + 24)):
            h, l = bars[j][2], bars[j][3]
            hit_sl = l <= sl if side == 1 else h >= sl
            hit_tp = h >= tp if side == 1 else l <= tp
            if hit_tp:  # optimistic: TP wins ties
                exit_idx, exit_px = j, tp
                break
            if hit_sl:
                exit_idx, exit_px = j, sl
                break
        if exit_idx is None:
            exit_idx = min(n - 1, e + 23)
            exit_px = bars[exit_idx][4]
        rows.append([bars[i][0].strftime(FMT), bars[e][0].strftime(FMT), bars[exit_idx][0].strftime(FMT),
                     side_word(side), f"{entry:.4f}", f"{exit_px:.4f}", f"{sl:.4f}", f"{tp:.4f}"])
    dump("sample_trades_optimistic.csv",
         ["signal_time", "entry_time", "exit_time", "side", "entry_price", "exit_price", "stop_loss", "take_profit"],
         rows)
    print(f"bars={n} signals={len(signals)}")


if __name__ == "__main__":
    main()
