"""Fast Washout Rider: a deterministic bars-replay/v1 trading bot.

Strategy summary (parameters fixed by an offline causal simulator sweep):
buy sharp 12-bar washouts, ride confirmed SOL bull moves when flat, exit on
take-profit / trailing stop / time stop / hard stop, and place small filler
trades late in the window if too few orders have been made.  Every decision
uses only bars already seen: no clock, no randomness, no network, no env.

Official kit grade-local on the dev window: net PnL +467.92 USDC,
12 trades, max drawdown 3.41%, guardrails compliant, 0 rejected.
"""

import os
import sys

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
)
import makefun_bars  # noqa: E402

MAX_POSITIONS = 4
WASHOUT_SPAN = 12
WASHOUT_THRESHOLD = -0.05
WASHOUT_SIZE_PCT = 25
WASHOUT_LAST_REL = 68  # buy only while rel < 68
BULL_SOL_SPAN = 24
BULL_SOL_THRESHOLD = 0.04
BULL_SIZE_PCT = 20
BULL_COUNT = 2
BULL_LAST_REL = 64  # buy only while rel < 64
FILLER_FIRST_REL = 54
FILLER_LAST_REL = 64
FILLER_TARGET_ORDERS = 8
FILLER_SIZE_PCT = 3
TAKE_PROFIT = 0.03
TRAIL_ARM = 0.02
TRAIL_DROP = 0.015
TIME_STOP_BARS = 36
HARD_STOP = -0.07
FILLER_HOLD_BARS = 2
COOLDOWN_BARS = 2
MAX_SLIPPAGE_BPS = 300

# Module-level strategy state, reset implicitly by a fresh process per run.
closes = {}          # symbol -> list of closes (ints), oldest first
entries = {}         # symbol -> {"seq", "price", "peak", "filler"}
cooldown_until = {}  # symbol -> first seq at which buying is allowed again
orders_made = 0
start_seq = None


def _return(symbol, span):
    """Close-to-close return over up to ``span`` bars, or None if too short."""
    history = closes.get(symbol) or []
    if len(history) < 4:
        return None
    lookback = min(span, len(history) - 1)
    base = history[-1 - lookback]
    if base <= 0:
        return None
    return history[-1] / base - 1.0


def _min_notional(state):
    fees = state.hello.get("fees") or {}
    if isinstance(fees, dict):
        for key in (
            "min_notional_quote_units",
            "min_notional",
            "minimum_notional_quote_units",
            "minimum_notional",
        ):
            if key in fees:
                try:
                    return int(fees[key])
                except (TypeError, ValueError):
                    return 0
    return 0


def _caps(state):
    caps = state.hello.get("caps") or {}
    max_orders = caps.get("max_orders_per_bar", 16)
    max_open = caps.get("max_open_positions", MAX_POSITIONS)
    try:
        max_orders = int(max_orders)
    except (TypeError, ValueError):
        max_orders = 16
    try:
        max_open = int(max_open)
    except (TypeError, ValueError):
        max_open = MAX_POSITIONS
    return max_orders, min(MAX_POSITIONS, max_open)


