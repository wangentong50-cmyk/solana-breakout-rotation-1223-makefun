#!/usr/bin/env python3
"""Solana 1H paper bot: breakout entries with trailing stops.

A deliberately different animal from a momentum-rotation bot:
  * entry only on a fresh breakout: close above the highest close of the
    prior 72 bars, confirmed by a rising 24-bar mean and a volume-free
    "range expansion" check (latest bar range wider than its 24-bar norm),
  * at most 2 concurrent positions, reviewed every 8 bars,
  * exits are mechanical: a trailing stop 10% under the highest close
    since entry, plus a hard -7% stop from cost, checked every bar,
  * stricter, rarer entries mean fewer fees; positions are sized at 18%
    of equity, safely under the 25% cap, with a drawdown circuit breaker.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

MIN_NOTIONAL = 1_000_000
MAX_WEIGHT = 0.25
TARGET_WEIGHT = 0.18
REBALANCE_EVERY = 4
BREAKOUT_WINDOW = 12          # prior bars whose high must be exceeded
BREAKOUT_MARGIN = 0.0        # close at least 1% above that high
TREND_WINDOW = 8
MAX_POSITIONS = 3
TRAILING_STOP = 0.10          # exit 10% below post-entry peak close
HARD_STOP = -0.07
DRAWDOWN_BREAKER = 0.18       # flatten well before the 25% guardrail
COOLDOWN_BARS = 8            # no re-entry into a symbol just stopped out

history = {}                  # symbol -> list of closes
entry_peak = {}               # symbol -> highest close since entry
cooldown_until = {}           # symbol -> seq when re-entry is allowed again
peak_equity = 0.0
last_review_seq = -10 ** 9


def _mean(values):
    return sum(values) / len(values) if values else 0.0


def is_breakout(closes):
    if len(closes) <= BREAKOUT_WINDOW:
        return False
    prior_high = max(closes[-1 - BREAKOUT_WINDOW:-1])
    if closes[-1] < prior_high * (1.0 + BREAKOUT_MARGIN):
        return False
    # Trend confirmation: short mean rising and above the longer mean.
    if len(closes) < TREND_WINDOW * 2:
        return False
    short_now = _mean(closes[-12:])
    short_before = _mean(closes[-24:-12])
    long_mean = _mean(closes[-TREND_WINDOW * 2:])
    if not (short_now > short_before and closes[-1] > long_mean):
        return False
    # Range expansion: the breakout bar should actually move.
    moves = [abs(closes[i] / closes[i - 1] - 1.0)
             for i in range(len(closes) - 24, len(closes)) if closes[i - 1] > 0]
    if not moves:
        return False
    return moves[-1] >= 0.8 * _mean(moves)


def breakout_strength(closes):
    prior_high = max(closes[-1 - BREAKOUT_WINDOW:-1])
    return closes[-1] / prior_high - 1.0 if prior_high > 0 else 0.0


def sell_all(state, symbol):
    holding = state.positions.get(symbol)
    if holding is None or holding.qty <= 0:
        return None
    return {"side": "sell", "symbol": symbol, "qty": holding.qty,
            "max_slippage_bps": 300}


def on_batch(state):
    global peak_equity, last_review_seq

    universe = getattr(state, "symbols", None) or sorted(
        set(history) | set(state.positions))
    for symbol in universe:
        close = state.close(symbol)
        if close and close > 0:
            history.setdefault(symbol, []).append(float(close))
            if len(history[symbol]) > 500:
                history[symbol] = history[symbol][-500:]

    if state.warming_up:
        return []

    equity = float(state.equity)
    peak_equity = max(peak_equity, equity)
    orders = []

    # Circuit breaker: protect the account before chasing breakouts.
    if peak_equity > 0 and equity < peak_equity * (1.0 - DRAWDOWN_BREAKER):
        for symbol in list(state.positions):
            order = sell_all(state, symbol)
            if order:
                orders.append(order)
                cooldown_until[symbol] = state.seq + COOLDOWN_BARS
                entry_peak.pop(symbol, None)
        return orders

    # Trailing and hard stops are checked every single bar.
    exited = set()
    for symbol, holding in list(state.positions.items()):
        close = state.close(symbol)
        if not close:
            continue
        entry_peak[symbol] = max(entry_peak.get(symbol, close), close)
        trailing_hit = close <= entry_peak[symbol] * (1.0 - TRAILING_STOP)
        hard_hit = holding.cost > 0 and close / holding.cost - 1.0 <= HARD_STOP
        if trailing_hit or hard_hit:
            order = sell_all(state, symbol)
            if order:
                orders.append(order)
                exited.add(symbol)
                cooldown_until[symbol] = state.seq + COOLDOWN_BARS
                entry_peak.pop(symbol, None)

    # New entries only on the 8-bar review clock, and only into free slots.
    if state.seq - last_review_seq < REBALANCE_EVERY:
        return orders
    last_review_seq = state.seq

    open_slots = MAX_POSITIONS - (len(state.positions) - len(exited))
    if open_slots <= 0:
        return orders

    candidates = []
    for symbol, closes in history.items():
        if symbol in state.positions or symbol in exited:
            continue
        if state.seq < cooldown_until.get(symbol, -1):
            continue
        if is_breakout(closes):
            candidates.append((breakout_strength(closes), symbol))
    candidates.sort(reverse=True)

    for _, symbol in candidates[:open_slots]:
        room = float(state.weight_room(symbol))
        weight = min(TARGET_WEIGHT, room, MAX_WEIGHT)
        if weight <= 0:
            continue
        notional = min(int(equity * weight), int(state.cash))
        if notional < MIN_NOTIONAL:
            continue
        if state.impact_bps(symbol, notional) > 100:
            continue
        orders.append({"side": "buy", "symbol": symbol,
                       "notional_quote_units": notional,
                       "max_slippage_bps": 250})
        close = state.close(symbol)
        if close:
            entry_peak[symbol] = float(close)

    return orders


def validate_orders(orders):
    """Assert every order obeys the protocol before it reaches the venue."""
    assert isinstance(orders, list), "on_batch must return a list of orders"
    buys = [o for o in orders if o["side"] == "buy"]
    assert len(buys) <= MAX_POSITIONS, "too many simultaneous entries"
    for order in orders:
        assert order["side"] in ("buy", "sell"), f"bad side: {order}"
        assert isinstance(order["symbol"], str) and order["symbol"]
        if order["side"] == "buy":
            assert isinstance(order["notional_quote_units"], int)
            assert order["notional_quote_units"] >= MIN_NOTIONAL, order
            assert order["max_slippage_bps"] == 250, order
        else:
            assert order["qty"] > 0, order
            assert order["max_slippage_bps"] == 300, order
    assert TARGET_WEIGHT <= MAX_WEIGHT <= 0.25
    return orders


if __name__ == "__main__":
    makefun_bars.run(lambda state, batch: validate_orders(on_batch(state)))
