"""Tests for the btc-race-4h-20261201-1000 trend-rider bot (TDD: written first).

The bot is exercised through Bot.on_batch(state, batch) with a fake harness
state and synthetic batches; fills are applied by a tiny fake exchange that
fills at the bar close (logic tests only — exact PnL is verified by the
offline simulator + grade-local, not here).
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from main import Bot, SYMBOL, CHURN_PACE_BARS, CHURN_SLICE, STOP_BPS  # noqa: E402


class FakeHolding:
    def __init__(self, qty):
        self.qty = qty


class FakeState:
    def __init__(self, cash=1_000_000_000):
        self.cash = cash
        self.positions = {}
        self.warming_up = False
        self._closes = {}

    def close(self, symbol):
        return self._closes.get(symbol)


def make_batch(seq, close, fills=()):
    return {"seq": seq, "t": seq * 60000,
            "bars": [{"symbol": SYMBOL, "c": str(close), "o": str(close)}],
            "fills": list(fills)}


def apply_orders(state, orders, close):
    """Fake fills at the close price; returns the fill dicts for next batch."""
    fills = []
    for o in orders:
        if o["side"] == "buy":
            qty = o["notional_quote_units"] * 10 ** 13 // (close * 10 ** 6)
            state.cash -= o["notional_quote_units"]
            h = state.positions.get(SYMBOL)
            state.positions[SYMBOL] = FakeHolding((h.qty if h else 0) + qty)
            fills.append({"symbol": SYMBOL, "side": "buy", "status": "filled",
                          "price": str(close), "qty": str(qty)})
        else:
            h = state.positions[SYMBOL]
            assert o["qty"] <= h.qty
            state.cash += o["qty"] * close // 10 ** 7
            h.qty -= o["qty"]
            if h.qty == 0:
                del state.positions[SYMBOL]
            fills.append({"symbol": SYMBOL, "side": "sell", "status": "filled",
                          "price": str(close), "qty": str(o["qty"])})
    return fills


def run_bars(bot, state, closes, start_seq=0):
    """Feed closes one per bar; returns list of (seq, orders)."""
    out = []
    fills = []
    for k, close in enumerate(closes):
        state._closes[SYMBOL] = close
        orders = bot.on_batch(state, make_batch(start_seq + k, close, fills))
        out.append((start_seq + k, orders))
        fills = apply_orders(state, orders, close)
    return out


def test_first_bar_buys_full_cash():
    bot, state = Bot(), FakeState()
    out = run_bars(bot, state, [6_000_000_000])
    assert len(out[0][1]) == 1
    o = out[0][1][0]
    assert o["side"] == "buy" and o["notional_quote_units"] == 1_000_000_000
    assert o["max_slippage_bps"] == 300


def test_churn_slice_after_pace_and_buyback_next_bar():
    bot, state = Bot(), FakeState()
    closes = [6_000_000_000] * 60
    out = run_bars(bot, state, closes)
    sells = [(s, o) for s, orders in out for o in orders if o["side"] == "sell"]
    assert sells, "expected a churn sell"
    first_sell_seq = sells[0][0]
    assert first_sell_seq == 1, first_sell_seq  # churn_next starts at 0
    # churn sells are spaced CHURN_PACE_BARS apart
    assert sells[1][0] - sells[0][0] == CHURN_PACE_BARS
    # the sell is a slice, not the whole position
    assert sells[0][1]["qty"] < 1_685_000
    # the very next bar buys back: notional is the sell's proceeds (~$101.9)
    nxt = out[first_sell_seq + 1][1]
    assert len(nxt) == 1 and nxt[0]["side"] == "buy"
    assert 100_000_000 <= nxt[0]["notional_quote_units"] <= 103_000_000


def test_churn_slice_worth_at_least_102():
    bot, state = Bot(), FakeState()
    closes = [6_000_000_000] * (CHURN_PACE_BARS + 1)
    out = run_bars(bot, state, closes)
    sell = [o for _, orders in out for o in orders if o["side"] == "sell"][0]
    value = sell["qty"] * 6_000_000_000 // 10 ** 7
    assert value >= CHURN_SLICE, value


def test_stop_sells_all_and_blocks_reentry_until_recovery():
    bot, state = Bot(), FakeState()
    # flat price, then a -300 bps crash (mark <= -250) that stays down
    closes = [6_000_000_000] * 25 + [5_820_000_000] * 5
    out = run_bars(bot, state, closes)
    full_sells = [(s, o) for s, orders in out for o in orders
                  if o["side"] == "sell" and o["qty"] > 1_000_000]
    assert full_sells, "expected a full stop-out sell"
    stop_seq = full_sells[0][0]
    # bars right after the stop, still below recovery: no buy
    for s, orders in out[stop_seq + 1:]:
        assert orders == [], (s, orders)
    # after the close recovers above stop price + 50 bps: buy full cash
    rec = run_bars(bot, state, [5_900_000_000])
    assert rec[0][1] and rec[0][1][0]["side"] == "buy"


def test_no_orders_while_warming_up():
    bot, state = Bot(), FakeState()
    state.warming_up = True
    orders = bot.on_batch(state, make_batch(0, 6_000_000_000))
    assert orders == []


def test_deterministic_same_bars_same_orders():
    closes = [6_000_000_000 + (i % 7) * 1_000_000 for i in range(120)]
    b1, s1 = Bot(), FakeState()
    b2, s2 = Bot(), FakeState()
    assert run_bars(b1, s1, closes) == run_bars(b2, s2, closes)


def test_rejected_fill_does_not_corrupt_position():
    bot, state = Bot(), FakeState()
    bot.on_batch(state, make_batch(0, 6_000_000_000))
    # a rejected buy fill must not change qty/fill price
    bot.on_batch(state, make_batch(1, 6_000_000_000, fills=[
        {"symbol": SYMBOL, "side": "buy", "status": "rejected",
         "price": "6000000000", "qty": "0"}]))
    assert bot.qty == 0


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print("PASS", t.__name__)
        except AssertionError as e:
            failed += 1
            print("FAIL", t.__name__, "->", e)
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
