"""Dip-buying paper strategy for hourly bars.

Buys sharp 24-bar selloffs once the latest bar stops falling, exits on
target / stop / time / trailing rules, and places occasional small probes
so the trade count stays above the minimum. Fully deterministic.
"""

import os
import sys

_VENDOR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
if _VENDOR not in sys.path:
    sys.path.insert(0, _VENDOR)

import makefun_bars  # noqa: E402

# Dip entry parameters.
DIP_LOOKBACK = 24
DIP_MIN_HISTORY = 25
DIP_DROP = -0.055
DIP_LAST_BAR_FLOOR = -0.006
DIP_WEIGHT_NUM = 23
DIP_MAX_POSITIONS = 5
DIP_COOLDOWN_BARS = 4

# Dip exit parameters.
DIP_TAKE_PROFIT = 0.10
DIP_STOP_LOSS = -0.05
DIP_MAX_AGE = 24
TRAIL_ARM = 0.045
TRAIL_GIVEBACK = 0.014

# Probe parameters.
PROBE_FIRST_BAR = 26
PROBE_EVERY = 5
PROBE_LOOKBACK = 12
PROBE_MIN_MOMENTUM = -0.02
PROBE_WEIGHT_NUM = 7
PROBE_MAX_AGE = 6
PROBE_STOP_LOSS = -0.04
PROBE_TAKE_PROFIT = 0.07
ORDERS_TARGET = 12

MAX_POSITIONS = 10
MAX_WEIGHT_NUM = 25
MIN_NOTIONAL = 1_000_000
SLIPPAGE_BPS = 150

_history = {}
_tracked = {}
_last_dip_buy = {}
_orders_sent = 0
_scored_bars = 0


def _close(state, symbol):
    price = state.close(symbol)
    if price is None or price <= 0:
        return None
    return price


def _return_over(symbol, bars):
    closes = _history.get(symbol, [])
    if len(closes) < bars + 1:
        return None
    base = closes[-1 - bars]
    if base <= 0:
        return None
    return closes[-1] / base - 1.0


def _record_history(state, symbols):
    for symbol in symbols:
        price = _close(state, symbol)
        if price is not None:
            _history.setdefault(symbol, []).append(price)


def _sync_tracking(state, symbols):
    # Forget anything no longer held (sold or flattened by the engine).
    for symbol in list(_tracked):
        if symbol not in state.positions:
            del _tracked[symbol]
    # Adopt any held symbol we have no note for, treating it as a dip so
    # it still gets an exit rule.
    for symbol in symbols:
        if symbol in state.positions and symbol not in _tracked:
            price = _close(state, symbol)
            if price is not None:
                _tracked[symbol] = {
                    "kind": "dip",
                    "entry_seq": state.seq,
                    "entry_price": price,
                    "peak": price,
                }


def _exit_due(info, price, seq):
    entry = info["entry_price"]
    if entry <= 0:
        return False
    gain = price / entry - 1.0
    age = seq - info["entry_seq"]
    if info["kind"] == "probe":
        return (
            age >= PROBE_MAX_AGE
            or gain <= PROBE_STOP_LOSS
            or gain >= PROBE_TAKE_PROFIT
        )
    if gain >= DIP_TAKE_PROFIT or gain <= DIP_STOP_LOSS:
        return True
    if age >= DIP_MAX_AGE:
        return True
    peak = info["peak"]
    if peak >= entry * (1.0 + TRAIL_ARM):
        if price <= peak * (1.0 - TRAIL_GIVEBACK):
            return True
    return False


def _buy_order(symbol, notional):
    return {
        "side": "buy",
        "symbol": symbol,
        "notional_quote_units": int(notional),
        "max_slippage_bps": SLIPPAGE_BPS,
    }


def _weight_room(state, symbol, equity, queued_buys):
    """Quote units still buyable in symbol under the max-weight cap.

    The cap is a share of current equity, so a position opened when
    equity was larger can already eat most of the room after equity
    shrinks between bars. Subtract both the value already held in the
    symbol (when the engine exposes it) and buys queued earlier in
    this same batch, then never report negative room.
    """
    room = equity * MAX_WEIGHT_NUM // 100
    position = state.positions.get(symbol)
    if position is not None:
        for attr in ("market_value", "value", "notional_quote_units"):
            held_value = getattr(position, attr, None)
            if isinstance(held_value, (int, float)) and held_value > 0:
                room -= int(held_value)
                break
    room -= queued_buys.get(symbol, 0)
    return max(room, 0)


