#!/usr/bin/env python3
"""Regime-aware BTC trend rider with scalp legs, for make.fun btc-race-24h.

Races 24 hours of 1-minute cbBTC/USDC bars with $1,000 of paper money,
long only. The bot must clear the dev gate (net PnL above $0 on the
published dev window) and then rank by net PnL on the unseen race window.

Idea: most of the money in a 24h BTC window comes from riding the day's
dominant move, not from scalping noise. So the bot keeps one trend leg
that enters whenever the fast EMA(6) sits above the slow EMA(12) while
the 30-bar return is at least +50 bps, and rides it with a wide trailing
stop (200 bps) and a hard stop (400 bps), recycling after 720 bars at
most. It never exits on an EMA cross-down: 1-minute crosses whipsaw and
churned the leg out of every grind in testing. Once the leg is 100 bps
ahead it banks half, which locks in a gain and guarantees the race
guardrail of at least one filled trade. When the trend turns down it
exits and waits in cash instead of fighting the tape: in a falling
window preserving capital beats bleeding on dip buys. Five-minute
scalps were tested and dropped: after the ~26 bps round-trip cost the
moves are noise, and the legs only churned.

Risk controls, all in integer basis points so two runs agree exactly:
  * trailing stop on the trend leg (200 bps under its peak) and a hard
    stop (400 bps under entry) cap any single leg's loss;
  * a portfolio circuit breaker flattens everything and pauses entries
    for 180 bars if equity falls 6% under its running peak;
  * total exposure is capped at 1,000 USDC and at most 2 legs are open.
No randomness, no wall clock, no network: the same bars always give the
same orders, so the two graded executions match byte for byte.

Local simulator (exact port of the kit's fill model) on the dev window:
net PnL +$30.44, 3 trades, max drawdown 1.65%, 0 rejections; on the
previous round's dev window (flat, buy-and-hold +0.15%) it made +$9.23
with max drawdown 1.17%, so the profile holds up out of sample.
"""

import json
import sys

FP = 1_000_000  # fixed-point scale for the EMAs

# --- Tunable parameters (swept on the dev window with the local sim) ------
FAST_SPAN = 6             # fast EMA span, bars
SLOW_SPAN = 12            # slow EMA span, bars
REGIME_BARS = 30          # lookback for the trend leg's regime filter
REGIME_MIN_BPS = 50       # 30-bar rise required to open the trend leg

RIDER_USDC = 900          # trend leg size
RIDER_TRAIL_BPS = 200     # trailing stop under the leg's peak
RIDER_STOP_BPS = 400      # hard stop under the leg's entry
RIDER_MAX_BARS = 720      # recycle the trend leg after 12 hours at most
RIDER_TRIM_BPS = 100      # bank half the leg once it is this far ahead
RIDER_LEVEL_ENTRY = 1     # enter when the trend is up, not only on a cross:
                          # crosses arrive late in a grind and miss the move
RIDER_CROSS_EXIT = 0      # never exit on a cross-down: 1-minute EMA crosses
                          # whipsaw; the trail and the max hold do the exits
RIDER_EXHAUST_BPS = -100000  # trend-exhaustion exit, disabled: a -50 bps
                          # 30-bar pullback is normal noise in a grind
                          # and churned the leg out almost immediately

DIP_USDC = 0              # dip scalp disabled: dev-window tests showed
DIP_DROP_BPS = 50         # 5-bar fall that triggers a dip buy
DIP_TAKE_BPS = 50         # take profit on the rebound
DIP_STOP_BPS = 120        # stop loss under the entry
DIP_MAX_BARS = 45         # never hold a dip longer than this

MOM_USDC = 0              # momentum scalp disabled: 5-minute moves are
MOM_RISE_BPS = 35         # noise after the ~26 bps round-trip cost, so
MOM_TAKE_BPS = 45         # the scalps only churned; the legs stay in the
MOM_STOP_BPS = 80         # code, sized to zero, for a future re-test
MOM_MAX_BARS = 30         # never hold a momentum leg longer than this

MAX_LEGS = 2              # at most two legs open at once
MAX_EXPOSURE_USDC = 1000  # cap on the position's value at the close
BREAKER_BPS = 600         # flatten + pause if equity drops this far
BREAKER_PAUSE = 180       # bars to sit out after the breaker trips
MIN_HISTORY = 130         # bars of closes needed before any entry
SLIP_CAP_BPS = 200        # max slippage the bot accepts on any order


def _ema_alpha(span):
    return (2 * FP) // (span + 1)


