"""Breadth-first opening scalp for the pump.fun 6h paper replay.

Idea, from studying the dev window: most new coins are pumped by a bundle in
their first slot and then decay, but the ones whose opening demand is broad
(many distinct buyers, almost no sellers, no single wallet dominating, the
creator not selling) tend to keep rising for a few dozen slots. So this bot
only buys young coins with that shape, accumulates toward a fixed stake in
cap-sized clips while the price holds up, and exits fast: +10% take profit,
-15% stop, or 45 slots (~18s) whichever comes first. A pace guard loosens
the entry filters if the count of distinct coins traded falls behind the
pace needed for the 20 round-trip guardrail in a 6-hour window.
"""

import math
import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# Entry shape (strict tier; the pace tier relaxes three of these).
AGE_MAX_SLOTS = 300
REAL_MIN = 1.0
REAL_MAX = 10.0
BUYERS_MIN = 8
SELLERS_MAX = 1
TOP_SHARE_MAX = 0.30
BUY_RATIO_MIN = 0.75
CREATOR_SELL_FRAC_MAX = 0.05
PEAK_FRAC_MIN = 0.90
VEL_WINDOW = 60
VEL_MIN_SOL = 0.3
RECENT_WINDOW = 60
RECENT_BUY_MIN_SOL = 0.3
RECENT_BUY_RATIO_MIN = 0.65

# Pace guard: aim for 24 distinct coins inside a 6h window (54_000 slots).
PACE_TARGET = 24
PACE_SLOTS = 54_000
PACE_BUYERS_MIN = 7
PACE_SELLERS_MAX = 2
PACE_TOP_SHARE_MAX = 0.40

# Sizing / exits.
TARGET_LAMPORTS = SOL * 65 // 100
ADD_GAP_SLOTS = 5
MAX_ADDS = 14
ACCUM_SLOTS = 110
ADD_GAIN_MIN = 0.90
ADD_GAIN_MAX = 1.90
TAKE_PROFIT = 1.10
STOP_LOSS = 0.85
TIME_STOP_SLOTS = 45
MIN_BUY_LAMPORTS = SOL // 100
BUY_SLIPPAGE_BPS = 10000
SELL_SLIPPAGE_BPS = 10000


class Coin:
    __slots__ = (
        "created", "creator", "last_slot", "complete", "peak_real",
        "buy_sol", "sell_sol", "buyers", "sellers", "creator_sell",
        "top_buyer", "user_buy", "recent", "hist",
    )

    def __init__(self, slot, creator):
        self.created = slot
        self.creator = creator
        self.last_slot = slot
        self.complete = False
        self.peak_real = 0
        self.buy_sol = 0
        self.sell_sol = 0
        self.buyers = set()
        self.sellers = set()
        self.creator_sell = 0
        self.top_buyer = 0
        self.user_buy = {}
        self.recent = deque()
        self.hist = deque()


coins = {}
traded = set()
filled_mints = set()
# mint -> dict(first_price, first_slot, adds, last_buy_slot, filled)
pos_info = {}
first_batch_slot = None


def _track_events(batch):
    touched = []
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "CreateEvent":
            coins[mint] = Coin(e["slot"], e["creator"])
            touched.append(mint)
        elif kind == "TradeEvent":
            coin = coins.get(mint)
            if coin is None:
                continue
            coin.last_slot = e["slot"]
            real = int(e["real_quote_reserves"])
            if real > coin.peak_real:
                coin.peak_real = real
            sol = int(e["sol_amount"])
            user = e["user"]
            if e["is_buy"]:
                coin.buy_sol += sol
                coin.buyers.add(user)
                total = coin.user_buy.get(user, 0) + sol
                coin.user_buy[user] = total
                if total > coin.top_buyer:
                    coin.top_buyer = total
            else:
                coin.sell_sol += sol
                coin.sellers.add(user)
                if user == e["creator"]:
                    coin.creator_sell += sol
            coin.recent.append((e["slot"], sol if e["is_buy"] else -sol))
            while coin.recent and coin.recent[0][0] < slot - RECENT_WINDOW:
                coin.recent.popleft()
            coin.hist.append((e["slot"], real))
            while len(coin.hist) > 1 and coin.hist[0][0] < slot - VEL_WINDOW:
                coin.hist.popleft()
            touched.append(mint)
        else:  # CompleteEvent
            coin = coins.get(mint)
            if coin is not None:
                coin.complete = True
                touched.append(mint)
    return touched


def _track_fills(batch):
    for f in batch["fills"]:
        mint = f["mint"]
        if f["status"] != "filled":
            continue
        if f["side"] == "buy":
            info = pos_info.get(mint)
            if info is not None and info["first_price"] is None:
                tokens = int(f["token_amount"])
                if tokens > 0:
                    info["first_price"] = int(f["quote_lamports"]) / tokens / 1.0125
                    info["first_slot"] = f["slot"]
                info["filled"] = True
            filled_mints.add(mint)
        else:
            pos_info.pop(mint, None)


