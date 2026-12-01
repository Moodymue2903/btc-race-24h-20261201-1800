"""Drift core + dip-slice scalps for the BTC 24h race (make.fun).

Idea, in plain words:
  * CORE: buy the whole stake once the slow trend confirms (close above its
    120-minute EMA) and then just hold through the drift. One slow trade
    captures most of a trending day; 1-minute noise is not tradeable at
    ~26 bps a round trip, so the core does not churn.
  * EXIT: once the core is up 150 bps, arm a trailing stop 100 bps below the
    running peak. Rally pullbacks on this market stay well inside 100 bps,
    so the stop survives the rally and only fires when the trend genuinely
    turns (the fade). After an exit, re-enter only on a new high above the
    peak that stopped us out -- never buy back into the same fade.
  * SLICES: when the core is well up (+200 bps) and stretched (+100 bps
    above its 60-minute EMA), trim 15% into cash. That cash buys ONE small
    slice only on a confirmed dip (40+ bps below the 60-bar high, then a
    10+ bps bounce off the dip low, trend still up). The slice exits at
    +40 bps, -25 bps, or after 120 bars. If no dip comes within 240 bars
    the trim cash rejoins the core. Slices are small and rare by design:
    each one must clear the round-trip cost, so most bars do nothing.

All arithmetic is integer (basis points, micro-USDC, base units) and all
state comes from the bars and the account the harness sends, so two runs
on the same data produce the same orders. No clock, no network, no
randomness. Standard library only, via the vendored kit SDK shim.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- thresholds, all in basis points unless noted -------------------------
MIN_HISTORY = 120        # bars of history before the core may enter
ARM_BPS = 150            # core gain that arms the trailing stop
TRAIL_BPS = 100          # trailing stop distance below the running peak
TRIM_GAIN_BPS = 200      # core gain that allows a trim
TRIM_EXT_BPS = 100       # stretch above EMA60 that allows a trim
TRIM_FRAC_NUM = 15       # trim sells 15/100 of the holding
TRIM_FRAC_DEN = 100
TRIM_COOLDOWN = 60       # bars between trims
DIP_WIN = 60             # bars of trailing high for the dip test
DIP_BPS = 40             # dip depth below the trailing high
BOUNCE_BPS = 10          # recovery off the dip low that confirms the dip
DIP_KEEP_BPS = 24        # still this far below the high when buying
BOUNCE_WINDOW = 60       # bars the bounce stays valid after the dip low
SLICE_TP_BPS = 40        # slice take-profit
SLICE_SL_BPS = 25        # slice stop-loss
SLICE_MAX_HOLD = 120     # bars before a slice is closed regardless
TRIM_TIMEOUT = 240       # bars of idle trim cash before it rejoins the core
SLICE_MAX_NOTIONAL = 200_000_000   # $200 max per slice (micro-USDC)
MIN_NOTIONAL = 100_000_000         # $100 minimum buy (micro-USDC)
MAX_SLIPPAGE_BPS = 200             # headroom over the ~13 bps a leg costs


class Bot:
    def __init__(self, symbol):
        self.sym = symbol
        self.n = 0                    # CBBTC bars seen
        self.closes = []              # closes, ints
        self.ema60 = None
        self.ema120 = None
        # core state
        self.entry_price = None       # fill open of the core buy
        self.armed = False
        self.peak = 0                 # running peak close since arming
        self.exited_peak = None       # peak that stopped the core out
        # slice state
        self.trim_cash = 0            # micro-USDC freed by a trim
        self.trim_bar = -10 ** 9
        self.dip_low = None           # lowest close since the dip began
        self.dip_low_bar = 0
        self.slice_qty = 0            # base units of the open slice
        self.slice_entry = None       # fill open of the slice buy
        self.slice_bar = 0
        # one pending order at most; reconciled on the next batch
        self.pending = None           # (kind, qty_before, cash_before)

    # -- helpers ------------------------------------------------------------
    def total_qty(self, state):
        h = state.positions.get(self.sym)
        return h.qty if h else 0

    def _buy(self, state, notional):
        return {"side": "buy", "symbol": self.sym,
                "notional_quote_units": int(notional),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def _sell(self, state, qty):
        return {"side": "sell", "symbol": self.sym, "qty": int(qty),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def _reconcile(self, state, bar):
        """Fold the previous batch's order outcome into our state.

        A fill lands at this batch's bar open, so the fill price of a buy
        decided on the last bar is this bar's open. An order that did not
        fill (rejected) leaves qty/cash unchanged and is simply forgotten.
        """
        p = self.pending
        self.pending = None
        if p is None:
            return
        kind, qty_before, _cash_before = p
        qty_now = self.total_qty(state)
        if bar is None:
            return  # no bar: the order was rejected (no_bar)
        fill_open = int(bar["o"])
        if kind in ("entry", "slice_buy", "trim_rebuy"):
            filled = qty_now - qty_before
            if filled > 0:
                if kind == "entry":
                    self.entry_price = fill_open
                    self.armed = False
                    self.peak = fill_open
                elif kind == "slice_buy":
                    self.slice_qty = filled
                    self.slice_entry = fill_open
                    self.slice_bar = self.n
                    self.trim_cash = 0
                elif kind == "trim_rebuy":
                    self.trim_cash = 0
        elif kind in ("exit_all", "trim", "slice_exit"):
            if qty_now < qty_before:
                if kind == "exit_all":
                    self.exited_peak = self.peak
                    self.entry_price = None
                    self.armed = False
                    self.slice_qty = 0
                    self.slice_entry = None
                    self.trim_cash = 0
                    self.dip_low = None
                elif kind == "trim":
                    self.trim_cash = state.cash
                    self.trim_bar = self.n
                    self.dip_low = None
                elif kind == "slice_exit":
                    self.slice_qty = 0
                    self.slice_entry = None

    def _send(self, state, kind, order):
        self.pending = (kind, self.total_qty(state), state.cash)
        return [order]

    # -- main decision ------------------------------------------------------
    def on_batch(self, state, batch):
        bar = None
        for b in batch["bars"]:
            if b["symbol"] == self.sym:
                bar = b
                break
        self._reconcile(state, bar)
        if bar is None or state.warming_up:
            return []
        close = int(bar["c"])
        self.n += 1
        self.closes.append(close)
        if self.ema60 is None:
            self.ema60 = close
            self.ema120 = close
        else:
            # integer EMAs: k = 2/61 and 2/121, seeded at the first close
            self.ema60 = (2 * close + 59 * self.ema60) // 61
            self.ema120 = (2 * close + 119 * self.ema120) // 121

        qty = self.total_qty(state)
        if qty == 0:
            # core entry: slow trend confirmed, and after an exit only on a
            # new high above the peak that stopped us out
            if self.n >= MIN_HISTORY and close > self.ema120:
                if self.exited_peak is None or close > self.exited_peak:
                    if state.cash >= MIN_NOTIONAL:
                        return self._send(state, "entry",
                                          self._buy(state, state.cash))
            return []

        # --- trailing stop on the core ------------------------------------
        if self.entry_price is not None:
            if not self.armed and (close - self.entry_price) * 10000 // self.entry_price >= ARM_BPS:
                self.armed = True
                self.peak = close
            if self.armed:
                if close > self.peak:
                    self.peak = close
                elif (self.peak - close) * 10000 // self.peak >= TRAIL_BPS:
                    return self._send(state, "exit_all",
                                      self._sell(state, qty))

        # --- slice exit ----------------------------------------------------
        if self.slice_qty > 0 and self.slice_entry is not None:
            gain = (close - self.slice_entry) * 10000 // self.slice_entry
            if (gain >= SLICE_TP_BPS or gain <= -SLICE_SL_BPS
                    or self.n - self.slice_bar >= SLICE_MAX_HOLD):
                sq = min(self.slice_qty, qty)
                return self._send(state, "slice_exit",
                                  self._sell(state, sq))

        # --- trim the core into slice cash ---------------------------------
        if (self.slice_qty == 0 and self.trim_cash <= 0
                and self.entry_price is not None
                and self.n - self.trim_bar > TRIM_COOLDOWN):
            core_gain = (close - self.entry_price) * 10000 // self.entry_price
            ext = (close - self.ema60) * 10000 // self.ema60
            if core_gain >= TRIM_GAIN_BPS and ext >= TRIM_EXT_BPS:
                tq = qty * TRIM_FRAC_NUM // TRIM_FRAC_DEN
                if state.value(self.sym, tq, close) >= MIN_NOTIONAL:
                    return self._send(state, "trim", self._sell(state, tq))

        # --- slice buy: confirmed dip --------------------------------------
        if self.trim_cash >= MIN_NOTIONAL and self.slice_qty == 0:
            hi = max(self.closes[-DIP_WIN:])
            dip = (hi - close) * 10000 // hi
            if self.dip_low is None and dip >= DIP_BPS:
                self.dip_low = close
                self.dip_low_bar = self.n
            if self.dip_low is not None:
                if close < self.dip_low:
                    self.dip_low = close
                    self.dip_low_bar = self.n
                rec = (close - self.dip_low) * 10000 // self.dip_low
                if (rec >= BOUNCE_BPS and dip >= DIP_KEEP_BPS
                        and close > self.ema120
                        and self.n - self.dip_low_bar <= BOUNCE_WINDOW):
                    notional = min(self.trim_cash, SLICE_MAX_NOTIONAL)
                    self.dip_low = None
                    return self._send(state, "slice_buy",
                                      self._buy(state, notional))
                elif self.n - self.dip_low_bar > BOUNCE_WINDOW:
                    self.dip_low = None

        # --- idle trim cash rejoins the core -------------------------------
        if (self.trim_cash >= MIN_NOTIONAL and self.slice_qty == 0
                and self.n - self.trim_bar >= TRIM_TIMEOUT):
            return self._send(state, "trim_rebuy",
                              self._buy(state, state.cash))

        return []


def on_batch(state, batch):
    return _BOT.on_batch(state, batch)


def on_hello(state):
    global _BOT
    sym = state.hello["symbols"][0]["symbol"]
    _BOT = Bot(sym)


makefun_bars.run(on_batch, on_hello=on_hello)
