#!/usr/bin/env python3
"""Zero-Lookahead Backtest Audit.

Audits a strategy's OHLCV bars plus its signals (or completed trades) CSV for:

  1. Same-bar entry / signal lookahead violations
  2. Conservative vs optimistic same-bar stop-loss / take-profit execution gap
  3. Gross vs 1x vs 2x fee+slippage expectancy decay
  4. Top-5% outlier trade removal survival test

and prints a PASS/FAIL report. Standard library only (pandas is used if installed,
but not required).

Execution model
---------------
A signal computed from bar t is only known once bar t has closed. The earliest
fill a real order can get is therefore the OPEN of bar t+1. Any fill recorded on
bar t (or earlier) is flagged as lookahead.

Signals mode (default): each signal row is simulated forward.
Trades mode (--mode trades): the strategy's own entry/exit fills are audited.
"""
from __future__ import annotations

import argparse
import bisect
import csv
import json
import math
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone

__version__ = "1.0.0"

LONG_WORDS = {"long", "buy", "1", "+1", "l", "b"}
SHORT_WORDS = {"short", "sell", "-1", "s"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def parse_time(value: str) -> float:
    """Return epoch milliseconds from epoch s/ms/us or ISO-8601 text."""
    v = (value or "").strip()
    if not v:
        raise ValueError("empty timestamp")
    try:
        x = float(v)
        if x > 1e17:      # nanoseconds
            return x / 1e6
        if x > 1e14:      # microseconds
            return x / 1e3
        if x > 1e11:      # milliseconds
            return x
        return x * 1000.0  # seconds
    except ValueError:
        pass
    iso = v.replace("Z", "+00:00").replace(" UTC", "+00:00")
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
                    "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
            try:
                dt = datetime.strptime(v, fmt)
                break
            except ValueError:
                continue
        else:
            raise ValueError(f"unrecognised timestamp: {value!r}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp() * 1000.0


def fmt_time(ms: float) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def to_float(value, default=None):
    if value is None:
        return default
    s = str(value).strip()
    if s == "" or s.lower() in {"nan", "none", "null", "na"}:
        return default
    return float(s)


def norm_side(value: str) -> int:
    s = str(value).strip().lower()
    if s in LONG_WORDS:
        return 1
    if s in SHORT_WORDS:
        return -1
    raise ValueError(f"unrecognised side: {value!r} (use long/short or buy/sell)")


def lower_keys(row: dict) -> dict:
    return {(k or "").strip().lower(): v for k, v in row.items()}


def pick(row: dict, *names):
    for n in names:
        if n in row and str(row[n]).strip() != "":
            return row[n]
    return None


def read_csv(path: str) -> list[dict]:
    with open(path, newline="", encoding="utf-8-sig") as fh:
        sample = fh.read(4096)
        fh.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        return [lower_keys(r) for r in csv.DictReader(fh, dialect=dialect)]


def median(xs):
    xs = sorted(xs)
    n = len(xs)
    if n == 0:
        return None
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

@dataclass
class Bars:
    t: list
    o: list
    h: list
    l: list
    c: list
    step_ms: float = 0.0

    def __len__(self):
        return len(self.t)

    def index_at_or_before(self, ms: float):
        """Index of the bar whose open time is <= ms (None if before first bar)."""
        i = bisect.bisect_right(self.t, ms + 1e-6) - 1
        return i if i >= 0 else None

    def index_exact(self, ms: float):
        i = bisect.bisect_left(self.t, ms - 1e-6)
        if i < len(self.t) and abs(self.t[i] - ms) < 1.0:
            return i
        return None


def load_bars(path: str) -> Bars:
    rows = read_csv(path)
    if not rows:
        raise SystemExit(f"error: {path} has no rows")
    recs = []
    for r in rows:
        ts = pick(r, "timestamp", "time", "datetime", "date", "open_time", "ts", "t")
        if ts is None:
            raise SystemExit("error: OHLCV CSV needs a timestamp column "
                             "(timestamp/time/datetime/open_time)")
        try:
            recs.append((parse_time(ts),
                         to_float(pick(r, "open", "o")),
                         to_float(pick(r, "high", "h")),
                         to_float(pick(r, "low", "l")),
                         to_float(pick(r, "close", "c"))))
        except ValueError as e:
            raise SystemExit(f"error: bad OHLCV row {r}: {e}")
    recs = [x for x in recs if None not in x[1:]]
    recs.sort(key=lambda x: x[0])
    dedup = {}
    for x in recs:
        dedup[x[0]] = x
    recs = [dedup[k] for k in sorted(dedup)]
    bars = Bars([x[0] for x in recs], [x[1] for x in recs], [x[2] for x in recs],
                [x[3] for x in recs], [x[4] for x in recs])
    if len(bars) > 1:
        diffs = [bars.t[i + 1] - bars.t[i] for i in range(len(bars) - 1)]
        bars.step_ms = median(diffs)
    return bars


@dataclass
class Signal:
    row: int
    signal_ms: float
    side: int
    sl: float | None = None
    tp: float | None = None
    sl_pct: float | None = None
    tp_pct: float | None = None
    max_bars: int | None = None
    exit_ms: float | None = None
    entry_price: float | None = None
    entry_ms: float | None = None
    exit_price: float | None = None


def load_signals(path: str, mode: str, default_max_bars) -> list[Signal]:
    rows = read_csv(path)
    out = []
    for n, r in enumerate(rows, start=2):
        ts = pick(r, "signal_time", "signal_timestamp", "timestamp", "time",
                  "datetime", "entry_time", "open_time", "ts")
        side = pick(r, "side", "direction", "signal", "position")
        if ts is None or side is None:
            raise SystemExit(f"error: signals row {n} needs timestamp and side columns")
        try:
            sig = Signal(row=n, signal_ms=parse_time(ts), side=norm_side(side))
        except ValueError as e:
            raise SystemExit(f"error: signals row {n}: {e}")
        sig.sl = to_float(pick(r, "stop_loss", "sl", "stop", "stop_price"))
        sig.tp = to_float(pick(r, "take_profit", "tp", "target", "target_price", "tp1"))
        sig.sl_pct = to_float(pick(r, "stop_loss_pct", "sl_pct"))
        sig.tp_pct = to_float(pick(r, "take_profit_pct", "tp_pct"))
        mb = to_float(pick(r, "max_bars", "hold_bars", "timeout_bars"))
        sig.max_bars = int(mb) if mb else default_max_bars
        et = pick(r, "exit_time", "close_time")
        if et is not None:
            sig.exit_ms = parse_time(et)
        sig.entry_price = to_float(pick(r, "entry_price", "entry", "fill_price", "price"))
        ent = pick(r, "entry_time", "fill_time")
        # In trades mode entry_time is the fill time; in signals mode a separate
        # signal timestamp column must exist for entry_time to mean fill time.
        if ent is not None and (mode == "trades" or pick(r, "signal_time", "signal_timestamp") is not None):
            sig.entry_ms = parse_time(ent)
        sig.exit_price = to_float(pick(r, "exit_price", "exit", "close_price"))
        out.append(sig)
    return out


# ---------------------------------------------------------------------------
# Simulation
# ---------------------------------------------------------------------------

@dataclass
class Trade:
    row: int
    side: int
    signal_ms: float
    entry_idx: int
    entry_price: float
    exit_idx: int
    exit_price_cons: float
    exit_price_opt: float
    reason_cons: str
    reason_opt: str
    same_bar_ambiguity: bool = False
    entry_price_unverifiable: bool = False
    lookahead: list = field(default_factory=list)

    def ret(self, which: str) -> float:
        px = self.exit_price_cons if which == "cons" else self.exit_price_opt
        return self.side * (px / self.entry_price - 1.0)


def resolve_levels(sig: Signal, entry: float):
    sl, tp = sig.sl, sig.tp
    if sl is None and sig.sl_pct is not None:
        sl = entry * (1 - sig.side * sig.sl_pct / 100.0)
    if tp is None and sig.tp_pct is not None:
        tp = entry * (1 + sig.side * sig.tp_pct / 100.0)
    return sl, tp


def simulate_exit(bars: Bars, start_idx: int, entry: float, side: int, sl, tp,
                  last_idx: int):
    """Walk bars from start_idx to last_idx inclusive.

    Returns (cons_exit, cons_reason, cons_idx, opt_exit, opt_reason, opt_idx, ambiguous).
    Gap handling: if a bar opens beyond SL/TP the fill is the open (worse/better).
    """
    ambiguous = False
    cons = opt = None
    for i in range(start_idx, last_idx + 1):
        o, h, l = bars.o[i], bars.h[i], bars.l[i]
        if side == 1:
            hit_sl = sl is not None and l <= sl
            hit_tp = tp is not None and h >= tp
            sl_fill = min(o, sl) if sl is not None else None   # gap down -> open
            tp_fill = max(o, tp) if tp is not None else None   # gap up -> open
        else:
            hit_sl = sl is not None and h >= sl
            hit_tp = tp is not None and l <= tp
            sl_fill = max(o, sl) if sl is not None else None
            tp_fill = min(o, tp) if tp is not None else None
        if hit_sl and hit_tp:
            ambiguous = True
            cons = (sl_fill, "SL(same-bar both)", i)
            opt = (tp_fill, "TP(same-bar both)", i)
            break
        if hit_sl:
            cons = opt = (sl_fill, "SL", i)
            break
        if hit_tp:
            cons = opt = (tp_fill, "TP", i)
            break
    if cons is None:
        reason = "timeout" if last_idx < len(bars) - 1 else "end_of_data"
        cons = opt = (bars.c[last_idx], reason, last_idx)
    return cons[0], cons[1], cons[2], opt[0], opt[1], opt[2], ambiguous


def last_bar_for(bars: Bars, entry_idx: int, sig: Signal) -> int:
    last = len(bars) - 1
    if sig.max_bars:
        last = min(last, entry_idx + sig.max_bars - 1)
    if sig.exit_ms is not None:
        j = bars.index_at_or_before(sig.exit_ms)
        if j is not None:
            last = min(last, j)
    return max(last, entry_idx)


def audit_signals_mode(bars: Bars, signals: list[Signal], allow_overlap: bool):
    trades, skipped = [], []
    busy_until = -1
    for sig in sorted(signals, key=lambda s: s.signal_ms):
        s_idx = bars.index_at_or_before(sig.signal_ms)
        if s_idx is None:
            skipped.append((sig.row, "signal before first bar"))
            continue
        # If the timestamp is a bar close (not an open) align to the bar it closed.
        if bars.index_exact(sig.signal_ms) is None and s_idx + 1 < len(bars) and \
                abs(bars.t[s_idx + 1] - sig.signal_ms) < 1.0:
            s_idx += 1
        entry_idx = s_idx + 1
        if entry_idx >= len(bars):
            skipped.append((sig.row, "no bar after signal (cannot fill)"))
            continue
        if not allow_overlap and entry_idx <= busy_until:
            skipped.append((sig.row, "overlaps an open trade"))
            continue
        entry = bars.o[entry_idx]
        flags = []
        unverifiable = False
        # Claimed fill on the signal bar (or earlier) = lookahead.
        if sig.entry_ms is not None:
            e_idx = bars.index_at_or_before(sig.entry_ms)
            if e_idx is not None and e_idx <= s_idx:
                flags.append("claimed entry_time is on/before the signal bar")
        if sig.entry_price is not None:
            # Price evidence only counts when the claimed price was NOT tradable on
            # the fill bar (continuous markets have next open == signal close).
            tol = 1e-9 * max(1.0, abs(entry))
            tradable_on_fill_bar = bars.l[entry_idx] - tol <= sig.entry_price <= bars.h[entry_idx] + tol
            if abs(entry - sig.entry_price) > tol and not tradable_on_fill_bar:
                sb_lo, sb_hi = bars.l[s_idx], bars.h[s_idx]
                if abs(sig.entry_price - bars.c[s_idx]) <= tol:
                    flags.append("claimed entry_price equals the signal bar close and was not tradable on the next bar")
                elif sb_lo - tol <= sig.entry_price <= sb_hi + tol:
                    flags.append("claimed entry_price only reachable inside the signal bar")
                else:
                    unverifiable = True
            elif abs(entry - sig.entry_price) > tol:
                unverifiable = True
        sl, tp = resolve_levels(sig, entry)
        last = last_bar_for(bars, entry_idx, sig)
        cpx, crs, cidx, opx, ors, oidx, amb = simulate_exit(bars, entry_idx, entry, sig.side, sl, tp, last)
        tr = Trade(sig.row, sig.side, sig.signal_ms, entry_idx, entry, cidx, cpx, opx, crs, ors,
                   amb, unverifiable, flags)
        trades.append(tr)
        busy_until = max(cidx, oidx)
    return trades, skipped


def audit_trades_mode(bars: Bars, signals: list[Signal]):
    trades, skipped = [], []
    for sig in signals:
        if sig.entry_price is None:
            skipped.append((sig.row, "missing entry_price"))
            continue
        fill_ms = sig.entry_ms if sig.entry_ms is not None else sig.signal_ms
        e_idx = bars.index_at_or_before(fill_ms)
        if e_idx is None:
            skipped.append((sig.row, "entry before first bar"))
            continue
        flags = []
        if sig.entry_ms is not None:
            s_idx = bars.index_at_or_before(sig.signal_ms)
            if s_idx is not None and bars.index_exact(sig.signal_ms) is None and s_idx + 1 < len(bars) \
                    and abs(bars.t[s_idx + 1] - sig.signal_ms) < 1.0:
                s_idx += 1  # timestamp is a bar close time
            # A fill is lookahead unless it happens at/after the signal bar's close,
            # i.e. at/after the next bar opens.
            if s_idx is not None and sig.entry_ms < bars.t[s_idx] + bars.step_ms - 1.0:
                flags.append("entry filled before the signal bar closed")
        # Fill price plausibility on the entry bar
        lo, hi = bars.l[e_idx], bars.h[e_idx]
        tol = 1e-9 * max(1.0, abs(sig.entry_price))
        if not (lo - tol <= sig.entry_price <= hi + tol):
            flags.append("entry_price outside the entry bar's high/low range")
        if sig.exit_price is None:
            skipped.append((sig.row, "missing exit_price"))
            continue
        x_idx = e_idx
        if sig.exit_ms is not None:
            j = bars.index_at_or_before(sig.exit_ms)
            x_idx = max(e_idx, j if j is not None else e_idx)
        sl, tp = resolve_levels(sig, sig.entry_price)
        amb = False
        cons_px = opt_px = sig.exit_price
        cons_r = opt_r = "reported"
        if sl is not None or tp is not None:
            last = x_idx
            cpx, crs, cidx, opx, ors, oidx, amb = simulate_exit(bars, e_idx, sig.entry_price, sig.side, sl, tp, last)
            # Conservative: if the replay shows the stop was reachable, assume it.
            if crs.startswith("SL"):
                cons_px, cons_r = cpx, crs
            if ors.startswith("TP"):
                opt_px, opt_r = opx, ors
            elif crs.startswith("SL") and not amb:
                opt_px, opt_r = cpx, crs
        trades.append(Trade(sig.row, sig.side, sig.signal_ms, e_idx, sig.entry_price, x_idx,
                            cons_px, opt_px, cons_r, opt_r, amb, False, flags))
    return trades, skipped


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

def stats(returns):
    n = len(returns)
    if n == 0:
        return {"trades": 0, "expectancy_pct": None, "total_pct": None, "win_rate_pct": None,
                "profit_factor": None}
    wins = [r for r in returns if r > 0]
    losses = [-r for r in returns if r < 0]
    pf = (sum(wins) / sum(losses)) if losses else (math.inf if wins else None)
    # compounded total (non-overlapping, 1x notional)
    eq = 1.0
    for r in returns:
        eq *= (1.0 + r)
    return {
        "trades": n,
        "expectancy_pct": 100.0 * sum(returns) / n,
        "total_pct": 100.0 * (eq - 1.0),
        "win_rate_pct": 100.0 * len(wins) / n,
        "profit_factor": pf,
    }


def run_audit(bars: Bars, signals: list[Signal], args) -> dict:
    if args.mode == "trades":
        trades, skipped = audit_trades_mode(bars, signals)
    else:
        trades, skipped = audit_signals_mode(bars, signals, args.allow_overlap)

    cost1 = 2.0 * (args.fee_bps + args.slippage_bps) / 1e4   # round trip

    cons = [t.ret("cons") for t in trades]
    opt = [t.ret("opt") for t in trades]
    cons_1x = [r - cost1 for r in cons]
    cons_2x = [r - 2 * cost1 for r in cons]
    opt_1x = [r - cost1 for r in opt]

    # Top 5% removal on conservative net-of-1x-cost returns
    n = len(cons_1x)
    k = max(1, math.ceil(0.05 * n)) if n else 0
    order = sorted(range(n), key=lambda i: cons_1x[i], reverse=True)
    removed = set(order[:k])
    survivors = [r for i, r in enumerate(cons_1x) if i not in removed]
    top_share = None
    pos_sum = sum(r for r in cons_1x if r > 0)
    if pos_sum > 0:
        top_share = 100.0 * sum(max(cons_1x[i], 0) for i in removed) / pos_sum

    lookahead = [{"row": t.row, "signal_time_utc": fmt_time(t.signal_ms), "issues": t.lookahead}
                 for t in trades if t.lookahead]
    ambiguous = [t for t in trades if t.same_bar_ambiguity]
    unverifiable = [t for t in trades if t.entry_price_unverifiable]

    s_cons, s_opt = stats(cons), stats(opt)
    s_g = s_cons
    s_1x, s_2x = stats(cons_1x), stats(cons_2x)
    s_surv = stats(survivors)

    checks = []

    def add(name, status, detail):
        checks.append({"check": name, "status": status, "detail": detail})

    if not trades:
        add("data", "FAIL", "no trades could be evaluated")
    add("lookahead", "FAIL" if lookahead else "PASS",
        f"{len(lookahead)} of {len(trades)} trades use information from the signal bar or later"
        if lookahead else f"0 of {len(trades)} trades filled on/before the signal bar")
    if unverifiable:
        add("entry_price_check", "WARN",
            f"{len(unverifiable)} claimed entry prices differ from next-bar open; "
            "audit re-priced them at next-bar open")

    gap = None
    if s_opt["expectancy_pct"] is not None and s_cons["expectancy_pct"] is not None:
        gap = s_opt["expectancy_pct"] - s_cons["expectancy_pct"]
    if ambiguous:
        if s_opt["expectancy_pct"] > 0 >= s_cons["expectancy_pct"]:
            st = "FAIL"
        else:
            st = "WARN"
        add("same_bar_sl_tp", st,
            f"{len(ambiguous)} trades touch SL and TP in the same bar; optimistic vs conservative "
            f"expectancy gap {gap:+.3f}% per trade")
    else:
        add("same_bar_sl_tp", "PASS", "no bar touched both SL and TP")

    e1, e2 = s_1x["expectancy_pct"], s_2x["expectancy_pct"]
    if e1 is None:
        add("cost_sensitivity", "FAIL", "no trades")
    elif e1 <= 0:
        add("cost_sensitivity", "FAIL", f"expectancy after 1x costs is {e1:+.3f}% per trade")
    elif e2 <= 0:
        add("cost_sensitivity", "FAIL", f"expectancy turns negative at 2x costs ({e2:+.3f}% per trade)")
    elif e2 < 0.5 * e1:
        add("cost_sensitivity", "WARN", f"2x costs remove more than half the edge ({e1:+.3f}% -> {e2:+.3f}%)")
    else:
        add("cost_sensitivity", "PASS", f"edge survives 2x costs ({e1:+.3f}% -> {e2:+.3f}% per trade)")

    es = s_surv["expectancy_pct"]
    if es is None:
        add("top5_removal", "FAIL", "not enough trades")
    elif e1 is not None and e1 > 0 and es <= 0:
        add("top5_removal", "FAIL",
            f"removing the best {k} trade(s) turns expectancy from {e1:+.3f}% to {es:+.3f}%")
    elif es <= 0:
        add("top5_removal", "FAIL", f"expectancy without top {k} trade(s) is {es:+.3f}%")
    else:
        add("top5_removal", "PASS",
            f"expectancy without best {k} trade(s): {es:+.3f}% per trade"
            + (f"; top 5% contribute {top_share:.1f}% of gross profit" if top_share is not None else ""))
    if n < args.min_trades:
        add("sample_size", "WARN", f"only {n} trades (< {args.min_trades}); statistics are weak")

    verdict = "FAIL" if any(c["status"] == "FAIL" for c in checks) else \
        ("PASS_WITH_WARNINGS" if any(c["status"] == "WARN" for c in checks) else "PASS")
    if args.strict and verdict == "PASS_WITH_WARNINGS":
        verdict = "FAIL"

    return {
        "tool": "zero_lookahead_audit",
        "version": __version__,
        "mode": args.mode,
        "verdict": verdict,
        "bars": len(bars),
        "bar_interval_minutes": bars.step_ms / 60000.0 if bars.step_ms else None,
        "signals": len(signals),
        "trades_evaluated": len(trades),
        "skipped": [{"row": r, "reason": why} for r, why in skipped],
        "assumptions": {
            "entry": "open of the bar after the signal bar" if args.mode == "signals" else "reported entry",
            "fee_bps_per_side": args.fee_bps,
            "slippage_bps_per_side": args.slippage_bps,
            "round_trip_cost_pct_1x": 100 * cost1,
            "same_bar_sl_tp": "conservative = SL first, optimistic = TP first",
            "default_max_bars": args.max_bars,
        },
        "results": {
            "gross_conservative": s_g,
            "gross_optimistic": s_opt,
            "net_1x_cost_conservative": s_1x,
            "net_2x_cost_conservative": s_2x,
            "net_1x_cost_optimistic": stats(opt_1x),
            "net_1x_cost_without_top5pct": s_surv,
            "same_bar_ambiguous_trades": len(ambiguous),
            "lookahead_violations": lookahead,
        },
        "checks": checks,
        "trades": [{
            "row": t.row, "side": "long" if t.side == 1 else "short",
            "signal_time_utc": fmt_time(t.signal_ms),
            "entry_time_utc": fmt_time(bars.t[t.entry_idx]),
            "entry_price": t.entry_price,
            "exit_conservative": t.exit_price_cons, "reason_conservative": t.reason_cons,
            "exit_optimistic": t.exit_price_opt, "reason_optimistic": t.reason_opt,
            "return_conservative_pct": 100 * t.ret("cons"),
            "return_optimistic_pct": 100 * t.ret("opt"),
            "lookahead": t.lookahead,
        } for t in trades],
    }


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def fnum(x, digits=3, suffix="%"):
    if x is None:
        return "   n/a"
    if isinstance(x, float) and math.isinf(x):
        return "   inf"
    return f"{x:+.{digits}f}{suffix}"


def print_report(rep: dict, show_trades: bool):
    line = "=" * 72
    print(line)
    print(f" Zero-Lookahead Backtest Audit  v{rep['version']}   mode={rep['mode']}")
    print(line)
    iv = rep["bar_interval_minutes"]
    print(f" Bars: {rep['bars']}" + (f"  (interval ~{iv:g} min)" if iv else "")
          + f"   Signals: {rep['signals']}   Trades evaluated: {rep['trades_evaluated']}"
          + f"   Skipped: {len(rep['skipped'])}")
    a = rep["assumptions"]
    print(f" Entry assumption: {a['entry']}")
    print(f" Costs: fee {a['fee_bps_per_side']:g} bps + slippage {a['slippage_bps_per_side']:g} bps per side"
          f"  -> round trip {a['round_trip_cost_pct_1x']:.3f}% (1x)")
    print("-" * 72)
    r = rep["results"]
    print(f" {'scenario':<34}{'trades':>7}{'expect/trade':>14}{'win%':>8}{'PF':>7}")
    for label, key in (("gross (conservative SL first)", "gross_conservative"),
                       ("gross (optimistic TP first)", "gross_optimistic"),
                       ("net 1x costs (conservative)", "net_1x_cost_conservative"),
                       ("net 2x costs (conservative)", "net_2x_cost_conservative"),
                       ("net 1x costs, top 5% removed", "net_1x_cost_without_top5pct")):
        s = r[key]
        wr = f"{s['win_rate_pct']:.1f}" if s["win_rate_pct"] is not None else "n/a"
        pf = s["profit_factor"]
        pfs = "n/a" if pf is None else ("inf" if math.isinf(pf) else f"{pf:.2f}")
        print(f" {label:<34}{s['trades']:>7}{fnum(s['expectancy_pct']):>14}{wr:>8}{pfs:>7}")
    print("-" * 72)
    for c in rep["checks"]:
        print(f" [{c['status']:<4}] {c['check']:<20} {c['detail']}")
    lv = r["lookahead_violations"]
    if lv:
        print("-" * 72)
        print(" Lookahead violations (first 10):")
        for v in lv[:10]:
            print(f"   row {v['row']} @ {v['signal_time_utc']} UTC: " + "; ".join(v["issues"]))
    if rep["skipped"]:
        reasons = {}
        for s in rep["skipped"]:
            reasons[s["reason"]] = reasons.get(s["reason"], 0) + 1
        print(" Skipped: " + ", ".join(f"{v} x {k}" for k, v in reasons.items()))
    if show_trades:
        print("-" * 72)
        for t in rep["trades"]:
            print(f"  row {t['row']:>4} {t['side']:<5} entry {t['entry_time_utc']} @ {t['entry_price']:.6g}"
                  f"  cons {t['return_conservative_pct']:+.3f}% ({t['reason_conservative']})"
                  f"  opt {t['return_optimistic_pct']:+.3f}% ({t['reason_optimistic']})")
    print(line)
    print(f" VERDICT: {rep['verdict']}")
    print(line)


def build_parser():
    p = argparse.ArgumentParser(
        prog="zero_lookahead_audit.py",
        description="Audit a backtest's OHLCV + signals/trades CSV for lookahead bias, same-bar "
                    "SL/TP optimism, cost fragility and outlier concentration.")
    p.add_argument("--ohlcv", required=True, help="OHLCV CSV (timestamp,open,high,low,close[,volume])")
    p.add_argument("--signals", required=True,
                   help="signals CSV (timestamp,side[,stop_loss,take_profit,...]) or trades CSV "
                         "(signal_time,entry_time,side,entry_price,exit_price[,exit_time,stop_loss,take_profit]) in --mode trades")
    p.add_argument("--mode", choices=["signals", "trades"], default="signals",
                   help="signals: simulate next-bar-open entries (default); trades: audit reported fills")
    p.add_argument("--fee-bps", type=float, default=5.0, help="fee per side in bps (default 5)")
    p.add_argument("--slippage-bps", type=float, default=2.0, help="slippage per side in bps (default 2)")
    p.add_argument("--max-bars", type=int, default=48,
                   help="max holding bars if a signal has no max_bars/exit_time (default 48; 0 = unlimited)")
    p.add_argument("--allow-overlap", action="store_true",
                   help="signals mode: evaluate overlapping signals instead of skipping them")
    p.add_argument("--min-trades", type=int, default=20, help="warn below this trade count (default 20)")
    p.add_argument("--strict", action="store_true", help="treat WARN as FAIL")
    p.add_argument("--show-trades", action="store_true", help="print every evaluated trade")
    p.add_argument("--json", metavar="PATH", help="also write the full report as JSON ('-' for stdout)")
    p.add_argument("--version", action="version", version=__version__)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.max_bars == 0:
        args.max_bars = None
    bars = load_bars(args.ohlcv)
    if len(bars) < 3:
        raise SystemExit("error: need at least 3 OHLCV bars")
    signals = load_signals(args.signals, args.mode, args.max_bars)
    rep = run_audit(bars, signals, args)
    if args.json == "-":
        print(json.dumps(rep, indent=2, default=str))
    else:
        print_report(rep, args.show_trades)
        if args.json:
            with open(args.json, "w", encoding="utf-8") as fh:
                json.dump(rep, fh, indent=2, default=str)
    return 0 if rep["verdict"] != "FAIL" else 1


if __name__ == "__main__":
    sys.exit(main())