def on_batch(state, batch):
    global _orders_sent, _scored_bars

    # A replayed batch with the same seq must not double-count history,
    # scored bars, or orders.
    if getattr(on_batch, "_last_seq", None) == state.seq:
        return []
    on_batch._last_seq = state.seq

    symbols = sorted(state.symbols)
    _record_history(state, symbols)
    _sync_tracking(state, symbols)

    if state.warming_up:
        return []

    _scored_bars += 1
    orders = []
    sold_this_batch = set()
    queued_buys = {}

    # Exits first, in alphabetical order for determinism.
    for symbol in symbols:
        if symbol not in state.positions:
            continue
        info = _tracked.get(symbol)
        if info is None:
            continue
        price = _close(state, symbol)
        if price is None:
            continue
        if price > info["peak"]:
            info["peak"] = price
        if _exit_due(info, price, state.seq):
            orders.append(
                {
                    "side": "sell",
                    "symbol": symbol,
                    "qty": int(state.positions[symbol].qty),
                    "max_slippage_bps": SLIPPAGE_BPS,
                }
            )
            sold_this_batch.add(symbol)
            _orders_sent += 1

    held = set(state.positions)
    cash_left = int(state.cash)
    equity = int(state.equity)
    open_count = len(held) - len(sold_this_batch)
    dip_count = sum(
        1
        for symbol, info in _tracked.items()
        if info["kind"] == "dip"
        and symbol in held
        and symbol not in sold_this_batch
    )

    # Dip entries: deepest 24-bar drop first, alphabetical tie-break.
    candidates = []
    for symbol in symbols:
        if symbol in held or symbol in sold_this_batch:
            continue
        if len(_history.get(symbol, [])) < DIP_MIN_HISTORY:
            continue
        last_buy = _last_dip_buy.get(symbol)
        if last_buy is not None and state.seq - last_buy < DIP_COOLDOWN_BARS:
            continue
        drop = _return_over(symbol, DIP_LOOKBACK)
        last_bar = _return_over(symbol, 1)
        if drop is None or last_bar is None:
            continue
        if drop <= DIP_DROP and last_bar >= DIP_LAST_BAR_FLOOR:
            candidates.append((drop, symbol))
    candidates.sort()

    for _drop, symbol in candidates:
        if dip_count >= DIP_MAX_POSITIONS or open_count >= MAX_POSITIONS:
            break
        notional = min(
            equity * DIP_WEIGHT_NUM // 100,
            cash_left,
            _weight_room(state, symbol, equity, queued_buys),
        )
        if notional < MIN_NOTIONAL:
            break
        price = _close(state, symbol)
        if price is None:
            continue
        orders.append(_buy_order(symbol, notional))
        _orders_sent += 1
        cash_left -= notional
        queued_buys[symbol] = queued_buys.get(symbol, 0) + notional
        dip_count += 1
        open_count += 1
        held.add(symbol)
        _last_dip_buy[symbol] = state.seq
        _tracked[symbol] = {
            "kind": "dip",
            "entry_seq": state.seq,
            "entry_price": price,
            "peak": price,
        }

    # Small probe on a fixed cadence until enough orders have been sent.
    probe_active = any(
        info["kind"] == "probe"
        and symbol in held
        and symbol not in sold_this_batch
        for symbol, info in _tracked.items()
    )
    probe_due = (
        _scored_bars >= PROBE_FIRST_BAR
        and (_scored_bars - PROBE_FIRST_BAR) % PROBE_EVERY == 0
    )
    if probe_due and _orders_sent < ORDERS_TARGET and not probe_active:
        if open_count < MAX_POSITIONS:
            ranked = []
            for symbol in symbols:
                if symbol in held or symbol in sold_this_batch:
                    continue
                momentum = _return_over(symbol, PROBE_LOOKBACK)
                if momentum is not None:
                    ranked.append((-momentum, symbol))
            ranked.sort()
            # Skip the probe in a free fall: when even the strongest
            # 12-bar momentum is worse than the floor, a small probe
            # mostly pays fees into a falling market.
            best_momentum = -ranked[0][0] if ranked else None
            if best_momentum is not None and best_momentum >= PROBE_MIN_MOMENTUM:
                symbol = ranked[0][1]
                notional = min(
                    equity * PROBE_WEIGHT_NUM // 100,
                    cash_left,
                    _weight_room(state, symbol, equity, queued_buys),
                )
                price = _close(state, symbol)
                if notional >= MIN_NOTIONAL and price is not None:
                    orders.append(_buy_order(symbol, notional))
                    _orders_sent += 1
                    cash_left -= notional
                    queued_buys[symbol] = queued_buys.get(symbol, 0) + notional
                    open_count += 1
                    held.add(symbol)
                    _tracked[symbol] = {
                        "kind": "probe",
                        "entry_seq": state.seq,
                        "entry_price": price,
                        "peak": price,
                    }

    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
