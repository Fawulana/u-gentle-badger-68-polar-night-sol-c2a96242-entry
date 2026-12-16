"""Polar Night SOL hourly bot: basket start, regime tilt, dip sleeve.

Strategy (long only, deterministic, offline, standard library only):
  * Start as an equal-weight basket of the whole universe, so the bot tracks
    buy-and-hold from the first tradable bar instead of sitting in cash while
    a trend establishes itself.
  * Every 12 bars, read the market regime from the mean trailing-24-bar
    return across the universe:
      - up   (mean > +1.0%): concentrate into the top-4 symbols by trailing
        24-bar return, up to the 25% per-symbol weight cap each;
      - down (mean < -0.5%): sell the basket/momentum positions and run a
        dip-buying sleeve instead -- buy symbols down at least 2% over the
        last 6 bars (20% of equity each, at most 3 at once), exit at +2.5%,
        -3%, or after 12 bars, and stop dip-buying entirely when the market
        is in freefall (mean trailing-24-bar return below -8%);
      - otherwise keep the current mode; from down mode, a mean trailing
        return back above 0% re-enters the equal-weight basket.
  * Momentum positions also exit on a -6% stop from their entry close.
  * Buys are sized strictly from cash on hand (a sell's proceeds never fund
    a same-reply buy) and never exceed the weight cap room.

The bot speaks agent-fun/bars-replay/v1 directly on stdin/stdout: one JSON
line in, one reply line out per batch. No clock, environment, randomness,
network, or file access is used, so two runs on the same bars agree byte
for byte.
"""

import json
import sys

# Regime / momentum parameters.
LOOKBACK = 24          # bars for trailing-return scores and the regime read
CHECK_EVERY = 12       # bars between regime checks
UP_THRESHOLD = 0.01    # mean trailing return above this -> concentrate
DOWN_THRESHOLD = -0.005  # mean trailing return below this -> dip sleeve
REENTRY_THRESHOLD = 0.0  # from down mode, mean above this -> basket again
TOP_N = 4              # symbols held in up mode (4 x 25% cap = fully invested)
MOM_STOP = -0.06       # momentum position stop from entry close
REBALANCE_EVERY = 24   # bars between up-mode target refreshes

# Dip sleeve parameters.
DIP_DROP = 0.02        # buy after a fall of at least this over DIP_BARS
DIP_BARS = 6
DIP_TAKE_PROFIT = 0.025
DIP_STOP = -0.03
DIP_MAX_HOLD = 12      # bars
DIP_SIZE = 0.20        # fraction of equity per dip position
DIP_MAX_POSITIONS = 3
FREEFALL = -0.08       # no dip buys while mean trailing return is below this

