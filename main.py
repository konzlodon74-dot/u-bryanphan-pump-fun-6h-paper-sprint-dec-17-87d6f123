#!/usr/bin/env python3
"""Pump.fun 6H Paper Sprint bot.

Protocol agent-fun/replay/v2: a hello line first, then many batch lines,
each batch answered with one reply line carrying orders. Every decision is
keyed off the batch slot, never the wall clock, so replays are deterministic.
"""
import sys
import json

LAMPORTS = 1_000_000_000
MIN_BUY = 11_000_000            # skip orders below ~0.011 SOL
DESIRED_BUY = 250_000_000       # ~0.25 SOL per entry
MAX_POSITIONS = 5
MAX_ORDERS_PER_BATCH = 16
SLIPPAGE_BPS = 800

TAKE_PROFIT = 1.30              # +30% vs cost basis
TRAILING_DROP = 0.82            # sell if 18% below peak since entry
HARD_STOP = 0.84                # -16% vs cost basis
TIME_STOP_SLOTS = 6000
STALE_SLOTS = 3000
PAUSE_EQUITY = 7 * LAMPORTS
RESUME_EQUITY = 7_500_000_000


def to_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return default


class Coin:
    """Per-mint rolling state, updated from batch events and marks."""

    __slots__ = ("mint", "first_price", "last_price", "peak_price",
                 "buy_vol", "sell_vol", "buyers", "trades", "real_reserve",
                 "created_slot", "first_slot", "last_trade_slot",
                 "last_mark_slot", "completed")

    def __init__(self, mint, slot):
        self.mint = mint
        self.first_price = None
        self.last_price = None
        self.peak_price = None
        self.buy_vol = 0.0
        self.sell_vol = 0.0
        self.buyers = set()
        self.trades = 0
        self.real_reserve = 0
        self.created_slot = None
        self.first_slot = slot
        self.last_trade_slot = slot
        self.last_mark_slot = slot
        self.completed = False

    def note_price(self, price, slot):
        if price is None or price <= 0:
            return
        if self.first_price is None:
            self.first_price = price
        self.last_price = price
        if self.peak_price is None or price > self.peak_price:
            self.peak_price = price
        self.last_mark_slot = slot

    def decay(self, slots):
        # Half-life ~1500 slots so recent flow dominates the signal.
        if slots <= 0:
            return
        factor = 0.5 ** (slots / 1500.0)
        self.buy_vol *= factor
        self.sell_vol *= factor