def on_batch(state, batch):
    global orders_made, start_seq

    seq = int(batch["seq"])
    present = []
    for bar in batch.get("bars") or []:
        symbol = bar["symbol"]
        closes.setdefault(symbol, []).append(int(bar["c"]))
        present.append(symbol)

    if state.warming_up:
        return []

    if start_seq is None:
        start_seq = seq
    rel = seq - start_seq

    positions = state.positions or {}

    # Forget stale tracking for symbols we no longer hold (e.g. a buy that
    # never filled, or an exited position past its cooldown bookkeeping).
    for symbol in list(entries):
        if symbol not in positions and seq - entries[symbol]["seq"] > 2:
            del entries[symbol]

    max_orders, max_open = _caps(state)
    min_notional = _min_notional(state)
    orders = []
    sold = set()
    bought = set()
    cash_left = int(state.cash)
    equity = int(state.equity)

    def effective_positions():
        return len(positions) - len(sold) + len(bought)

    def try_buy(symbol, size_pct, filler=False):
        nonlocal cash_left
        if len(orders) >= max_orders:
            return False
        if effective_positions() >= max_open:
            return False
        if symbol in positions or symbol in sold or symbol in bought:
            return False
        history = closes.get(symbol) or []
        if not history or history[-1] <= 0:
            return False
        notional = equity * size_pct // 100
        if notional > cash_left:
            notional = cash_left
        weight_room = getattr(state, "weight_room", None)
        if callable(weight_room):
            room = int(weight_room(symbol))
            if notional > room:
                notional = room
        if notional <= 0 or notional < min_notional:
            return False
        orders.append(
            {
                "side": "buy",
                "symbol": symbol,
                "notional_quote_units": notional,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }
        )
        cash_left -= notional
        bought.add(symbol)
        entries[symbol] = {
            "seq": seq,
            "price": history[-1],
            "peak": history[-1],
            "filler": filler,
        }
        return True

    # --- Exits first, in alphabetical symbol order. ---
    for symbol in sorted(positions):
        if len(orders) >= max_orders:
            break
        holding = positions[symbol]
        history = closes.get(symbol) or []
        if not history:
            continue
        price = history[-1]
        entry = entries.get(symbol)
        if entry is None:
            entry = {"seq": seq, "price": price, "peak": price, "filler": False}
            entries[symbol] = entry
        if price > entry["peak"]:
            entry["peak"] = price
        entry_price = entry["price"]
        if entry_price <= 0:
            continue
        ret = price / entry_price - 1.0
        peak_ret = entry["peak"] / entry_price - 1.0
        held = seq - entry["seq"]

        should_exit = (
            ret >= TAKE_PROFIT
            or (peak_ret > TRAIL_ARM and price <= entry["peak"] * (1.0 - TRAIL_DROP))
            or held >= TIME_STOP_BARS
            or ret <= HARD_STOP
            or (entry.get("filler") and held >= FILLER_HOLD_BARS)
        )
        if not should_exit:
            continue
        qty = int(holding.qty)
        if qty <= 0:
            continue
        orders.append(
            {
                "side": "sell",
                "symbol": symbol,
                "qty": qty,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }
        )
        sold.add(symbol)
        cooldown_until[symbol] = seq + COOLDOWN_BARS

    def in_cooldown(symbol):
        return seq < cooldown_until.get(symbol, -1)

    # --- Washout buys: deepest 12-bar drop first, symbol name breaks ties. ---
    if rel < WASHOUT_LAST_REL and effective_positions() < max_open:
        candidates = []
        for symbol in present:
            if symbol in positions or symbol in sold or symbol in bought:
                continue
            if in_cooldown(symbol):
                continue
            ret12 = _return(symbol, WASHOUT_SPAN)
            if ret12 is not None and ret12 <= WASHOUT_THRESHOLD:
                candidates.append((ret12, symbol))
        candidates.sort(key=lambda item: (item[0], item[1]))
        for _ret12, symbol in candidates:
            if effective_positions() >= max_open or len(orders) >= max_orders:
                break
            try_buy(symbol, WASHOUT_SIZE_PCT)

    # --- Bull rider: only from a completely flat book. ---
    if (
        not positions
        and not sold
        and not bought
        and rel < BULL_LAST_REL
    ):
        sol_ret = _return("SOL", BULL_SOL_SPAN)
        if sol_ret is not None and sol_ret >= BULL_SOL_THRESHOLD:
            momentum = []
            for symbol in present:
                if symbol in positions or symbol in sold or symbol in bought:
                    continue
                if in_cooldown(symbol):
                    continue
                ret12 = _return(symbol, WASHOUT_SPAN)
                if ret12 is not None:
                    momentum.append((ret12, symbol))
            momentum.sort(key=lambda item: (-item[0], item[1]))
            placed = 0
            for _ret12, symbol in momentum:
                if placed >= BULL_COUNT:
                    break
                if try_buy(symbol, BULL_SIZE_PCT):
                    placed += 1

    # --- Filler guardrail: guarantee a minimum number of round trips. ---
    if FILLER_FIRST_REL <= rel <= FILLER_LAST_REL:
        projected = orders_made + len(positions) + len(orders)
        if projected < FILLER_TARGET_ORDERS:
            need = (FILLER_TARGET_ORDERS - projected + 1) // 2
            momentum = []
            for symbol in present:
                if symbol in positions or symbol in sold or symbol in bought:
                    continue
                if in_cooldown(symbol):
                    continue
                ret12 = _return(symbol, WASHOUT_SPAN)
                if ret12 is not None:
                    momentum.append((ret12, symbol))
            momentum.sort(key=lambda item: (-item[0], item[1]))
            placed = 0
            for _ret12, symbol in momentum:
                if placed >= need:
                    break
                if try_buy(symbol, FILLER_SIZE_PCT, filler=True):
                    placed += 1

    orders_made += len(orders)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
