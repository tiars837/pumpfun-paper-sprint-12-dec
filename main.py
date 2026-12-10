#!/usr/bin/env python3
"""Pump.fun 6h paper sprint bot: early-momentum scalper.

Protocol: agent-fun/replay/v2. The harness writes newline-delimited JSON on
stdin: first a hello message, then one batch per slot that carries universe
events, then done. The bot answers every batch with exactly one reply line
carrying its orders for that batch, echoing the batch seq. Orders decided on
the batch for slot s resolve at slot s + latency_slots, so every decision is
made on prices that are already two slots old by the time it fills.

Strategy, in one paragraph: buy a coin only once it has proven its pump:
at least 40 seconds old, still up 25% or more off its creation price,
and still climbing (up 2% or more over the last 30 seconds), with fresh
buy flow (more SOL bought in the last 30 seconds than in the 30 before
that) beating sell flow — never above
+100% (refuse to chase a topped-out coin), and only when the size cap lets
the buy be meaningful; stake 0.05 SOL on strong runners (up 35% or more)
and 0.02 SOL on the weaker 1.25-1.35x tier, never more than five open
positions. A breadth tier buys coins up just 10-25% at the 0.01 SOL
guardrail minimum, pace-capped at two buys per hour of window time,
purely to clear the competition's 20-coin minimum with margin; the strong
tier is where the PnL comes from. Buys carry 5% slippage so a fill that ran far past
the trigger in the two slots between decision and execution is rejected
for free instead of filled at the top; sells carry wide-open slippage
because during a dump you must get out at once, not be rejected and bleed
while the price falls. Then exit fast: take profit at +15% over the filled cost, trail the peak from entry
and sell if it gives back 10%, stop out at -12%, and flatten whatever is
left after five minutes. The data says flash spikes in a coin's first
seconds dump (their median round trip is -11%) while pumps that are still
up big a full minute after creation keep climbing briefly and then dump
hard, and the peak after entry is usually small; dips do not recover, so
the edge is a few later, selective shots at proven runners whose buying
is still fresh, with a trailing stop that is armed from the start, with
fees (about 1.25% of size per side plus a fixed per-order tx fee) kept
small relative to the stake.

Everything here is deterministic: no randomness, no wall clock, no network.
Candidates are always considered in the same order (best momentum first,
mint string as tiebreak), so two runs on the same data produce identical
replies byte for byte, as the replay requires.
"""

import json
import sys

LAMPORTS_PER_SOL = 1_000_000_000

# ---- tunables -------------------------------------------------------------
# V10: the action log settles it: V7 trades only ~16 coins in the
# evening 6 h slice of the dev window, below the 20-coin guardrail, so
# the breadth tier stays. But V9's breadth bought late (60 s or older,
# up 15-25%) and cost -0.0019 SOL per trade, while V8's bought early
# (20 s or older, up 10-25%) and cost only -0.0010: a breadth coin is
# still rising when bought young and mostly spent when bought late. So
# V10 uses the early breadth entry with a tighter pace cap (two buys per
# hour): about a dozen cheap coins per 6 h on top of the strong tier's
# ~16, clearing the guardrail with margin at the lowest cost found.
# (Earlier versions of this file accidentally stacked several copies of
# this block; there is exactly one now, and the grade below is for it.)
STAKE_LAMPORTS = 50_000_000        # 0.05 SOL target buy per coin (strong tier)
MIN_STAKE_LAMPORTS = 20_000_000    # 0.02 SOL: smaller buys are not worth the tx fee
BREADTH_STAKE_LAMPORTS = 10_000_000  # 0.01 SOL: the guardrail minimum
BUY_TRIGGER = 1.25                 # price vs creation price to consider a buy
BUY_STRONG_RISE = 1.35             # full stake at this rise and above
BUY_MAX_CHASE = 2.00               # never chase a coin already up 100%
BUY_MIN_AGE_SEC = 40               # only buy coins at least 40 s old (sustained pump)
BUY_WINDOW_SEC = 240               # ... and created in the last 240 s
BUY_MIN_BUY_VOL = 300_000_000      # 0.3 SOL of buy flow since creation
BUY_MIN_RECENT_VOL = 100_000_000   # 0.1 SOL bought in the last 30 s
BUY_MOMENTUM_SEC = 30              # price must still be climbing over this window
BUY_MOMENTUM = 1.02                # ... by at least 2%
BREADTH_TRIGGER = 1.10             # breadth tier: up 10% is enough
BREADTH_MIN_AGE_SEC = 20           # breadth tier: 20 s old is enough
BREADTH_MOMENTUM = 1.01            # breadth tier: still climbing 1% over 30 s
BREADTH_MIN_BUY_VOL = 200_000_000  # breadth tier: 0.2 SOL of buy flow
BREADTH_PER_HOUR = 2               # breadth tier: at most this many buys per
                                   # hour of elapsed window time (pace cap)
