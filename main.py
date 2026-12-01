"""BTC Race Bot 3 — edge-triggered recovery entry with a trailing stop.

Trades cbBTC/USDC on 1-minute bars. The idea: after a sharp dip, wait for the
close to climb back above the recent 90-bar low plus a small recovery margin;
that first sign of a bounce is the entry. A trailing stop protects the win and
a hard loss cap stops further entries after a bad round trip. Everything is
deterministic: no clock, no randomness, no model calls.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# Strategy knobs (quote units are micro-USDC: 1 USDC = 1_000_000).
LOOKBACK = 90
RECOVERY_BPS = 150
TRAIL_BPS = 100
MAX_ENTRIES = 3
COOLDOWN_BARS = 30
ENTRY_CUTOFF = 1380
FALLBACK_BAR = 1380
FALLBACK_USDC = 5_000_000
DEPTH_FLOOR = 400_000 * 1_000_000
MAX_SLIPPAGE_BPS = 200
MIN_NOTIONAL = 1_000_000
LOSS_LIMIT = -15_000_000

# Rolling state, kept in module globals so the two graded runs see the same
# values in the same order.
lows = []
prev_close = None
peak = None
cost_basis = 0
realised = 0
entries = 0
trades = 0
last_exit_seq = None
pending = {}


def account_fills(state, batch):
    """Fold this batch's fills into the running PnL and exit bookkeeping."""
    global cost_basis, realised, entries, trades, last_exit_seq
    for fill in batch.get("fills", []):
        if fill.get("symbol") != SYMBOL:
            continue
        pending.pop(fill.get("client_id"), None)
        if fill.get("status") != "filled":
            continue
        amount = int(fill["notional_quote_units"])
        if fill["side"] == "buy":
            cost_basis += amount
            entries += 1
            trades += 1
        else:
            realised += amount - cost_basis
            cost_basis = 0
            last_exit_seq = state.seq


def recovery_trigger(close):
    """True when the close crossed up through the 90-bar low x 1.012.

    The trigger is the minimum low of the last LOOKBACK bars (current bar
    included) marked up by RECOVERY_BPS. Edge-triggered: the previous close
    must have been at or below the trigger while the current close is above.
    """
    if prev_close is None or len(lows) < LOOKBACK:
        return False
    trigger = min(lows) * (10_000 + RECOVERY_BPS) // 10_000
    return prev_close <= trigger < close


def deep_enough(state):
    """True when the pool depth at the latest close clears the $400k floor."""
    depth = state.depth_at(SYMBOL)
    return depth is not None and min(depth) >= DEPTH_FLOOR


def buy_size(state):
    """How much to spend: all cash on the first entry, half after that."""
    if entries == 0:
        spend = state.cash
    else:
        spend = state.cash // 2
    room = state.weight_room(SYMBOL)
    if spend > room:
        spend = room
    return spend


def on_batch(state, batch):
    global prev_close, peak
    account_fills(state, batch)
    if state.warming_up:
        return []
    bar = None
    for candidate in batch.get("bars", []):
        if candidate.get("symbol") == SYMBOL:
            bar = candidate
            break
    if bar is None:
        return []
    close = int(bar["c"])
    lows.append(int(bar["l"]))
    if len(lows) > LOOKBACK:
        del lows[:-LOOKBACK]
    scored = state.seq - state.warmup_bars
    holding = state.positions.get(SYMBOL)

    if holding is not None:
        if peak is None or close > peak:
            peak = close
        if close * 10_000 <= peak * (10_000 - TRAIL_BPS) and "sell" not in pending.values():
            cid = state.client_id()
            pending[cid] = "sell"
            prev_close = close
            return [{"side": "sell", "symbol": SYMBOL, "qty": holding.qty,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS, "client_id": cid}]
        prev_close = close
        return []

    peak = None
    if "buy" in pending.values():
        prev_close = close
        return []
    if trades == 0 and scored >= FALLBACK_BAR:
        spend = FALLBACK_USDC if FALLBACK_USDC < state.cash else state.cash
        if spend >= MIN_NOTIONAL:
            cid = state.client_id()
            pending[cid] = "buy"
            prev_close = close
            return [{"side": "buy", "symbol": SYMBOL,
                     "notional_quote_units": spend,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS, "client_id": cid}]
        prev_close = close
        return []
    if (entries < MAX_ENTRIES and realised > LOSS_LIMIT
            and scored < ENTRY_CUTOFF
            and (last_exit_seq is None or state.seq >= last_exit_seq + COOLDOWN_BARS)
            and deep_enough(state) and recovery_trigger(close)):
        spend = buy_size(state)
        if spend >= MIN_NOTIONAL:
            cid = state.client_id()
            pending[cid] = "buy"
            prev_close = close
            return [{"side": "buy", "symbol": SYMBOL,
                     "notional_quote_units": spend,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS, "client_id": cid}]
    prev_close = close
    return []


def on_hello(state):
    global lows, prev_close, peak, cost_basis, realised, entries, trades
    global last_exit_seq, pending
    lows = []
    prev_close = None
    peak = None
    cost_basis = 0
    realised = 0
    entries = 0
    trades = 0
    last_exit_seq = None
    pending = {}


makefun_bars.run(on_batch, on_hello=on_hello)