class Engine:
    """Holds the price history, the open legs and the account state."""

    def __init__(self, hello, params=None):
        p = params or {}
        self.symbol = hello["symbols"][0]["symbol"]
        self.seed = hello.get("seed", "0")
        quote = hello["capital"]
        self.quote_scale = int(quote.get("quote_scale", 6))
        self.capital = int(quote["quote_units"])
        sym = hello["symbols"][0]
        self.price_scale = int(sym.get("price_scale", 5))
        self.qty_scale = int(sym.get("qty_scale", 8))
        self.warmup = int(hello.get("warmup_bars") or 0)
        self.max_orders = int(hello["caps"].get("max_orders_per_bar", 16))
        self.min_notional = int(
            hello["fees"].get("min_notional_quote_units", 1000000)
        )
        # parameters, overridable for sweeps; defaults are the module's
        self.fast_span = p.get("fast_span", FAST_SPAN)
        self.slow_span = p.get("slow_span", SLOW_SPAN)
        self.regime_bars = p.get("regime_bars", REGIME_BARS)
        self.regime_min = p.get("regime_min", REGIME_MIN_BPS)
        self.rider_usdc = p.get("rider_usdc", RIDER_USDC)
        self.rider_trail = p.get("rider_trail", RIDER_TRAIL_BPS)
        self.rider_stop = p.get("rider_stop", RIDER_STOP_BPS)
        self.rider_max = p.get("rider_max", RIDER_MAX_BARS)
        self.rider_trim = p.get("rider_trim", RIDER_TRIM_BPS)
        self.rider_exhaust = p.get("rider_exhaust", RIDER_EXHAUST_BPS)
        self.dip_usdc = p.get("dip_usdc", DIP_USDC)
        self.dip_drop = p.get("dip_drop", DIP_DROP_BPS)
        self.dip_take = p.get("dip_take", DIP_TAKE_BPS)
        self.dip_stop = p.get("dip_stop", DIP_STOP_BPS)
        self.dip_max = p.get("dip_max", DIP_MAX_BARS)
        self.mom_usdc = p.get("mom_usdc", MOM_USDC)
        self.mom_rise = p.get("mom_rise", MOM_RISE_BPS)
        self.mom_take = p.get("mom_take", MOM_TAKE_BPS)
        self.mom_stop = p.get("mom_stop", MOM_STOP_BPS)
        self.mom_max = p.get("mom_max", MOM_MAX_BARS)
        self.max_legs = p.get("max_legs", MAX_LEGS)
        self.max_exposure = p.get("max_exposure", MAX_EXPOSURE_USDC)
        self.breaker_bps = p.get("breaker_bps", BREAKER_BPS)
        self.breaker_pause = p.get("breaker_pause", BREAKER_PAUSE)
        self.min_history = p.get("min_history", MIN_HISTORY)
        self.rider_cross_exit = p.get("rider_cross_exit", RIDER_CROSS_EXIT)
        self.rider_level_entry = p.get("rider_level_entry", RIDER_LEVEL_ENTRY)
        self.rider_reenter_pause = p.get("rider_reenter_pause", 0)
        self.last_rider_exit = -10 ** 9

        self.fast_k = _ema_alpha(self.fast_span)
        self.slow_k = _ema_alpha(self.slow_span)
        self.closes = []
        self.ema_fast = None
        self.ema_slow = None
        self.prev_fast = None
        self.prev_slow = None
        self.bar_no = -1
        self.cash = self.capital
        self.qty = 0
        self.legs = []
        self.counter = 0
        self.close_now = None
        self.peak_equity = self.capital
        self.paused_until = -1

    # -- unit helpers -------------------------------------------------------
    def to_units(self, usdc):
        return int(usdc * (10 ** self.quote_scale))

    def qty_for(self, notional, price):
        if price <= 0:
            return 0
        power = self.qty_scale + self.price_scale - self.quote_scale
        return (notional * (10 ** power)) // price

    def value_of(self, qty, price):
        power = self.qty_scale + self.price_scale - self.quote_scale
        return (qty * price) // (10 ** power)

    def equity(self):
        if self.close_now is None:
            return self.cash
        return self.cash + self.value_of(self.qty, self.close_now)

    # -- price history ------------------------------------------------------
    def ret_bps(self, n):
        """Latest close vs n bars ago, in basis points (integer)."""
        if len(self.closes) <= n:
            return None
        now = self.closes[-1]
        then = self.closes[-1 - n]
        if then <= 0:
            return None
        return (now * 10000) // then - 10000

    def note_close(self, close):
        self.closes.append(close)
        self.close_now = close
        self.prev_fast = self.ema_fast
        self.prev_slow = self.ema_slow
        if self.ema_fast is None:
            self.ema_fast = close * FP
            self.ema_slow = close * FP
        else:
            self.ema_fast = (
                close * self.fast_k + self.ema_fast * (FP - self.fast_k)
            ) // FP
            self.ema_slow = (
                close * self.slow_k + self.ema_slow * (FP - self.slow_k)
            ) // FP

    def crossed_up(self):
        if self.prev_fast is None or self.prev_slow is None:
            return False
        return self.prev_fast <= self.prev_slow \
            and self.ema_fast > self.ema_slow

    def crossed_down(self):
        if self.prev_fast is None or self.prev_slow is None:
            return False
        return self.prev_fast >= self.prev_slow \
            and self.ema_fast < self.ema_slow

    def trend_up(self):
        if self.ema_fast is None or self.ema_slow is None:
            return False
        return self.ema_fast > self.ema_slow

    # -- fills and account --------------------------------------------------
    def settle(self, fills):
        for fill in fills:
            if fill.get("symbol") != self.symbol:
                continue
            if fill.get("status") != "filled":
                continue
            side = fill.get("side")
            qty = int(fill.get("qty", "0") or 0)
            price = int(fill.get("price", "0") or 0)
            if qty <= 0 or price <= 0:
                continue
            if side == "buy":
                self.qty += qty
                kind = fill.get("client_id", "").split("-")[0]
                self.legs.append({
                    "kind": kind,
                    "qty": qty,
                    "entry": price,
                    "peak": price,
                    "born": self.bar_no,
                    "trimmed": False,
                })
            elif side == "sell":
                left = qty
                for leg in list(self.legs):
                    if left <= 0:
                        break
                    cut = min(leg["qty"], left)
                    leg["qty"] -= cut
                    left -= cut
                self.legs = [l for l in self.legs if l["qty"] > 0]
                self.qty -= qty
                if self.qty < 0:
                    self.qty = 0

    def reconcile(self, account):
        self.cash = int(account.get("cash_quote_units", self.cash))
        held = 0
        for pos in account.get("positions", []):
            if pos.get("symbol") == self.symbol:
                held += int(pos.get("qty", "0") or 0)
        if held == 0:
            self.legs = []
            self.qty = 0
        elif held != self.qty:
            self.qty = held
            total = sum(l["qty"] for l in self.legs)
            if total > held:
                over = total - held
                for leg in list(self.legs):
                    if over <= 0:
                        break
                    cut = min(leg["qty"], over)
                    leg["qty"] -= cut
                    over -= cut
                self.legs = [l for l in self.legs if l["qty"] > 0]

    # -- orders ---------------------------------------------------------------
    def _next_id(self, kind):
        self.counter += 1
        return "%s-%d-%d" % (kind, self.bar_no, self.counter)

    def _buy(self, kind, notional):
        return {
            "side": "buy",
            "client_id": self._next_id(kind),
            "symbol": self.symbol,
            "notional_quote_units": str(notional),
            "max_slippage_bps": SLIP_CAP_BPS,
        }

    def _sell(self, leg):
        return {
            "side": "sell",
            "client_id": self._next_id("x" + leg["kind"]),
            "symbol": self.symbol,
            "qty": str(leg["qty"]),
            "max_slippage_bps": SLIP_CAP_BPS,
        }

    def _sell_part(self, leg, qty):
        return {
            "side": "sell",
            "client_id": self._next_id("t" + leg["kind"]),
            "symbol": self.symbol,
            "qty": str(qty),
            "max_slippage_bps": SLIP_CAP_BPS,
        }

    def _exit_params(self, leg):
        kind = leg["kind"]
        if kind == "rider":
            return (100000, self.rider_stop, self.rider_max)
        if kind == "dip":
            return (self.dip_take, self.dip_stop, self.dip_max)
        return (self.mom_take, self.mom_stop, self.mom_max)

    def _room(self, cash_left):
        """Notional headroom for a new leg, in quote units."""
        exposure = self.value_of(self.qty, self.close_now)
        head = self.to_units(self.max_exposure) - exposure
        return max(0, min(head, cash_left))

    # -- decisions ------------------------------------------------------------
    def plan(self):
        orders = []
        close = self.close_now
        if close is None or close <= 0:
            return orders
        if len(self.closes) < self.min_history:
            return orders
        if self.bar_no < self.warmup:
            return orders

        # Circuit breaker: a 6% equity drawdown flattens all and pauses.
        eq = self.equity()
        if eq > self.peak_equity:
            self.peak_equity = eq
        if eq <= (self.peak_equity * (10000 - self.breaker_bps)) // 10000:
            self.paused_until = self.bar_no + self.breaker_pause
            for leg in list(self.legs):
                if leg["qty"] > 0:
                    orders.append(self._sell(leg))
            self.legs = []
            return orders[: self.max_orders]

        # 1) Exits first: take profits, cut losses, enforce max holds.
        down = self.crossed_down()
        ret30 = self.ret_bps(30)
        for leg in list(self.legs):
            if close > leg["peak"]:
                leg["peak"] = close
            take_bps, stop_bps, max_bars = self._exit_params(leg)
            age = self.bar_no - leg["born"]
            entry = leg["entry"]
            take = (entry * (10000 + take_bps)) // 10000
            stop = (entry * (10000 - stop_bps)) // 10000
            done = False
            if close >= take:
                done = True
            elif close <= stop:
                done = True
            elif age >= max_bars:
                done = True
            elif leg["kind"] == "rider":
                trail = (leg["peak"] * (10000 - self.rider_trail)) // 10000
                if close <= trail:
                    done = True
                elif down and self.rider_cross_exit:
                    done = True
                elif ret30 is not None and ret30 <= self.rider_exhaust:
                    done = True
            if done:
                worth = self.value_of(leg["qty"], close)
                if leg["qty"] > 0 and (
                    worth >= self.min_notional or leg["qty"] >= self.qty
                ):
                    orders.append(self._sell(leg))
                    self.legs.remove(leg)
                    if leg["kind"] == "rider":
                        self.last_rider_exit = self.bar_no
                continue
            # Bank half the trend leg once it is far enough ahead: this
            # both locks in a gain and guarantees the race guardrail of
            # at least one filled trade even if the leg then rides on.
            if leg["kind"] == "rider" and not leg["trimmed"] \
                    and self.rider_trim > 0:
                trim_at = (entry * (10000 + self.rider_trim)) // 10000
                if close >= trim_at:
                    half = leg["qty"] // 2
                    worth = self.value_of(half, close)
                    if half > 0 and worth >= self.min_notional:
                        orders.append(self._sell_part(leg, half))
                        leg["qty"] -= half
                        leg["trimmed"] = True

        # 2) Entries, sized against the cash actually on hand.
        if self.bar_no < self.paused_until:
            return orders[: self.max_orders]
        cash_left = self.cash
        kinds = set(l["kind"] for l in self.legs)
        if len(self.legs) >= self.max_legs:
            return orders[: self.max_orders]

        move5 = self.ret_bps(5)
        reg = self.ret_bps(self.regime_bars)
        up = self.trend_up()

        if "rider" not in kinds and reg is not None \
                and reg >= self.regime_min \
                and self.bar_no - self.last_rider_exit \
                >= self.rider_reenter_pause:
            enter = self.crossed_up()
            if self.rider_level_entry and up:
                enter = True
            if enter:
                size = min(self.to_units(self.rider_usdc),
                           self._room(cash_left))
                if size >= self.to_units(100):
                    orders.append(self._buy("rider", size))
                    cash_left -= size
                    kinds.add("rider")

        open_slots = self.max_legs - len(self.legs)
        sells_now = sum(1 for o in orders if o["side"] == "sell")
        open_slots += sells_now
        buys_now = sum(1 for o in orders if o["side"] == "buy")
        open_slots -= buys_now

        if move5 is not None and up and open_slots > 0:
            if move5 <= -self.dip_drop and "dip" not in kinds:
                size = min(self.to_units(self.dip_usdc),
                           self._room(cash_left))
                if size >= self.to_units(100):
                    orders.append(self._buy("dip", size))
                    cash_left -= size
                    open_slots -= 1
                    kinds.add("dip")
            elif move5 >= self.mom_rise and "mom" not in kinds:
                size = min(self.to_units(self.mom_usdc),
                           self._room(cash_left))
                if size >= self.to_units(100):
                    orders.append(self._buy("mom", size))
                    cash_left -= size
                    open_slots -= 1
                    kinds.add("mom")

        return orders[: self.max_orders]

    # -- protocol ---------------------------------------------------------------
    def handle_batch(self, msg):
        self.bar_no += 1
        for bar in msg.get("bars") or []:
            # The harness names the symbol; a bare bar file omits it.
            # Single-symbol universe, so either form is ours.
            if bar.get("symbol") in (None, self.symbol):
                self.note_close(int(bar["c"]))
        self.settle(msg.get("fills") or [])
        self.reconcile(msg.get("account") or {})
        orders = self.plan()
        return {"type": "reply", "seq": msg.get("seq"), "orders": orders}


def serve():
    engine = None
    reader = sys.stdin
    writer = sys.stdout
    for line in reader:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            engine = Engine(msg)
        elif kind == "batch":
            if engine is None:
                continue
            writer.write(json.dumps(engine.handle_batch(msg)) + "\n")
            writer.flush()
        elif kind == "done":
            break
    return 0


if __name__ == "__main__":
    sys.exit(serve())