def _entry_candidates(state, touched, slot, behind_pace):
    buyers_min = PACE_BUYERS_MIN if behind_pace else BUYERS_MIN
    sellers_max = PACE_SELLERS_MAX if behind_pace else SELLERS_MAX
    top_max = PACE_TOP_SHARE_MAX if behind_pace else TOP_SHARE_MAX
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    cands = []
    for mint in set(touched):
        if mint in traded or mint in state.positions or mint in pending_mints:
            continue
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None or coin.complete or curve.complete:
            continue
        if slot - coin.created > AGE_MAX_SLOTS:
            continue
        real_sol = curve.real_quote_reserves / SOL
        if real_sol < REAL_MIN or real_sol > REAL_MAX:
            continue
        if coin.peak_real > 0 and curve.real_quote_reserves < PEAK_FRAC_MIN * coin.peak_real:
            continue
        if len(coin.buyers) < buyers_min or len(coin.sellers) > sellers_max:
            continue
        total = coin.buy_sol + coin.sell_sol
        if total <= 0 or coin.buy_sol / total < BUY_RATIO_MIN:
            continue
        if coin.creator_sell > CREATOR_SELL_FRAC_MAX * max(1, coin.buy_sol):
            continue
        if coin.buy_sol > 0 and coin.top_buyer / coin.buy_sol > top_max:
            continue
        if not coin.hist:
            continue
        velocity = real_sol - coin.hist[0][1] / SOL
        if velocity < VEL_MIN_SOL:
            continue
        recent_buy = sum(s for _, s in coin.recent if s > 0) / SOL
        recent_sell = -sum(s for _, s in coin.recent if s < 0) / SOL
        if recent_buy < RECENT_BUY_MIN_SOL:
            continue
        if recent_buy + recent_sell > 0 and recent_buy / (recent_buy + recent_sell) < RECENT_BUY_RATIO_MIN:
            continue
        score = velocity * math.log1p(len(coin.buyers)) * (coin.buy_sol / total)
        cands.append((score, mint))
    cands.sort(key=lambda x: (-x[0], x[1]))
    return cands


def on_batch(state, batch):
    global first_batch_slot
    slot = batch["slot"]
    if first_batch_slot is None:
        first_batch_slot = slot
    touched = _track_events(batch)
    _track_fills(batch)
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    orders = []

    pending_sell = {p.order["mint"] for p in state.pending.values() if p.order["side"] == "sell"}
    pending_buy_cost = {}
    for p in state.pending.values():
        if p.order["side"] == "buy":
            pending_buy_cost[p.order["mint"]] = pending_buy_cost.get(p.order["mint"], 0) + int(p.order["quote_lamports"])

    # Exits and accumulation clips for held positions.
    for mint, holding in list(state.positions.items()):
        info = pos_info.get(mint)
        curve = state.curves.get(mint)
        if info is None or curve is None or curve.complete or mint in pending_sell:
            continue
        if info["first_price"] is None or curve.virtual_token_reserves <= 0:
            continue
        price = curve.virtual_quote_reserves / curve.virtual_token_reserves
        gain = price / info["first_price"]
        held_slots = slot - (info["first_slot"] if info["first_slot"] is not None else slot)
        if gain >= TAKE_PROFIT or gain <= STOP_LOSS or held_slots >= TIME_STOP_SLOTS:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            continue
        spent = holding.cost_lamports + pending_buy_cost.get(mint, 0)
        if (info["adds"] < MAX_ADDS
                and slot - info["last_buy_slot"] >= ADD_GAP_SLOTS
                and held_slots <= ACCUM_SLOTS
                and spent < TARGET_LAMPORTS
                and ADD_GAIN_MIN <= gain <= ADD_GAIN_MAX):
            amount = min(state.max_buy_lamports(mint), TARGET_LAMPORTS - spent)
            if amount >= MIN_BUY_LAMPORTS and free >= amount + tx:
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": amount,
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                info["adds"] += 1
                info["last_buy_slot"] = slot
                free -= amount + tx

    # New entries, if a position slot is free.
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    if slots_free > 0 and len(orders) < caps["max_orders_per_batch"]:
        elapsed = slot - first_batch_slot
        required = min(PACE_TARGET, elapsed * PACE_TARGET // PACE_SLOTS)
        behind_pace = len(filled_mints) + 1 < required
        for _score, mint in _entry_candidates(state, touched, slot, behind_pace):
            if slots_free <= 0 or len(orders) >= caps["max_orders_per_batch"]:
                break
            amount = min(state.max_buy_lamports(mint), TARGET_LAMPORTS)
            if amount < MIN_BUY_LAMPORTS or free < amount + tx:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            traded.add(mint)
            pos_info[mint] = {"first_price": None, "first_slot": None,
                              "adds": 0, "last_buy_slot": slot, "filled": False}
            free -= amount + tx
            slots_free -= 1

    # Prune tracking for coins too old to enter and not held, to bound memory
    # on a full-universe window.
    if len(coins) > 4000:
        for mint in list(coins):
            coin = coins[mint]
            if slot - coin.created > AGE_MAX_SLOTS + 600 and mint not in state.positions:
                del coins[mint]

    return orders[: caps["max_orders_per_batch"]]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
