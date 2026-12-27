from types import SimpleNamespace

import pytest

from hermes_bot.broker import BrokerError, OrderRejected, OrderUnknown, PaperBroker
from hermes_bot.config import Config
from hermes_bot.engine import Engine
from hermes_bot.signals import FeedItem, Signal, Snapshot
from hermes_bot.store import Store

START = 1_798_000_000.0


class Rig:
    def __init__(self, path=":memory:", price=3700, **settings):
        self.now = START
        self.cfg = Config(**settings)
        self.store = Store(path)
        self.broker = PaperBroker(self.store, 10_000, clock=lambda: self.now)
        self.engine = Engine(self.cfg, self.store, self.broker, clock=lambda: self.now)
        self.feed(price)

    def feed(self, price, *signals, status="CONFIRMED_ENTRY", created=None):
        created = self.now if created is None else created
        self.engine.on_feed(Snapshot([FeedItem(s, status, created) for s in signals],
                                     {"XAUUSD": price}))
        self.engine.tick()

    def status(self, key):
        row = self.store.trade("paper", key)
        return row and row["status"]

    def reason(self, key):
        return self.store.trade("paper", key)["reason"]


def sell(key="h1", low=3640.0, high=3645.0, sl=3654.0, tp=3620.0):
    return Signal(key, "XAUUSD", "SELL", low, high, sl, tp)


def buy(key="h2", low=3640.0, high=3645.0, sl=3630.0, tp=3665.0):
    return Signal(key, "XAUUSD", "BUY", low, high, sl, tp)


def test_auto_trade_sized_to_risk_then_take_profit():
    rig = Rig()
    rig.feed(3642, sell())
    [position] = rig.broker.positions()
    risk = (3654 - position.entry) * 100 * position.lots
    assert 40 < risk <= 50  # 0.5% of 10,000, rounded down
    rig.feed(3619)
    assert rig.status("h1") == "closed"
    assert rig.store.trade("paper", "h1")["pnl"] > 0


def test_never_chases_but_enters_when_price_comes_back():
    rig = Rig()
    rig.feed(3636, sell())
    assert rig.status("h1") == "waiting" and not rig.broker.positions()
    rig.feed(3641)
    assert rig.status("h1") == "open"


def test_waiting_signal_ends_if_target_is_hit_first_or_time_runs_out():
    rig = Rig()
    rig.feed(3636, sell())
    rig.feed(3619)
    assert rig.status("h1") == "cancelled"
    rig.feed(3636, sell("h3"))
    rig.now += 91 * 60
    rig.engine.tick()
    assert rig.status("h3") == "expired"


def test_same_signal_and_clones_trade_once():
    rig = Rig()
    rig.feed(3642, sell(), sell("h9", low=3641))
    rig.feed(3642, sell(), sell("h9", low=3641))
    assert len(rig.broker.positions()) == 1
    assert rig.status("h9") == "skipped"


def test_opposite_signal_replaces_a_waiting_one():
    rig = Rig()
    rig.feed(3650, sell(sl=3660), buy())
    assert (rig.status("h1"), rig.status("h2")) == ("cancelled", "waiting")


def test_first_start_and_outages_do_not_trade_old_signals():
    rig = Rig()
    rig.store.set("feed_ok", 0)
    rig.feed(3642, sell(), created=START - 3600)
    assert rig.status("h1") is None
    rig.feed(3642)  # the row disappears ...
    rig.feed(3642, sell(), created=START - 3600)  # ... and comes back
    assert rig.status("h1") is None
    rig.now += 600
    rig.feed(3642, sell("h5"), created=rig.now - 500)
    assert rig.status("h5") is None


def test_pending_status_waits_for_confirmation():
    rig = Rig()
    rig.feed(3642, sell(), status="PENDING_POI")
    assert rig.status("h1") is None
    rig.now += 60
    rig.feed(3642, sell(), created=START - 3600)
    assert rig.status("h1") == "open"


def test_symbols_outside_the_list_are_ignored():
    rig = Rig(allowed_symbols=frozenset({"EURUSD"}))
    rig.feed(3642, sell())
    assert rig.status("h1") is None


def test_break_even_then_flat_exit():
    rig = Rig()
    rig.feed(3642, sell())
    rig.feed(3629)
    [position] = rig.broker.positions()
    assert position.sl == position.entry
    rig.feed(3643)
    assert abs(rig.store.trade("paper", "h1")["pnl"]) < 6


def test_daily_loss_limit_blocks_new_trades_until_tomorrow():
    rig = Rig(risk_pct=1.0, max_daily_loss_pct=1.5)
    rig.feed(3642, sell())
    rig.feed(3655)
    assert rig.status("h1") == "closed"
    rig.feed(3642, sell("h3"))
    assert rig.status("h3") == "waiting" and rig.reason("h3") == "daily loss limit"
    rig.now += 86_400
    rig.feed(3642)
    rig.feed(3642, sell("h4"))
    assert rig.status("h4") == "open"


def test_drawdown_stops_trading_until_resume():
    rig = Rig()
    rig.broker.state["balance"] = 8_900
    rig.engine.tick()
    assert rig.engine.paused == "drawdown limit"
    rig.feed(3642, sell())
    assert rig.status("h1") == "skipped"
    rig.engine.resume()
    rig.feed(3642, sell("h3"))
    assert rig.reason("h3") == "daily loss limit"  # resuming does not lift today's limit
    rig.now += 86_400
    rig.feed(3642)
    rig.feed(3642, sell("h4"))
    assert rig.status("h4") == "open"