MAX_SLIPPAGE_BPS = 500
MIN_NOTIONAL = 2_000_000  # quote units ($2); above the harness minimum


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.max_weight_bps = hello["caps"]["max_weight_bps"]
        self.warmup = hello.get("warmup_bars", 0)
        self.closes = {s: [] for s in self.symbols}  # forward-filled closes
        self.latest = {}
        self.mode = "basket"
        self.target = list(self.symbols)
        self.kind = {}    # symbol -> "mom" | "dip"
        self.entry = {}   # symbol -> (bar_index, entry close)
        self.pending = False
        self.order_seq = 0

    # -- helpers ---------------------------------------------------------
    def trailing_return(self, symbol, bars):
        series = self.closes[symbol]
        if len(series) < 3:
            return 0.0
        back = min(bars, len(series) - 1)
        if back < 2 or series[-1 - back] <= 0:
            return 0.0
        return series[-1] / series[-1 - back] - 1.0

    def position_value(self, symbol, qty):
        meta = self.meta[symbol]
        price = self.latest.get(symbol)
        if price is None or qty <= 0:
            return 0
        return qty * price * 10 ** self.quote_scale // 10 ** (
            meta["qty_scale"] + meta["price_scale"]
        )

    # -- main decision ---------------------------------------------------
    def on_batch(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            self.latest[bar["symbol"]] = int(bar["c"])
        for symbol in self.symbols:
            if symbol in self.latest:
                self.closes[symbol].append(self.latest[symbol])

        if seq < self.warmup:
            return []
        k = seq - self.warmup  # tradable bar index

        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        positions = {p["symbol"]: int(p["qty"]) for p in account["positions"]}
        if equity <= 0:
            return []

        orders = []
        sold = set()
        spend = [0]

        def sell(symbol):
            qty = positions.get(symbol, 0)
            if qty > 0 and symbol not in sold:
                sold.add(symbol)
                orders.append({"side": "sell", "symbol": symbol, "qty": str(qty)})

        def buy(symbol, amount, kind):
            held_value = self.position_value(symbol, positions.get(symbol, 0))
            room = self.max_weight_bps * equity // 10000 - held_value
            amount = min(int(amount), cash - spend[0], room)
            if amount < MIN_NOTIONAL:
                return False
            spend[0] += amount
            orders.append(
                {"side": "buy", "symbol": symbol,
                 "notional_quote_units": str(amount)}
            )
            # A top-up of an existing position keeps its original entry
            # reference, so the stop/TP clock is not reset by adding size.
            if positions.get(symbol, 0) <= 0:
                self.entry[symbol] = (k + 1, self.latest.get(symbol, 0))
                self.kind[symbol] = kind
            return True

        # First tradable bar: equal-weight basket over priced symbols.
        if k == 0:
            priced = [s for s in self.symbols if s in self.latest]
            if priced:
                slice_amount = cash // len(priced)
                for symbol in priced:
                    buy(symbol, slice_amount, "mom")
            return self._finish(orders)

        scores = {s: self.trailing_return(s, LOOKBACK) for s in self.symbols}
        market = sum(scores.values()) / len(scores) if scores else 0.0
        ranked = sorted(self.symbols, key=lambda s: (-scores[s], s))

        # Per-position exits (dip TP/SL/time, momentum stop).
        for symbol in list(positions):
            entry = self.entry.get(symbol)
            if entry is None or symbol not in self.latest or entry[1] <= 0:
                continue
            ret = self.latest[symbol] / entry[1] - 1.0
            age = k - entry[0]
            if self.kind.get(symbol) == "dip":
                if ret >= DIP_TAKE_PROFIT or ret <= DIP_STOP or age >= DIP_MAX_HOLD:
                    sell(symbol)
            elif ret <= MOM_STOP and self.mode != "basket":
                sell(symbol)

        # Regime check.
        if (k >= CHECK_EVERY and k % CHECK_EVERY == 0) or self.pending:
            if market > UP_THRESHOLD:
                new_mode = "up"
            elif market < DOWN_THRESHOLD:
                new_mode = "down"
            elif self.mode == "down" and market > REENTRY_THRESHOLD:
                new_mode = "basket"
            else:
                new_mode = self.mode
            refresh = (
                new_mode != self.mode
                or self.pending
                or (new_mode == "up" and k % REBALANCE_EVERY == 0)
            )
            self.mode = new_mode
            if refresh and new_mode == "up":
                self.target = ranked[:TOP_N]
                for symbol in list(positions):
                    if symbol not in self.target and self.kind.get(symbol) != "dip":
                        sell(symbol)
                want = [s for s in self.target if s not in positions]
                if sold and cash < 0.05 * equity and want:
                    # Proceeds land next bar; buy then.
                    self.pending = True
                    return self._finish(orders)
                self.pending = False
            elif refresh and new_mode == "down":
                self.pending = False
                for symbol in list(positions):
                    if self.kind.get(symbol) == "mom":
                        sell(symbol)
            elif refresh and new_mode == "basket":
                self.pending = False
                self.target = list(self.symbols)

        # Mode actions (also retry fills the market refused last bar).
        if self.mode == "up":
            for symbol in list(positions):
                if symbol not in self.target and self.kind.get(symbol) != "dip":
                    sell(symbol)
            for symbol in self.target:
                if symbol not in positions:
                    buy(symbol, 0.25 * equity, "mom")
                elif symbol not in sold:
                    value = self.position_value(symbol, positions[symbol])
                    if value < 0.22 * equity:
                        buy(symbol, 0.25 * equity - value, "mom")
        elif self.mode == "basket":
            want = [s for s in self.symbols
                    if s not in positions and s in self.latest]
            if want and cash - spend[0] > 0.08 * equity:
                slice_amount = min((cash - spend[0]) // len(want),
                                   int(0.20 * equity))
                for symbol in want:
                    buy(symbol, slice_amount, "mom")
        else:  # down: dip sleeve
            for symbol in list(positions):
                if self.kind.get(symbol) == "mom":
                    sell(symbol)
            if market >= FREEFALL:
                held = sum(1 for s in positions if s not in sold)
                candidates = []
                for symbol in self.symbols:
                    if symbol in positions or len(self.closes[symbol]) <= DIP_BARS:
                        continue
                    drop = self.trailing_return(symbol, DIP_BARS)
                    if drop <= -DIP_DROP:
                        candidates.append((drop, symbol))
                candidates.sort()
                for _, symbol in candidates:
                    if held >= DIP_MAX_POSITIONS:
                        break
                    if buy(symbol, DIP_SIZE * equity, "dip"):
                        held += 1

        return self._finish(orders)

    def _finish(self, orders):
        out = []
        for order in orders:
            self.order_seq += 1
            order = dict(order)
            order["client_id"] = "o%d" % self.order_seq
            order["max_slippage_bps"] = MAX_SLIPPAGE_BPS
            # Canonical key order: side, client_id, symbol, amount, bps.
            amount_key = "qty" if order["side"] == "sell" else "notional_quote_units"
            out.append({
                "side": order["side"],
                "client_id": order["client_id"],
                "symbol": order["symbol"],
                amount_key: order[amount_key],
                "max_slippage_bps": order["max_slippage_bps"],
            })
        return out


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
