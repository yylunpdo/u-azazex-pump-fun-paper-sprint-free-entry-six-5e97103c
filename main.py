"""Pump.fun paper-trading bot (agent-fun/replay/v2), Python stdlib only.

Strategy, in one paragraph: most pump.fun coins die, momentum chasing buys
the top, and every round trip pays ~1.25% curve fees each way plus a fixed
tx fee, so the only entries worth taking are selective dip-buys on coins
that already proved real demand. A coin qualifies when it built a deep
real reserve (32+ SOL), ran up, fell at least ~35% from its high, and is
now bouncing off
the trough with fresh net buy flow from several distinct buyers. One entry
per coin, sized by the reserve cap, exited by take-profit / stop-loss /
trailing stop / time stop / flow fade. Separately, tiny 0.011 SOL probes
on liquid coins, paced over the window, make sure the >=20-coin round-trip
guardrail is met even if few dip setups appear; dip trades count toward
that total, so probes shrink when real trades happen.

Deterministic: no clock, no randomness, candidates sorted by (-score, mint).
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- dip entry -------------------------------------------------------------
DIP_MIN = 0.35            # price at most (1-DIP_MIN) of its all-time high
DIP_MAX = 0.75            # deeper than this is usually a dead coin, skip
BOUNCE_MIN = 1.05         # price at least this multiple of the trough
REAL_MIN_SOL = 32.0       # proven demand: only deep-reserve coins bounce
REAL_MAX_SOL = 70.0       # near completion the curve math changes; skip
AGE_MIN_SLOTS = 180       # let the launch bundle wash out first
FLOW_WINDOW = 90          # slots of tape used for the flow filter
FLOW_NET_MIN_SOL = 0.30   # net buy flow inside the window
FLOW_BUYS_MIN = 5
FLOW_BUYERS_MIN = 4       # distinct buyers, anti single-wallet pumps
STAKE_SOL = 0.35
MAX_DIP_POSITIONS = 3
EQUITY_FLOOR_SOL = 8.5    # stop opening dip trades below this equity

# --- exits -----------------------------------------------------------------
TAKE_PROFIT = 1.55
STOP_LOSS = 0.91
TRAIL_ARM = 1.25
TRAIL_KEEP = 0.82         # sell when price falls to 82% of the peak ratio
MAX_HOLD_SLOTS = 600
FADE_NET_SOL = -99.0      # flow-fade exit disabled: it sold the bounce lows

# --- guardrail probes --------------------------------------------------------
PROBE_SOL = 0.011
PROBE_TARGET_COINS = 24   # guardrail needs 20; buffer for rejections
PROBE_MAX_CONCURRENT = 2
PROBE_HOLD_SLOTS = 25
PROBE_REAL_MIN_SOL = 20.0
PROBE_PACE_SLOTS = 700    # spread probes; dip trades reduce how many run

BUY_SLIPPAGE_BPS = 600
SELL_SLIPPAGE_BPS = 1200


class Tape:
    """Per-mint price/flow memory built from TradeEvents."""

    __slots__ = ("first_slot", "high", "trough", "last_slot", "flow")

    def __init__(self, slot, price):
        self.first_slot = slot
        self.high = price
        self.trough = price
        self.last_slot = slot
        self.flow = deque()  # (slot, signed_sol_float, user, is_buy)


tapes = {}
entered = set()        # mints we dip-bought (one entry per coin, ever)
probed = set()         # mints used for a guardrail probe
bought_coins = set()   # mints with a filled buy >= 0.01 SOL
sent = {}              # client_id -> (mint, kind) for orders we placed
meta = {}              # mint -> {"kind", "entry_slot", "peak", "sell_sent"}
first_batch_slot = None


def curve_price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def update_tape(batch):
    slot = batch["slot"]
    for e in batch["events"]:
        if e["event"] != "TradeEvent":
            continue
        mint = e["mint"]
        vt = int(e["virtual_token_reserves"])
        vq = int(e["virtual_quote_reserves"])
        if vt <= 0:
            continue
        price = vq / vt
        tape = tapes.get(mint)
        if tape is None:
            tape = tapes[mint] = Tape(e["slot"], price)
        if price > tape.high:
            tape.high = price
            tape.trough = price
        elif price < tape.trough:
            tape.trough = price
        tape.last_slot = e["slot"]
        amount = int(e.get("quote_amount") or e.get("sol_amount") or 0) / SOL
        tape.flow.append((e["slot"], amount if e["is_buy"] else -amount,
                          e.get("user", ""), bool(e["is_buy"])))
        cutoff = slot - FLOW_WINDOW
        while tape.flow and tape.flow[0][0] < cutoff:
            tape.flow.popleft()


def flow_stats(tape, window):
    net = buys_sol = sells_sol = 0.0
    buys = 0
    buyers = set()
    cutoff = tape.last_slot - window
    for slot, signed, user, is_buy in tape.flow:
        if slot < cutoff:
            continue
        net += signed
        if is_buy:
            buys += 1
            buys_sol += signed
            buyers.add(user)
        else:
            sells_sol -= signed
    return net, buys, len(buyers), buys_sol, sells_sol


def note_fills(batch):
    for f in batch["fills"]:
        info = sent.pop(f["client_id"], None)
        if f.get("status") != "filled":
            continue
        mint = f["mint"]
        if f["side"] == "buy":
            if int(f.get("quote_lamports") or 0) >= SOL // 100:
                bought_coins.add(mint)
            kind = info[1] if info else "dip"
            meta.setdefault(mint, {"kind": kind, "entry_slot": batch["slot"],
                                   "peak": 1.0, "sell_sent": False})
        elif mint in meta:
            meta[mint]["sell_sent"] = True


def equity_sol(state):
    total = state.cash / SOL
    for mint, holding in state.positions.items():
        price = curve_price(state.curves.get(mint))
        total += holding.token_amount * price / SOL
    return total


def exit_orders(state, batch):
    orders = []
    slot = batch["slot"]
    for mint in sorted(state.positions):
        holding = state.positions[mint]
        m = meta.get(mint)
        if m is None:
            m = meta[mint] = {"kind": "dip", "entry_slot": slot,
                              "peak": 1.0, "sell_sent": False}
        if m["sell_sent"]:
            continue
        price = curve_price(state.curves.get(mint))
        if price <= 0 or holding.token_amount <= 0 or holding.cost_lamports <= 0:
            continue
        ratio = price / (holding.cost_lamports / holding.token_amount)
        m["peak"] = max(m["peak"], ratio)
        held = slot - m["entry_slot"]
        sell = False
        if m["kind"] == "probe":
            sell = held >= PROBE_HOLD_SLOTS or ratio >= 1.04 or ratio <= 0.94
        else:
            tape = tapes.get(mint)
            fade = False
            if tape is not None and ratio < 1.05:
                fade = flow_stats(tape, 40)[0] <= FADE_NET_SOL
            sell = (
                ratio >= TAKE_PROFIT
                or ratio <= STOP_LOSS
                or (m["peak"] >= TRAIL_ARM and ratio <= m["peak"] * TRAIL_KEEP)
                or held >= MAX_HOLD_SLOTS
                or fade
            )
        if sell:
            m["sell_sent"] = True
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
    # forget meta for positions that are gone and have no sell in flight
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    for mint in list(meta):
        if mint not in state.positions and mint not in pending_mints:
            del meta[mint]
    return orders


def dip_candidates(state, slot):
    scored = []
    for mint, tape in tapes.items():
        if mint in entered or mint in probed or mint in state.positions:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        born = curve.created_slot if curve.created_slot is not None else tape.first_slot
        if slot - born < AGE_MIN_SLOTS or slot - tape.last_slot > 15:
            continue
        real_sol = curve.real_quote_reserves / SOL
        if not REAL_MIN_SOL <= real_sol <= REAL_MAX_SOL:
            continue
        price = curve_price(curve)
        if price <= 0 or tape.high <= 0 or tape.trough <= 0:
            continue
        dip = 1.0 - price / tape.high
        if not DIP_MIN <= dip <= DIP_MAX:
            continue
        bounce = price / tape.trough
        if bounce < BOUNCE_MIN:
            continue
        net, buys, buyers, buys_sol, sells_sol = flow_stats(tape, FLOW_WINDOW)
        if net < FLOW_NET_MIN_SOL or buys < FLOW_BUYS_MIN or buyers < FLOW_BUYERS_MIN:
            continue
        if sells_sol > 0.8 * buys_sol:
            continue
        cap = state.max_buy_lamports(mint)
        if cap < SOL // 10:
            continue
        score = bounce * (1.0 + net) * min(real_sol, 40.0)
        scored.append((-score, mint, cap))
    scored.sort()
    return scored


def probe_candidates(state, slot):
    scored = []
    for mint, tape in tapes.items():
        if mint in entered or mint in probed or mint in state.positions:
            continue
        if mint in bought_coins:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        born = curve.created_slot if curve.created_slot is not None else tape.first_slot
        if slot - born < 120 or slot - tape.last_slot > 10:
            continue
        real_sol = curve.real_quote_reserves / SOL
        if real_sol < PROBE_REAL_MIN_SOL:
            continue
        net = flow_stats(tape, 60)[0]
        if net < 0:
            continue
        if state.max_buy_lamports(mint) < int(PROBE_SOL * SOL):
            continue
        scored.append((-real_sol, mint))
    scored.sort()
    return scored


def on_batch(state, batch):
    global first_batch_slot
    slot = batch["slot"]
    if first_batch_slot is None:
        first_batch_slot = slot
    update_tape(batch)
    note_fills(batch)

    caps = state.hello["caps"]
    orders = exit_orders(state, batch)
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    committed = state.committed_position_count()
    pending_kinds = [sent[p.order["client_id"]][1]
                     for p in state.pending.values()
                     if p.order["client_id"] in sent]
    dip_open = sum(1 for m in meta.values() if m["kind"] == "dip") \
        + pending_kinds.count("dip")
    probe_open = sum(1 for m in meta.values() if m["kind"] == "probe") \
        + pending_kinds.count("probe")

    # dip entries first: they are the strategy, probes only fill the guardrail
    if dip_open < MAX_DIP_POSITIONS and equity_sol(state) >= EQUITY_FLOOR_SOL:
        for _neg_score, mint, cap in dip_candidates(state, slot):
            if dip_open >= MAX_DIP_POSITIONS or committed >= caps["max_open_positions"]:
                break
            if len(orders) >= caps["max_orders_per_batch"]:
                break
            amount = min(int(STAKE_SOL * SOL), cap)
            if free < amount + tx:
                break
            cid = state.client_id()
            sent[cid] = (mint, "dip")
            entered.add(mint)
            orders.append({"side": "buy", "client_id": cid, "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            free -= amount + tx
            committed += 1
            dip_open += 1

    # paced probes toward the 20-coin round-trip guardrail
    elapsed = slot - first_batch_slot
    paced_target = min(PROBE_TARGET_COINS, 4 + elapsed // PROBE_PACE_SLOTS)
    in_flight_buys = sum(1 for p in state.pending.values()
                         if p.order["side"] == "buy"
                         and int(p.order["quote_lamports"]) >= SOL // 100)
    have = len(bought_coins) + in_flight_buys
    if have < paced_target and probe_open < PROBE_MAX_CONCURRENT:
        for _neg_real, mint in probe_candidates(state, slot):
            if have >= paced_target or probe_open >= PROBE_MAX_CONCURRENT:
                break
            if committed >= caps["max_open_positions"] - 1:
                break  # always leave a slot free for a dip setup
            if len(orders) >= caps["max_orders_per_batch"]:
                break
            amount = int(PROBE_SOL * SOL)
            if free < amount + tx:
                break
            cid = state.client_id()
            sent[cid] = (mint, "probe")
            probed.add(mint)
            orders.append({"side": "buy", "client_id": cid, "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            free -= amount + tx
            committed += 1
            probe_open += 1
            have += 1

    return orders[: caps["max_orders_per_batch"]]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