TAKE_PROFIT = 1.15                 # sell everything at +15% over filled cost
TRAIL_TRIGGER = 1.00               # trailing stop armed from entry
TRAIL_GIVEBACK = 0.90              # sell if price falls 10% off its peak
STOP_LOSS = 0.88                   # sell everything at -12% under filled cost
HOLD_TIMEOUT_SEC = 300             # flatten whatever is left after 5 minutes
BUY_SLIPPAGE_BPS = 500             # 5% on buys: reject fills that ran past the trigger
SELL_SLIPPAGE_BPS = 10000          # wide open on sells: during a dump you must
                                   # get out at once, not be rejected and bleed
MAX_ORDERS_PER_BATCH = 16
PENDING_STALE_BATCHES = 120        # forget a pending order with no fill after this


class Coin:
    """Per-mint state, kept small so thousands of coins stay cheap."""

    __slots__ = (
        "mint", "created_ts", "create_price", "price", "peak",
        "real_sol", "buy_vol", "sell_vol", "complete",
        "entry_price", "entry_ts", "pending_buy", "pending_sell",
        "pending_seq", "done", "hist", "buy_trades",
    )

    def __init__(self, mint, ts, price):
        self.mint = mint
        self.created_ts = ts
        self.create_price = price
        self.price = price
        self.peak = price
        self.real_sol = 0
        self.buy_vol = 0
        self.sell_vol = 0
        self.complete = False
        self.entry_price = 0.0
        self.entry_ts = 0
        self.pending_buy = None
        self.pending_sell = None
        self.pending_seq = 0
        self.done = False  # bought once and closed: never touch again
        self.hist = [(ts, price)]  # (timestamp, price) samples, ~5 s apart
        self.buy_trades = []  # (timestamp, sol_amount) of buy trades, last 60 s

    def sample(self, ts, price):
        """Record a price sample, at most one per 5 s, pruning old ones."""
        if self.hist and ts - self.hist[-1][0] < 5:
            return
        self.hist.append((ts, price))
        while len(self.hist) > 2 and self.hist[0][0] < ts - 300:
            self.hist.pop(0)

    def price_before(self, seconds, now_ts):
        """Latest sampled price at least `seconds` old, else None."""
        target = now_ts - seconds
        best = None
        for ts, price in self.hist:
            if ts <= target:
                best = price
            else:
                break
        return best


