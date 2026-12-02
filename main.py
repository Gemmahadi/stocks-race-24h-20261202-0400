"""Stocks race bot v3: two-layer trend + dip-bounce, kind-aware exits,
partial profit-taking.

Layers (all decisions from 1-minute closes only; integer math; no clock,
no network, no randomness):
  * TREND: trailing 120-bar return clears TE bps with the 60-bar return also
    positive -> buy 40% of equity. Held with a wide trailing stop
    (TRAIL_T bps below peak) and a trend-fade exit (120-bar return turns
    negative). No fixed take-profit on the full position; instead half the
    position is banked at T_HALF_TP bps above entry (0 disables) and the
    rest rides the trailing stop / fade exit.
  * DIP: close sits DIP_D bps or more below its 60-bar EMA and the latest
    close is up (bounce confirmation) -> buy 25% of equity. Half is banked
    at TP1_D bps above entry; the rest exits at TP2_D, hard stop SL_D, or
    trailing TRAIL_D. The bounce's next-30-minute drift is only ~+25 bps
    against a ~35-40 bps round trip, so the edge lives in the asymmetric
    payoff (winners run to TP2, losers stop at SL_D) and in banking half
    early; the layer is roughly breakeven alone and exists mainly to clear
    the race's 20-trade bar with capped downside.
  * One position per symbol; exits follow the entry kind. After a FULL exit,
    that symbol may not re-enter for COOLDOWN bars.

Why this shape: the dev window's money sits in multi-hour trends (the US
morning rally); rotation/re-balance churn loses (the house momentum baseline
scores -$36.40 on dev). Dip-bounces add the trade count the trend layer
alone cannot reach (~4-6 trades/day).

Determinism: integer arithmetic only, fixed iteration orders, no randomness,
no wall clock, no files. Two runs on the same bars emit identical orders.

Protocol: agent-fun/bars-replay/v1 via the vendored kit shim.
decide() returns (orders, kinds): kinds maps a buy order's client_id to its
entry kind ("trend"/"dip") so the fill can be tagged with it.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# ---------------------------------------------------------------- parameters
PARAMS = {
    "UNIVERSE": ["NVDAX", "TSLAX", "QQQX"],
    "TW": 120,            # trend window, bars
    "TE": 120,            # trend entry: trailing TW return must clear this, bps
    "TE_R60": 20,         # trend entry: trailing 60-bar return must clear this, bps
    "T_SIZE": 40,         # trend size, % of equity
    "TRAIL_T": 200,       # trend trailing stop below peak, bps
    "T_HALF_TP": 250,     # trend: bank half this far above entry, bps (0 = off)
    "EMA_W": 60,          # dip reference EMA window, bars
    "DIP_D": 60,          # dip entry: close this far below EMA, bps
    "D_SIZE": 25,         # dip size, % of equity
    "TP1_D": 70,          # dip: bank half this far above entry, bps
    "TP2_D": 120,         # dip: exit rest this far above entry, bps
    "SL_D": 40,           # dip hard stop below entry, bps
    "TRAIL_D": 60,        # dip trailing stop below peak, bps
    "COOLDOWN": 5,        # bars after a full exit before the symbol re-enters
    # Patience backstop: the race needs >= 20 trades; on a quiet window the
    # selective rules may starve. Past RELAX_BAR with fewer than
    # RELAX_TRADES fills, relax the dip threshold and cooldown so the bot
    # still trades (missing the bar costs far more than a few -EV fills).
    # Stage 2 is the last resort for a very quiet day.
    "RELAX_BAR": 720,
    "RELAX_TRADES": 10,
    "RELAX_DIP_D": 40,
    "RELAX_COOLDOWN": 0,
    "RELAX2_BAR": 1100,
    "RELAX2_TRADES": 15,
    "RELAX2_DIP_D": 20,
    "RELAX2_COOLDOWN": 0,
    "MAX_SLIP": 200,      # max_slippage_bps on every order
}

BPS = 10000


def ret_bps(closes, w):
    """Trailing w-bar return in bps, integer math (floor division)."""
    if len(closes) <= w:
        return None
    c0 = closes[-1 - w]
    c1 = closes[-1]
    return (c1 - c0) * BPS // c0


def ema_gap(closes, st, sym, w):
    """Gap of the latest close below its w-bar integer EMA, in bps (negative
    when below), or None before w closes. Keeps a running EMA in st[sym] =
    [e_scaled_x1000, n_consumed]: O(1) amortised per bar, and bit-identical
    to recomputing the EMA from scratch (same seed, same update order)."""
    if len(closes) < w:
        return None
    ent = st.get(sym)
    if ent is None:
        ent = [closes[0] * 1000, 1]
        st[sym] = ent
    while ent[1] < len(closes):
        c = closes[ent[1]]
        ent[0] = (2000 * c + ent[0] * (w - 1)) // (w + 1)
        ent[1] += 1
    e = ent[0]
    return (closes[-1] * 1000 - e) * BPS // e


def decide(ctx):
    """Pure decision function. ctx: seq, t, closes {sym: [int]}, pos
    {sym: {qty, cost, entry, peak, entry_seq, kind, half}}, cash, equity,
    depth {sym: [int]}, symbols [str], last_exit {sym: seq}, _ema {sym: state}.
    Returns (orders, kinds): kinds maps buy client_id -> 'trend'/'dip'."""
    seq = ctx["seq"]
    closes = ctx["closes"]
    pos = ctx["pos"]
    last_exit = ctx["last_exit"]
    orders = []
    kinds = {}
    bought = set()
    P = PARAMS

    def sell_all(sym):
        p = pos.get(sym)
        if p is not None and p["qty"] > 0:
            orders.append({"side": "sell", "symbol": sym, "qty": p["qty"],
                           "client_id": "s%d-%s" % (seq, sym),
                           "max_slippage_bps": P["MAX_SLIP"]})
            last_exit[sym] = seq

    def sell_half(sym):
        p = pos.get(sym)
        if p is not None and p["qty"] > 1 and not p.get("half"):
            q = p["qty"] // 2
            if q > 0:
                orders.append({"side": "sell", "symbol": sym, "qty": q,
                               "client_id": "h%d-%s" % (seq, sym),
                               "max_slippage_bps": P["MAX_SLIP"]})
                p["half"] = True

    def buy(sym, pct, kind):
        if sym in bought or (sym in pos and pos[sym]["qty"] > 0):
            return
        notional = pct * ctx["equity"] // 100
        cash_left = ctx["cash"] - sum(o["notional_quote_units"] for o in orders
                                      if o["side"] == "buy")
        if notional > cash_left:
            notional = cash_left
        if notional < 1_000_000:
            return
        cid = "b%d-%s" % (seq, sym)
        orders.append({"side": "buy", "symbol": sym,
                       "notional_quote_units": notional, "client_id": cid,
                       "max_slippage_bps": P["MAX_SLIP"]})
        kinds[cid] = kind
        bought.add(sym)

    # ---- exits, by entry kind
    for sym in sorted(pos):
        p = pos[sym]
        if p["qty"] <= 0:
            continue
        c = closes[sym][-1]
        if p.get("kind") == "trend":
            if P["T_HALF_TP"] > 0 and not p.get("half") \
                    and c * BPS >= p["entry"] * (BPS + P["T_HALF_TP"]):
                sell_half(sym)
            elif c * BPS <= p["peak"] * (BPS - P["TRAIL_T"]):
                sell_all(sym)
            else:
                r = ret_bps(closes[sym], P["TW"])
                if r is not None and r < 0:
                    sell_all(sym)
        else:  # dip
            if c * BPS >= p["entry"] * (BPS + P["TP2_D"]):
                sell_all(sym)
            elif not p.get("half") and c * BPS >= p["entry"] * (BPS + P["TP1_D"]):
                sell_half(sym)
            elif c * BPS <= p["peak"] * (BPS - P["TRAIL_D"]):
                sell_all(sym)
            elif c * BPS <= p["entry"] * (BPS - P["SL_D"]):
                sell_all(sym)

    # ---- entries
    tr = ctx.get("trades", 0)
    if seq >= P["RELAX2_BAR"] and tr < P["RELAX2_TRADES"]:
        dip_d, cooldown = P["RELAX2_DIP_D"], P["RELAX2_COOLDOWN"]
    elif seq >= P["RELAX_BAR"] and tr < P["RELAX_TRADES"]:
        dip_d, cooldown = P["RELAX_DIP_D"], P["RELAX_COOLDOWN"]
    else:
        dip_d, cooldown = P["DIP_D"], P["COOLDOWN"]
    for sym in P["UNIVERSE"]:
        if sym in pos and pos[sym]["qty"] > 0:
            continue
        if sym in bought:
            continue
        if seq - last_exit.get(sym, -10 ** 9) < cooldown:
            continue
        cs = closes.get(sym, [])
        if len(cs) <= P["TW"]:
            continue
        r = ret_bps(cs, P["TW"])
        r60 = ret_bps(cs, 60)
        if r is not None and r > P["TE"] and r60 is not None and r60 > P["TE_R60"]:
            buy(sym, P["T_SIZE"], "trend")
            continue
        gap = ema_gap(cs, ctx["_ema"], sym, P["EMA_W"])
        up = len(cs) >= 2 and cs[-1] > cs[-2]
        if gap is not None and gap <= -dip_d and up:
            buy(sym, P["D_SIZE"], "dip")
    return orders, kinds


# ---------------------------------------------------------------- position bookkeeping

def apply_fills(pos, fills, closes, kinds=None):
    """Fold a batch's fills into the position bookkeeping. A new position
    takes its kind from kinds[client_id] ('trend'/'dip', default 'dip').
    Shared by the live bot and the offline backtester: one implementation."""
    kinds = kinds or {}
    for f in fills:
        if f.get("status") != "filled":
            continue
        sym = f["symbol"]
        if f["side"] == "buy":
            q = int(f["qty"])
            if q <= 0:
                continue
            p = pos.get(sym)
            if p is None:
                pos[sym] = {"qty": q, "cost": int(f["notional_quote_units"]),
                            "entry": int(f["price"]), "peak": int(f["price"]),
                            "entry_seq": int(f.get("fill_bar", 0)),
                            "kind": kinds.get(f.get("client_id"), "dip"),
                            "half": False}
            else:
                p["qty"] += q
                p["cost"] += int(f["notional_quote_units"])
        else:
            p = pos.get(sym)
            if p is None:
                continue
            q = int(f["qty"])
            before = p["qty"]
            p["qty"] -= q
            if before > 0:
                p["cost"] = p["cost"] * p["qty"] // before if p["qty"] > 0 else 0
            if p["qty"] <= 0:
                del pos[sym]


def update_peaks(pos, closes):
    for sym in list(pos):
        cs = closes.get(sym)
        if cs and cs[-1] > pos[sym]["peak"]:
            pos[sym]["peak"] = cs[-1]


# ---------------------------------------------------------------- protocol wiring

HIST = {}
POS = {}
LAST_EXIT = {}
PENDING_KIND = {}
EMA_STATE = {}
TRADES = 0


def on_hello(state):
    global TRADES
    HIST.clear()
    POS.clear()
    LAST_EXIT.clear()
    PENDING_KIND.clear()
    EMA_STATE.clear()
    TRADES = 0
    for sym in state.symbols:
        HIST[sym] = []


def on_batch(state, batch):
    global TRADES
    if state.warming_up:
        return []
    for bar in batch["bars"]:
        HIST.setdefault(bar["symbol"], []).append(int(bar["c"]))
    for f in batch.get("fills", []):
        if f.get("status") == "filled":
            TRADES += 1
    kinds = dict(PENDING_KIND)
    PENDING_KIND.clear()
    apply_fills(POS, batch.get("fills", []), HIST, kinds)
    # Sync quantities with the account (authoritative); keep entry/peak/kind.
    held = set(state.positions)
    for sym in list(POS):
        if sym not in held:
            del POS[sym]
        else:
            POS[sym]["qty"] = state.positions[sym].qty
            POS[sym]["cost"] = state.positions[sym].cost
    for sym, h in state.positions.items():
        if sym not in POS:
            c = HIST.get(sym, [0])[-1] if HIST.get(sym) else 0
            POS[sym] = {"qty": h.qty, "cost": h.cost, "entry": c, "peak": c,
                        "entry_seq": state.seq, "kind": "dip", "half": False}
    update_peaks(POS, HIST)
    ctx = {"seq": state.seq, "t": state.t, "closes": HIST, "pos": POS,
           "cash": state.cash, "equity": state.equity,
           "depth": {s: state.depth_at(s) for s in state.symbols},
           "symbols": list(state.symbols), "last_exit": LAST_EXIT,
           "_ema": EMA_STATE, "trades": TRADES}
    orders, kinds = decide(ctx)
    PENDING_KIND.update(kinds)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch, on_hello=on_hello)