def test_max_trades_per_day():
    rig = Rig(max_trades_per_day=1)
    rig.feed(3642, sell())
    rig.feed(3619)
    rig.feed(3642, sell("h3"))
    assert rig.reason("h3") == "maximum trades for today reached"


@pytest.mark.parametrize("settings, signal, reason", [
    ({}, sell(sl=3645.5, tp=3600), "spread too wide"),
    ({}, sell(tp=3638), "reward/risk below 1"),
    ({"risk_pct": 0.01}, sell(), "account too small"),
])
def test_bad_conditions_block_entry(settings, signal, reason):
    rig = Rig(**settings)
    rig.feed(3644.5, signal)
    assert reason in rig.reason("h1") and not rig.broker.positions()


def test_confirm_mode_and_typed_signals_ask_first():
    rig = Rig(execution="confirm")
    rig.feed(3642, sell())
    assert rig.status("h1") == "confirm" and rig.engine.outbox[-1].confirm_key == "h1"
    rig.engine.answer("h1", True)
    rig.engine.tick()
    assert rig.status("h1") == "open"
    assert "no longer" in rig.engine.answer("h1", True)

    rig = Rig()  # auto
    assert rig.engine.submit(sell("m1"), trusted=False) == "confirm"
    rig.now += 601
    assert "expired" in rig.engine.answer("m1", True)


def test_notify_mode_never_trades():
    rig = Rig(execution="notify")
    rig.feed(3642, sell())
    assert rig.status("h1") == "notified" and not rig.broker.positions()


def test_pause_cancels_waiting_and_close_all_closes():
    rig = Rig()
    rig.feed(3636, sell())
    rig.engine.pause("test")
    rig.feed(3642)
    assert rig.status("h1") == "cancelled"
    rig.engine.resume()
    rig.feed(3642, sell("h3"))
    rig.engine.close_all()
    rig.engine.tick()
    assert not rig.broker.positions() and rig.status("h3") == "closed" and rig.engine.paused


def test_unclear_order_is_looked_up_and_never_resent():
    rig = Rig()
    real_open, calls = rig.broker.open, []

    def open_but_lose_the_answer(*args):
        calls.append(args)
        real_open(*args)
        raise OrderUnknown("timeout")

    rig.broker.open = open_but_lose_the_answer
    rig.feed(3642, sell())
    assert rig.status("h1") == "unknown"
    rig.engine.tick()
    assert rig.status("h1") == "open" and len(calls) == 1


def test_unclear_order_that_never_appears_is_given_up():
    rig = Rig()
    calls = []

    def lost(*args):
        calls.append(args)
        raise OrderUnknown("timeout")

    rig.broker.open = lost
    rig.feed(3642, sell())
    rig.now += 121
    rig.engine.tick()
    assert rig.status("h1") == "rejected" and len(calls) == 1


def test_crash_while_sending_is_recovered(tmp_path):
    path = str(tmp_path / "x.db")
    rig = Rig(path)

    def crash(*args):
        PaperBroker.open(rig.broker, *args)
        raise KeyboardInterrupt

    rig.broker.open = crash
    with pytest.raises(KeyboardInterrupt):
        rig.feed(3642, sell())
    assert rig.status("h1") == "sending"
    again = Rig(path, price=3642)
    assert again.status("h1") == "open" and len(again.broker.positions()) == 1


def test_broker_outage_is_not_mistaken_for_a_closed_trade():
    rig = Rig()
    rig.feed(3642, sell())
    positions = rig.broker.positions

    def down():
        raise BrokerError("offline")

    rig.broker.positions = down
    rig.engine.tick()
    rig.engine.tick()
    assert rig.status("h1") == "open"
    assert sum("Broker problem" in e.text for e in rig.engine.outbox) == 1
    rig.broker.positions = positions
    rig.engine.tick()
    assert "back" in rig.engine.outbox[-1].text


def test_position_without_a_stop_is_closed():
    rig = Rig()
    real_open = rig.broker.open

    def open_without_stop(*args):
        position = real_open(*args)
        rig.broker.state["open"][str(position.ticket)]["sl"] = 0.0
        return rig.broker.positions()[0]

    def refuse(*_):
        raise OrderRejected("no")

    rig.broker.open, rig.broker.set_sl = open_without_stop, refuse
    rig.feed(3642, sell())
    assert not rig.broker.positions()


def test_real_account_is_blocked_by_account_problem():
    rig = Rig()
    rig.broker.account = lambda: SimpleNamespace(
        id="paper", equity=10_000, currency="USD", is_real=True, can_trade=False,
        problem="this is a REAL account")
    rig.feed(3642, sell())
    assert "REAL" in rig.reason("h1") and not rig.broker.positions()


def test_status_texts_render():
    rig = Rig()
    rig.feed(3642, sell())
    assert "PAPER" in rig.engine.status() and "XAUUSD SELL" in rig.engine.list_positions()
    rig.feed(3619)
    assert "1 trades" in rig.engine.stats()