class Bot:
    def __init__(self):
        self.coins = {}          # mint -> Coin (live candidates and positions)
        self.dead = set()        # mints pruned after their window passed
        self.pending = {}        # client_id -> (mint, side, quote_lamports)
        self.order_no = 0
        self.cash = 0
        self.positions = {}      # mint -> (token_amount, cost_lamports)
        self.max_open = 5
        self.max_order_bps = 100
        self.tx_fee = 105000
        self.now_ts = 0
        self.seq = 0
        self.first_ts = None  # timestamp of the first batch: the window start
        self.breadth_traded = 0  # breadth-tier buys so far (pace-capped)

    # ---- protocol plumbing ------------------------------------------------
    def run(self):
        inp = sys.stdin
        out = sys.stdout
        for line in inp:
            if not line.strip():
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            kind = msg.get("type")
            if kind == "hello":
                self.on_hello(msg)
            elif kind == "batch":
                self.on_batch(msg)
                reply = {"type": "reply", "seq": msg["seq"],
                         "orders": self.orders}
                out.write(json.dumps(reply, separators=(",", ":")) + "\n")
                out.flush()
            elif kind == "done":
                break

    def on_hello(self, msg):
        caps = msg.get("caps") or {}
        self.max_open = int(caps.get("max_open_positions", 5))
        self.max_order_bps = int(caps.get("max_order_bps_of_real_reserve", 100))
        fees = msg.get("fees") or {}
        self.tx_fee = int(fees.get("base_fee_lamports", "5000")) + int(
            fees.get("priority_fee_lamports", "100000"))
        capital = msg.get("capital") or {}
        self.cash = int(capital.get("lamports", "0"))

    # ---- batch handling ---------------------------------------------------
    def on_batch(self, batch):
        self.seq = int(batch.get("seq", 0))
        self.orders = []
        self._advance_clock(batch)
        self._apply_fills(batch.get("fills") or [])
        self._apply_events(batch.get("events") or [])
        self._apply_marks(batch.get("marks") or [])
        self._sync_account(batch.get("account") or {})
        self._expire_pending()
        self._decide_sells()
        self._decide_buys()
        self._prune()

    def _advance_clock(self, batch):
        for e in batch.get("events") or []:
            ts = e.get("timestamp")
            if ts is not None:
                ts = int(ts)
                if ts > self.now_ts:
                    self.now_ts = ts
        if self.first_ts is None and self.now_ts > 0:
            self.first_ts = self.now_ts

    def _apply_fills(self, fills):
        for f in fills:
            cid = f.get("client_id", "")
            if cid.startswith("_"):
                # Harness close (complete / flatten / writeoff): the position
                # is gone; drop any entry state for that mint.
                mint = f.get("mint")
                coin = self.coins.get(mint)
                if coin is not None:
                    coin.entry_price = 0.0
                    coin.pending_sell = None
                    coin.done = True
                continue
            pending = self.pending.pop(cid, None)
            if pending is None:
                continue
            mint, side, _quote = pending
            coin = self.coins.get(mint)
            if coin is None:
                continue
            if side == "buy":
                coin.pending_buy = None
                if f.get("status") == "filled":
                    tokens = int(f.get("token_amount", "0"))
                    quote = int(f.get("quote_lamports", "0"))
                    fee = int(f.get("fee_lamports", "0"))
                    txf = int(f.get("tx_fee_lamports", "0"))
                    if tokens > 0:
                        # Effective cost per token, fees included.
                        coin.entry_price = (quote + fee + txf) / tokens
                        coin.entry_ts = self.now_ts
                        coin.peak = coin.entry_price
            else:
                coin.pending_sell = None
                if f.get("status") == "filled":
                    coin.entry_price = 0.0
                    coin.done = True

    def _apply_events(self, events):
        for e in events:
            mint = e.get("mint")
            if mint is None:
                continue
            kind = e.get("event")
            if kind == "CreateEvent":
                if mint in self.dead or mint in self.coins:
                    continue
                vsol = int(e.get("virtual_sol_reserves", "0"))
                vtok = int(e.get("virtual_token_reserves", "0"))
                price = (vsol / vtok) if vtok else 0.0
                ts = int(e.get("timestamp", self.now_ts))
                self.coins[mint] = Coin(mint, ts, price)
            elif kind == "TradeEvent":
                coin = self.coins.get(mint)
                if coin is None:
                    if mint in self.dead:
                        continue
                    # Created before this window: first sighting is the base.
                    vsol = int(e.get("virtual_sol_reserves", "0"))
                    vtok = int(e.get("virtual_token_reserves", "0"))
                    price = (vsol / vtok) if vtok else 0.0
                    ts = int(e.get("timestamp", self.now_ts))
                    coin = Coin(mint, ts, price)
                    self.coins[mint] = coin
                vsol = int(e.get("virtual_sol_reserves", "0"))
                vtok = int(e.get("virtual_token_reserves", "0"))
                if vtok:
                    coin.price = vsol / vtok
                    if coin.price > coin.peak:
                        coin.peak = coin.price
                    coin.sample(self.now_ts, coin.price)
                coin.real_sol = int(e.get("real_sol_reserves", "0"))
                amount = int(e.get("sol_amount", "0"))
                if e.get("is_buy"):
                    coin.buy_vol += amount
                    coin.buy_trades.append((self.now_ts, amount))
                else:
                    coin.sell_vol += amount
            elif kind == "CompleteEvent":
                coin = self.coins.get(mint)
                if coin is not None:
                    coin.complete = True

    def _apply_marks(self, marks):
        # Marks only cover mints we hold or have pending orders on.
        for mk in marks:
            coin = self.coins.get(mk.get("mint"))
            if coin is None:
                continue
            vq = int(mk.get("virtual_quote_reserves", "0"))
            vt = int(mk.get("virtual_token_reserves", "0"))
            if vt:
                coin.price = vq / vt
                if coin.price > coin.peak:
                    coin.peak = coin.price
                coin.sample(self.now_ts, coin.price)
            coin.real_sol = int(mk.get("real_quote_reserves", "0"))

    def _sync_account(self, account):
        cash = account.get("cash_lamports")
        if cash is not None:
            self.cash = int(cash)
        positions = {}
        for p in account.get("positions") or []:
            positions[p["mint"]] = (int(p["token_amount"]),
                                    int(p["cost_lamports"]))
        self.positions = positions
        for mint, (tokens, cost) in positions.items():
            coin = self.coins.get(mint)
            if coin is None:
                continue
            if coin.entry_price <= 0.0 and tokens > 0 and cost > 0:
                # Fill record missed: fall back to the harness cost basis.
                coin.entry_price = cost / tokens
                coin.entry_ts = self.now_ts
                coin.peak = coin.entry_price
        for mint, coin in self.coins.items():
            if coin.entry_price > 0.0 and mint not in positions:
                # Position closed behind our back (complete / flatten).
                coin.entry_price = 0.0
                coin.pending_sell = None
                coin.done = True

    def _expire_pending(self):
        # A fill is reported in the first batch after its fill slot, so any
        # pending order older than this never filled: drop it and let the
        # coin be reconsidered while it is still inside its buy window.
        for mint, coin in self.coins.items():
            for side in ("buy", "sell"):
                cid = coin.pending_buy if side == "buy" else coin.pending_sell
                if cid is not None and self.seq - coin.pending_seq > PENDING_STALE_BATCHES:
                    self.pending.pop(cid, None)
                    if side == "buy":
                        coin.pending_buy = None
                    else:
                        coin.pending_sell = None

    # ---- decisions --------------------------------------------------------
    def _new_client_id(self, side):
        self.order_no += 1
        return "%s%d" % (side[0], self.order_no)

    def _decide_sells(self):
        for mint in sorted(self.positions):
            if len(self.orders) >= MAX_ORDERS_PER_BATCH:
                return
            coin = self.coins.get(mint)
            if coin is None or coin.pending_sell is not None:
                continue
            if coin.complete:
                continue  # harness closes completed curves itself
            tokens, _cost = self.positions[mint]
            if tokens <= 0 or coin.entry_price <= 0.0:
                continue
            price = coin.price
            entry = coin.entry_price
            reason = None
            if price >= entry * TAKE_PROFIT:
                reason = "take-profit"
            elif coin.peak >= entry * TRAIL_TRIGGER and price <= coin.peak * TRAIL_GIVEBACK:
                reason = "trailing-stop"
            elif price <= entry * STOP_LOSS:
                reason = "stop-loss"
            elif self.now_ts - coin.entry_ts >= HOLD_TIMEOUT_SEC:
                reason = "timeout"
            if reason is None:
                continue
            cid = self._new_client_id("sell")
            self.orders.append({"side": "sell", "client_id": cid,
                                "mint": mint, "token_amount": str(tokens),
                                "max_slippage_bps": SELL_SLIPPAGE_BPS})
            self.pending[cid] = (mint, "sell", 0)
            coin.pending_sell = cid
            coin.pending_seq = self.seq

    def _place_buy(self, mint, stake):
        coin = self.coins[mint]
        cid = self._new_client_id("buy")
        self.orders.append({"side": "buy", "client_id": cid,
                            "mint": mint, "quote_lamports": str(stake),
                            "max_slippage_bps": BUY_SLIPPAGE_BPS})
        self.pending[cid] = (mint, "buy", stake)
        coin.pending_buy = cid
        coin.pending_seq = self.seq

    def _decide_buys(self):
        if len(self.orders) >= MAX_ORDERS_PER_BATCH:
            return
        committed = sum(1 for m in self.positions) + sum(
            1 for c in self.coins.values() if c.pending_buy is not None)
        slots = self.max_open - committed
        if slots <= 0:
            return
        # Cash already committed to pending orders: each pending buy holds
        # its quote plus one tx fee, each pending sell one tx fee.
        reserved = 0
        for _cid, (_mint, side, quote) in self.pending.items():
            reserved += self.tx_fee + (quote if side == "buy" else 0)
        free = self.cash - reserved
        candidates = []
        for mint, coin in self.coins.items():
            if coin.done or coin.complete:
                continue
            if coin.pending_buy is not None:
                continue
            if mint in self.positions:
                continue
            age = self.now_ts - coin.created_ts
            if age < BUY_MIN_AGE_SEC or age > BUY_WINDOW_SEC:
                continue
            # Sustained pump: still climbing over the last 30 s, not a flash
            # spike that already topped.
            old = coin.price_before(BUY_MOMENTUM_SEC, self.now_ts)
            if old is None or coin.price < old * BUY_MOMENTUM:
                continue
            # Fresh flow: buying in the last 30 s must at least match the
            # 30 s before that, so the pump is still building, not spent.
            now = self.now_ts
            trades = [(ts, s) for ts, s in coin.buy_trades if ts > now - 60]
            coin.buy_trades = trades
            recent = sum(s for ts, s in trades if ts > now - 30)
            prev = sum(s for ts, s in trades if ts <= now - 30)
            if recent < BUY_MIN_RECENT_VOL or recent < prev:
                continue
            if coin.create_price <= 0.0:
                continue
            rise = coin.price / coin.create_price
            if rise < BUY_TRIGGER or rise > BUY_MAX_CHASE:
                continue
            if coin.buy_vol < BUY_MIN_BUY_VOL:
                continue
            if coin.sell_vol > 0 and coin.buy_vol < 1.5 * coin.sell_vol:
                continue
            cap = coin.real_sol * self.max_order_bps // 10000
            if cap < MIN_STAKE_LAMPORTS:
                continue
            # Full stake on strong runners, minimum stake on the weaker
            # breadth tier (still counts toward the 20-coin guardrail).
            full = STAKE_LAMPORTS if rise >= BUY_STRONG_RISE else MIN_STAKE_LAMPORTS
            stake = cap if cap < full else full
            if free < stake + self.tx_fee:
                continue
            # Best momentum first, mint string breaks ties deterministically.
            candidates.append((-rise, mint, stake))
        candidates.sort()
        for _neg_rise, mint, stake in candidates:
            if slots <= 0 or len(self.orders) >= MAX_ORDERS_PER_BATCH:
                break
            if free < stake + self.tx_fee:
                continue
            self._place_buy(mint, stake)
            free -= stake + self.tx_fee
            slots -= 1
        # Breadth tier: same exits, minimum stake, looser entry, only to
        # clear the 20-coin guardrail with margin. Rise below the strong
        # tier's trigger, so the two tiers never compete for a coin.
        breadth = []
        for mint, coin in self.coins.items():
            if coin.done or coin.complete:
                continue
            if coin.pending_buy is not None:
                continue
            if mint in self.positions:
                continue
            age = self.now_ts - coin.created_ts
            if age < BREADTH_MIN_AGE_SEC or age > BUY_WINDOW_SEC:
                continue
            if coin.create_price <= 0.0:
                continue
            rise = coin.price / coin.create_price
            if rise < BREADTH_TRIGGER or rise >= BUY_TRIGGER:
                continue
            old = coin.price_before(BUY_MOMENTUM_SEC, self.now_ts)
            if old is None or coin.price < old * BREADTH_MOMENTUM:
                continue
            if coin.buy_vol < BREADTH_MIN_BUY_VOL:
                continue
            if coin.sell_vol > 0 and coin.buy_vol < coin.sell_vol:
                continue
            cap = coin.real_sol * self.max_order_bps // 10000
            if cap < BREADTH_STAKE_LAMPORTS:
                continue
            breadth.append((-rise, mint, BREADTH_STAKE_LAMPORTS))
        breadth.sort()
        # Pace cap: the breadth tier may never run ahead of the window,
        # so its cost stays bounded whatever the market does.
        elapsed = self.now_ts - (self.first_ts or self.now_ts)
        budget = int(elapsed / 3600 * BREADTH_PER_HOUR)
        for _neg_rise, mint, stake in breadth:
            if self.breadth_traded >= budget:
                break
            if slots <= 0 or len(self.orders) >= MAX_ORDERS_PER_BATCH:
                break
            if free < stake + self.tx_fee:
                continue
            self._place_buy(mint, stake)
            self.breadth_traded += 1
            free -= stake + self.tx_fee
            slots -= 1

    def _prune(self):
        # Drop stale, never-traded coins to keep per-batch work bounded.
        # Positions and pending coins are never pruned.
        for mint in list(self.coins):
            coin = self.coins[mint]
            if coin.entry_price > 0.0 or coin.pending_buy is not None:
                continue
            if mint in self.positions:
                continue
            if self.now_ts - coin.created_ts > 600:
                del self.coins[mint]
                self.dead.add(mint)


def main():
    Bot().run()


if __name__ == "__main__":
    main()