class Bot:
    def __init__(self):
        self.coins = {}
        self.pending = {}        # client_id -> (mint, side)
        self.pending_mints = set()
        self.traded = set()      # mints with a filled buy (round-trip count)
        self.winners = set()
        self.entry_slot = {}     # mint -> slot of filled buy
        self.peak_since_entry = {}
        self.cost_price = {}     # mint -> lamports per token unit
        self.counter = 0
        self.paused = False
        self.last_slot = 0
        self.capital = 10 * LAMPORTS

    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    def next_id(self, side):
        self.counter += 1
        return "%s-%d" % (side, self.counter)

    # ---- hello / batch intake -------------------------------------------
    def on_hello(self, msg):
        cap = msg.get("capital") or {}
        self.capital = to_int(cap.get("lamports"), self.capital) or self.capital

    def ingest(self, msg, slot):
        # Decay volumes for coins touched this batch by elapsed slots.
        elapsed = max(0, slot - self.last_slot)
        touched = set()
        for ev in msg.get("events") or []:
            if not isinstance(ev, dict):
                continue
            mint = ev.get("mint")
            if not mint:
                continue
            c = self.coin(mint, slot)
            if mint not in touched:
                c.decay(elapsed)
                touched.add(mint)
            etype = ev.get("type") or ev.get("kind") or ""
            # Infer event kind from fields when no explicit type is present.
            if "sol_amount" in ev or "is_buy" in ev:
                sol = to_int(ev.get("sol_amount"))
                if ev.get("is_buy"):
                    c.buy_vol += sol
                    user = ev.get("user")
                    if user:
                        c.buyers.add(user)
                else:
                    c.sell_vol += sol
                c.trades += 1
                c.last_trade_slot = to_int(ev.get("slot"), slot)
                if to_int(ev.get("real_sol_reserves")) > 0:
                    c.real_reserve = to_int(ev.get("real_sol_reserves"))
                vq = to_int(ev.get("virtual_sol_reserves"))
                vt = to_int(ev.get("virtual_token_reserves"))
                if vq > 0 and vt > 0:
                    c.note_price(vq / vt, slot)
            elif "creator" in ev or "symbol" in ev or etype == "create":
                c.created_slot = to_int(ev.get("slot"), slot)
            elif etype == "complete" or ev.get("complete"):
                c.completed = True
            if ev.get("completed") or ev.get("is_complete"):
                c.completed = True
        for mk in msg.get("marks") or []:
            if not isinstance(mk, dict):
                continue
            mint = mk.get("mint")
            if not mint:
                continue
            c = self.coin(mint, slot)
            if mint not in touched:
                c.decay(elapsed)
                touched.add(mint)
            vq = to_int(mk.get("virtual_quote_reserves"))
            vt = to_int(mk.get("virtual_token_reserves"))
            if vq > 0 and vt > 0:
                c.note_price(vq / vt, slot)
            if to_int(mk.get("real_quote_reserves")) > 0:
                c.real_reserve = to_int(mk.get("real_quote_reserves"))
        for fill in msg.get("fills") or []:
            if not isinstance(fill, dict):
                continue
            cid = fill.get("client_id")
            pend = self.pending.pop(cid, None)
            mint = fill.get("mint") or (pend[0] if pend else None)
            side = fill.get("side") or (pend[1] if pend else None)
            if mint:
                self.pending_mints.discard(mint)
            if fill.get("status") != "filled" or not mint:
                continue
            if side == "buy":
                self.traded.add(mint)
                self.entry_slot[mint] = slot
                tokens = to_int(fill.get("token_amount"))
                quote = to_int(fill.get("quote_lamports"))
                if tokens > 0 and quote > 0:
                    self.cost_price[mint] = quote / tokens
                c = self.coins.get(mint)
                if c and c.last_price:
                    self.peak_since_entry[mint] = c.last_price
            elif side == "sell":
                self.entry_slot.pop(mint, None)
                self.peak_since_entry.pop(mint, None)
                self.cost_price.pop(mint, None)

    # ---- decision logic --------------------------------------------------
    def decide(self, msg, slot):
        account = msg.get("account") or {}
        cash = to_int(account.get("cash_lamports"))
        positions = {}
        for p in account.get("positions") or []:
            if isinstance(p, dict) and p.get("mint") and to_int(p.get("token_amount")) > 0:
                positions[p["mint"]] = p

        # Equity estimate for the drawdown pause.
        equity = cash
        for mint, p in positions.items():
            c = self.coins.get(mint)
            if c and c.last_price:
                equity += int(c.last_price * to_int(p.get("token_amount")))
            else:
                equity += to_int(p.get("cost_lamports"))
        if self.paused and equity >= RESUME_EQUITY:
            self.paused = False
        elif not self.paused and equity > 0 and equity < PAUSE_EQUITY:
            self.paused = True

        orders = []

        # Exits first: free up a position slot before considering entries.
        for mint, p in positions.items():
            if len(orders) >= MAX_ORDERS_PER_BATCH:
                break
            if mint in self.pending_mints:
                continue
            c = self.coins.get(mint)
            price = c.last_price if c else None
            tokens = to_int(p.get("token_amount"))
            cost = to_int(p.get("cost_lamports"))
            basis = self.cost_price.get(mint)
            if basis is None and tokens > 0 and cost > 0:
                basis = cost / tokens
            if price and mint in self.peak_since_entry:
                if price > self.peak_since_entry[mint]:
                    self.peak_since_entry[mint] = price
            elif price:
                self.peak_since_entry[mint] = price
            peak = self.peak_since_entry.get(mint)
            held = slot - self.entry_slot.get(mint, slot)
            sell = False
            if c and c.completed:
                sell = True
            elif price and basis:
                if price >= basis * TAKE_PROFIT:
                    sell = True
                    self.winners.add(mint)
                elif price <= basis * HARD_STOP:
                    sell = True
                elif peak and price <= peak * TRAILING_DROP and peak > basis * 1.08:
                    sell = True
                    if price > basis:
                        self.winners.add(mint)
            if not sell and c:
                total = c.buy_vol + c.sell_vol
                if total > 0.3 * LAMPORTS and c.sell_vol > 0.65 * total and held > 200:
                    sell = True  # momentum death
                elif held > TIME_STOP_SLOTS:
                    sell = True
                elif slot - c.last_mark_slot > STALE_SLOTS and held > 500:
                    sell = True
            if sell and tokens > 0:
                cid = self.next_id("sell")
                orders.append({"side": "sell", "client_id": cid, "mint": mint,
                               "token_amount": str(tokens),
                               "max_slippage_bps": SLIPPAGE_BPS})
                self.pending[cid] = (mint, "sell")
                self.pending_mints.add(mint)

        # Entries: only with a free slot, cash, and no pause.
        selling = {o["mint"] for o in orders if o["side"] == "sell"}
        open_count = len(positions) - len(selling) + sum(
            1 for _, s in self.pending.values() if s == "buy")
        if self.paused or open_count >= MAX_POSITIONS:
            return orders

        # Endgame relaxation so the 20-mint guardrail is comfortably met.
        distinct = len(self.traded)
        relax = 0.0
        if slot > 30000 and distinct < 22:
            relax = min(1.0, (slot - 30000) / 15000.0 + (22 - distinct) * 0.08)
        min_reserve = (1.5 - 0.9 * relax) * LAMPORTS
        min_buyers = max(3, int(round(8 - 5 * relax)))
        min_share = 0.65 - 0.15 * relax
        min_gain = 1.05 - 0.04 * relax
        max_gain = 2.20 + 0.8 * relax
        prefer_fresh = distinct < 25

        candidates = []
        for mint, c in self.coins.items():
            if mint in positions or mint in self.pending_mints or c.completed:
                continue
            if prefer_fresh and mint in self.traded and mint not in self.winners:
                continue
            born = c.created_slot if c.created_slot is not None else c.first_slot
            age = slot - born
            if age < 20 or age > 6000 + int(6000 * relax):
                continue
            if c.real_reserve < min_reserve:
                continue
            if len(c.buyers) < min_buyers or c.trades < 8:
                continue
            total = c.buy_vol + c.sell_vol
            if total < (0.5 - 0.3 * relax) * LAMPORTS:
                continue
            share = c.buy_vol / total if total > 0 else 0
            if share < min_share:
                continue
            if not c.first_price or not c.last_price:
                continue
            gain = c.last_price / c.first_price
            if gain < min_gain or gain > max_gain:
                continue
            if slot - c.last_trade_slot > 1500:
                continue
            # Momentum score: flow share, volume, buyers, reserve, trend.
            score = (share * 3.0 + min(total / LAMPORTS, 10.0) * 0.25
                     + min(len(c.buyers), 40) * 0.05
                     + min(c.real_reserve / LAMPORTS, 20.0) * 0.05
                     + (gain - 1.0) * 1.5)
            if mint not in self.traded:
                score += 0.5
            candidates.append((score, mint, c))
        candidates.sort(key=lambda x: (-x[0], x[1]))

        for score, mint, c in candidates:
            if open_count >= MAX_POSITIONS or len(orders) >= MAX_ORDERS_PER_BATCH:
                break
            cap = c.real_reserve * 9 // 1000  # stay under 1% of real reserve
            size = min(DESIRED_BUY, cap, int(cash * 0.35))
            if size < MIN_BUY:
                continue
            cid = self.next_id("buy")
            orders.append({"side": "buy", "client_id": cid, "mint": mint,
                           "quote_lamports": str(size),
                           "max_slippage_bps": SLIPPAGE_BPS})
            self.pending[cid] = (mint, "buy")
            self.pending_mints.add(mint)
            cash -= size
            open_count += 1
        return orders

    def on_batch(self, msg):
        slot = to_int(msg.get("slot"), self.last_slot)
        self.ingest(msg, slot)
        orders = self.decide(msg, slot)
        self.last_slot = slot
        return orders


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        mtype = msg.get("type")
        if mtype == "hello":
            try:
                bot.on_hello(msg)
            except Exception:
                pass
        elif mtype == "batch":
            seq = msg.get("seq")
            try:
                orders = bot.on_batch(msg)
            except Exception:
                orders = []  # always answer the batch, even on error
            out.write(json.dumps({"type": "reply", "seq": seq,
                                  "orders": orders}) + "\n")
            out.flush()
        elif mtype == "done":
            break


if __name__ == "__main__":
    main()
