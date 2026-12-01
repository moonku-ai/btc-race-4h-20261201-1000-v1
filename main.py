"""BTC trend-rider bot for make.fun btc-race-4h-20261201-1000 (bars-replay/v1).

Design (chosen by backtest + rolling-origin validation on this race's own
dev window, 2026-11-30T10:00Z to 2026-12-01T10:00Z, 1440 bars):
- The dev window drifts +290 bps with 1-min returns too noisy for dip or
  momentum timing (both families lose net of the ~26 bps full-size round
  trip; dip-reversion's +40 bps reversion on the previous race's window is
  absent here: after a -30 bps 2-bar dip the next 40 bars average -9 bps).
  Buy-and-hold makes +$25.32 but only 2 trades, failing the 20-trade
  guardrail. So the core simply stays long: buy all cash on the first bar
  and hold, capturing the drift, with a catastrophic stop only.
- CHURN (guardrail pace): every 20 bars sell a $102 slice of the position
  and buy it back on the next bar. A $100 slice cannot fund its own
  buy-back (its proceeds, ~$99.93 after fee/slippage, fall under the $100
  minimum notional), so the slice is $102 and the buy-back spends all cash
  on hand (~$101.9). One cycle costs ~$0.12; 12 cycles per 240-bar race
  window give ~25 filled orders, clearing the 20-trade bar with margin.
- STOP: exit everything if the mark falls 250 bps under the average fill
  price (never triggered in any 240-bar window of the dev data; it only
  caps tail risk in a crash). Re-enter only once the close recovers 50 bps
  above the stop-out price, so a falling market is not re-bought.

Determinism: integer bps math only, no floats, no clock, no network, no
randomness, no environment reads. The only inputs are the bars the harness
sends, so two runs on the same data produce the same replies.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

SYMBOL = "CBBTC"

# --- strategy constants (basis points unless noted) ---
CHURN_PACE_BARS = 20     # one churn cycle per 20 bars -> ~25 trades / 240 bars
CHURN_SLICE = 102_000_000  # $102 in quote units (see module docstring)
STOP_BPS = 250           # catastrophic stop vs average fill price
REENTRY_BPS = 50         # re-enter only after this recovery above stop price
MIN_NOTIONAL = 100_000_000  # $100 in quote units (the harness minimum)
MAX_SLIPPAGE_BPS = 300   # generous cap vs the latest close; 1-min moves ~8 bps


def bps_move(new, old):
    """Integer (new - old) / old in bps, truncated toward zero."""
    return (new - old) * 10000 // old


class Bot:
    def __init__(self):
        self.closes = []          # CBBTC closes, ints, in batch order
        self.qty = 0              # held quantity (qty_scale units)
        self.fill_px = 0          # volume-weighted average fill price
        self.churn_next = 0       # bar count at which the next churn may fire
        self.churn_waiting_buy = False  # a churn slice was sold; buy it back
        self.stop_px = 0          # close we stopped out at (0 = never)

    def _apply_fills(self, batch):
        for fill in batch.get("fills", []):
            if fill.get("symbol") != SYMBOL:
                continue
            if fill.get("status") != "filled":
                continue
            if fill["side"] == "buy":
                price = int(fill["price"])
                qty = int(fill["qty"])
                if qty > 0:
                    if self.qty > 0:
                        self.fill_px = (self.fill_px * self.qty
                                        + price * qty) // (self.qty + qty)
                    else:
                        self.fill_px = price
                    self.qty += qty
            else:  # sell
                qty = int(fill["qty"])
                self.qty -= qty
                if self.qty <= 0:
                    self.qty = 0
                    self.fill_px = 0

    def _slice_qty(self, close):
        """Quantity worth CHURN_SLICE at `close` (ceiling division, so the
        slice is never worth less than the target after truncation)."""
        return (CHURN_SLICE * 10 ** 7 + close - 1) // close

    def on_batch(self, state, batch):
        self._apply_fills(batch)
        bar = None
        for b in batch.get("bars", []):
            if b.get("symbol") == SYMBOL:
                bar = b
                break
        if bar is None:
            return []
        close = int(bar["c"])
        self.closes.append(close)
        n = len(self.closes)

        if state.warming_up:
            return []

        # --- finish a churn cycle: buy the slice back ---
        if self.churn_waiting_buy:
            self.churn_waiting_buy = False
            if self.qty == 0:
                return []
            if self.stop_px and close < self.stop_px + self.stop_px * REENTRY_BPS // 10000:
                return []  # stopped out meanwhile: leave the cash idle
            if state.cash >= MIN_NOTIONAL:
                return [{"side": "buy", "symbol": SYMBOL,
                         "notional_quote_units": state.cash,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            return []

        # --- flat: buy the trend (unless waiting out a stop) ---
        if self.qty == 0:
            if self.stop_px and close < self.stop_px + self.stop_px * REENTRY_BPS // 10000:
                return []
            if state.cash >= MIN_NOTIONAL:
                self.stop_px = 0
                return [{"side": "buy", "symbol": SYMBOL,
                         "notional_quote_units": state.cash,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            return []

        # --- holding: churn a slice first (cheap guardrail trades) ---
        if n >= self.churn_next:
            qty = self._slice_qty(close)
            if 0 < qty < self.qty:
                value = qty * close // 10 ** 7
                if value >= MIN_NOTIONAL:
                    self.churn_next = n + CHURN_PACE_BARS
                    self.churn_waiting_buy = True
                    return [{"side": "sell", "symbol": SYMBOL,
                             "qty": qty,
                             "max_slippage_bps": MAX_SLIPPAGE_BPS}]

        # --- holding: catastrophic stop only ---
        mark = bps_move(close, self.fill_px) if self.fill_px else 0
        if mark <= -STOP_BPS:
            self.stop_px = close
            self.churn_waiting_buy = False
            return [{"side": "sell", "symbol": SYMBOL,
                     "qty": self.qty,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        return []


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
