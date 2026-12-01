"""BTC Race 4H bot: layered single-position trader for agent-fun/bars-replay/v1.

One position, four internal layers tracked from our own fills:
- core: trend-gated main position (trailing 240-bar return hysteresis).
- sleeve: mean-reversion dip buys vs EMA15 with fast take-profit/stop/time exits.
- deep: a smaller add-on when a sleeve dip keeps falling.
- tempo: a small pace layer that only trades when our own fill rate has gone
  quiet, so the bot keeps trading through smooth stretches.
A grid on the core sells a quarter into strength and buys it back on pullbacks.

Standard library only; deterministic: no clock, no environment, no randomness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYM = "CBBTC"
USD = 1_000_000          # quote units per USDC
QTY_SCALE = 10 ** 8      # cbBTC raw units per BTC
PRICE_SCALE = 10 ** 5    # price raw units per USDC
MIN_BUY = 100.0
SLIP_BPS = 400           # max_slippage_bps sent with every order

# trend gate
GATE_WIN = 240
GATE_ON = 15.0           # bps
GATE_OFF = -12.0         # bps
# core
CORE_W = 0.82
CORE_STOP = -55.0        # bps vs layer fill price
CORE_COOL = 30           # bars before core may re-enter after an exit
RESERVE = 60.0           # cash always kept back
# sleeve (dip vs EMA15)
SL_DIP_ON = 6.0          # bps below EMA15 while the gate is on
SL_DIP_OFF = 12.0        # bps below EMA15 while the gate is off
SL_AMT_ON = 240.0
SL_AMT_OFF = 130.0
SL_TP = 24.0
SL_STOP = -32.0
SL_HOLD = 10
# deep add-on
DP_EXTRA = 14.0          # bps further below the sleeve fill price
DP_AMT = 130.0
DP_TP = 20.0
DP_STOP = -30.0
DP_HOLD = 10
# grid on core
GRID_UP = 22.0           # bps above the reference to harvest
GRID_FRAC = 0.25
GRID_DN = 7.0            # bps below the reference to buy back
# tempo pace layer
TP_GAP = 13              # bars since our last entry fill
TP_AMT = 115.0
TP_TP = 17.0
TP_STOP = -16.0
TP_HOLD = 6
TP_SLOPE_WIN = 60
TP_SLOPE_MIN = -35.0     # bps of EMA50 slope over TP_SLOPE_WIN
TP_EXT = 3.0             # bps above EMA15 allowed when the fill trail is busy
TP_EXT_LOOSEN = 99       # trail fills at/above this re-impose TP_EXT
TP_WIN = 120             # trailing window for the fill-rate check
TP_THRESH = 11           # tempo allowed below this many fills in TP_WIN
TP_GAPFILL = 26          # or when this many bars passed without any fill


class Layer:
    __slots__ = ("qty", "cost", "bar", "px")

    def __init__(self, qty, cost, bar, px):
        self.qty = qty      # raw units (10**-8 BTC), exactly as fills report
        self.cost = cost    # USDC spent, fees included
        self.bar = bar      # fill bar
        self.px = px        # weighted average fill price, USDC


class Bot:
    def __init__(self):
        self.closes = []
        self.ema15 = None
        self.ema50 = None
        self.ema50_hist = []
        self.gate_on = False
        self.layers = {}        # kind -> Layer
        self.pending = {}       # client_id -> (action, kind)
        self.counter = 0
        self.fill_bars = []     # fill_bar of every filled order
        self.last_fill = -10 ** 9
        self.last_entry = -10 ** 9
        self.core_cool_until = -1
        self.grid_ref = None
        self.grid_owed = 0.0

    # -- bookkeeping -----------------------------------------------------
    def _cid(self, tag):
        self.counter += 1
        return "%s%d" % (tag, self.counter)

    def _process_fills(self, batch):
        for f in batch.get("fills", []):
            if f.get("status") != "filled":
                self.pending.pop(f.get("client_id"), None)
                continue
            meta = self.pending.pop(f.get("client_id"), None)
            # A fill is delivered by the batch of the bar it filled on, so that
            # batch's seq is the fill's bar index (fill_bar itself is a time).
            bar = self.fill_seq
            self.fill_bars.append(bar)
            self.last_fill = bar
            qty = int(f["qty"])  # raw units
            px = int(f["price"]) / PRICE_SCALE
            notional = int(f["notional_quote_units"]) / USD
            fee = int(f["fee_quote_units"]) / USD
            if meta is None:
                continue
            action, kind = meta
            if action == "buy":
                self.last_entry = bar
                cost = notional + fee
                L = self.layers.get(kind)
                if L is not None:
                    nq = L.qty + qty
                    L.px = (L.px * L.qty + px * qty) / nq if nq > 0 else px
                    L.qty = nq
                    L.cost += cost
                else:
                    self.layers[kind] = Layer(qty, cost, bar, px)
                if kind == "core":
                    self.grid_owed = max(0.0, self.grid_owed - (notional + fee))
            elif action == "sell":
                L = self.layers.get(kind)
                if L is not None:
                    if qty >= L.qty:
                        del self.layers[kind]
                    else:
                        L.cost *= (L.qty - qty) / L.qty
                        L.qty -= qty
            elif action == "sell_grid":
                L = self.layers.get("core")
                self.grid_owed += notional - fee
                if L is not None:
                    if qty >= L.qty:
                        del self.layers["core"]
                    else:
                        L.cost *= (L.qty - qty) / L.qty
                        L.qty -= qty

    # -- strategy --------------------------------------------------------
    def on_batch(self, state, batch):
        self.fill_seq = state.seq
        self._process_fills(batch)
        close = state.close(SYM)
        if close is None:
            return []
        c = close / PRICE_SCALE
        self.closes.append(c)
        k = state.seq
        self.ema15 = c if self.ema15 is None else self.ema15 + (2.0 / 16.0) * (c - self.ema15)
        self.ema50 = c if self.ema50 is None else self.ema50 + (2.0 / 51.0) * (c - self.ema50)
        self.ema50_hist.append(self.ema50)
        if state.warming_up:
            return []

        # trend gate with hysteresis
        if k >= GATE_WIN:
            r = (c / self.closes[k - GATE_WIN] - 1.0) * 1e4
            if r > GATE_ON:
                self.gate_on = True
            elif r < GATE_OFF:
                self.gate_on = False

        cash = state.cash / USD
        equity = state.equity / USD
        total_qty = sum(L.qty for L in self.layers.values()) / QTY_SCALE
        uptick = len(self.closes) > 1 and c > self.closes[-2]
        dip15 = (self.ema15 - c) / self.ema15 * 1e4 if self.ema15 else 0.0
        orders = []

        def send(order, action, kind):
            orders.append(order)
            self.pending[order["client_id"]] = (action, kind)

        def buy(kind, amt, tag):
            cid = self._cid(tag)
            send({"side": "buy", "client_id": cid, "symbol": SYM,
                  "notional_quote_units": int(amt * USD), "max_slippage_bps": SLIP_BPS},
                 "buy", kind)

        def sell(kind, qty, tag, action="sell"):
            if qty <= 0:
                return
            cid = self._cid(tag)
            send({"side": "sell", "client_id": cid, "symbol": SYM,
                  "qty": int(qty), "max_slippage_bps": SLIP_BPS},
                 action, kind)

        # exits
        sold = set()
        core = self.layers.get("core")
        if core is not None and (not self.gate_on or (c / core.px - 1.0) * 1e4 <= CORE_STOP):
            sell("core", core.qty, "C")
            sold.add("core")
            self.core_cool_until = k + CORE_COOL
        for kind, tp, sl, hold in (("sleeve", SL_TP, SL_STOP, SL_HOLD),
                                   ("deep", DP_TP, DP_STOP, DP_HOLD),
                                   ("tempo", TP_TP, TP_STOP, TP_HOLD)):
            L = self.layers.get(kind)
            if L is not None:
                g = (c / L.px - 1.0) * 1e4
                if g >= tp or g <= sl or k - L.bar >= hold:
                    sell(kind, L.qty, kind[0].upper())
                    sold.add(kind)

        # grid harvest / buy-back on the core
        core = self.layers.get("core")
        if core is not None and self.gate_on and "core" not in sold:
            if self.grid_ref is None:
                self.grid_ref = core.px
            gr = (c / self.grid_ref - 1.0) * 1e4
            if gr >= GRID_UP:
                q = int(core.qty * GRID_FRAC)
                if q / QTY_SCALE * c >= MIN_BUY and core.qty - q > 0:
                    sell("core", q, "G", action="sell_grid")
                    self.grid_ref = c
            elif self.grid_owed >= MIN_BUY and gr <= -GRID_DN:
                amt = min(self.grid_owed, cash - RESERVE)
                if amt >= MIN_BUY:
                    buy("core", amt, "r")
                    self.grid_ref = c
        if "core" in sold:
            self.grid_ref = None
            self.grid_owed = 0.0

        # entries
        room = equity * 0.97 - total_qty * c

        def try_buy(kind, amt, tag):
            nonlocal room
            amt = min(amt, cash - RESERVE, room)
            if amt >= MIN_BUY and kind not in sold and kind not in self.layers:
                buy(kind, amt, tag)
                room -= amt
                return True
            return False

        if ("core" not in self.layers and self.gate_on and k >= self.core_cool_until
                and cash >= 200.0):
            try_buy("core", equity * CORE_W, "c")
        if "sleeve" not in self.layers:
            thr = SL_DIP_ON if self.gate_on else SL_DIP_OFF
            if dip15 >= thr and uptick:
                try_buy("sleeve", SL_AMT_ON if self.gate_on else SL_AMT_OFF, "s")
        sl = self.layers.get("sleeve")
        if sl is not None and "deep" not in self.layers:
            if (c / sl.px - 1.0) * 1e4 <= -DP_EXTRA:
                try_buy("deep", DP_AMT, "d")
        if ("tempo" not in self.layers and "sleeve" not in self.layers
                and k - self.last_entry >= TP_GAP and k >= TP_SLOPE_WIN):
            trail = sum(1 for f in self.fill_bars if f > k - TP_WIN)
            pace_ok = trail < TP_THRESH or (k - self.last_fill) >= TP_GAPFILL
            if pace_ok:
                ema50_prev = self._ema50_at(k - TP_SLOPE_WIN)
                if ema50_prev:
                    slope50 = (self.ema50 / ema50_prev - 1.0) * 1e4
                    ext = (c / self.ema15 - 1.0) * 1e4 if self.ema15 else 0.0
                    ext_lim = TP_EXT if trail >= TP_EXT_LOOSEN else 1e9
                    if slope50 > TP_SLOPE_MIN and ext <= ext_lim:
                        try_buy("tempo", TP_AMT, "t")
        return orders

    def _ema50_at(self, idx):
        if idx < 0 or idx >= len(self.ema50_hist):
            return None
        return self.ema50_hist[idx]


_bot = Bot()


def on_batch(state, batch):
    return _bot.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
