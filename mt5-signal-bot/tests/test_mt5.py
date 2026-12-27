"""The MT5 adapter against a stand-in for the MetaTrader5 module (constants are the real ones)."""

from types import SimpleNamespace as NS

import pytest

from hermes_bot.broker import BrokerError, OrderRejected, OrderUnknown
from hermes_bot.broker_mt5 import MT5Broker
from hermes_bot.config import Config


class FakeMT5:
    ACCOUNT_TRADE_MODE_REAL, ACCOUNT_MARGIN_MODE_RETAIL_HEDGING = 2, 2
    DEAL_ENTRY_OUT, DEAL_ENTRY_OUT_BY = 1, 3
    ORDER_FILLING_FOK, ORDER_FILLING_IOC, ORDER_FILLING_RETURN, ORDER_TIME_GTC = 0, 1, 2, 0
    ORDER_TYPE_BUY, ORDER_TYPE_SELL, POSITION_TYPE_BUY = 0, 1, 0
    TRADE_ACTION_DEAL, TRADE_ACTION_SLTP = 1, 6
    TRADE_RETCODE_PLACED, TRADE_RETCODE_DONE, TRADE_RETCODE_DONE_PARTIAL = 10008, 10009, 10010
    TRADE_RETCODE_ERROR, TRADE_RETCODE_TIMEOUT, TRADE_RETCODE_CONNECTION = 10011, 10012, 10031

    def __init__(self):
        self.mode, self.margin_mode, self.retcode, self.filling = 0, 2, 10009, 2
        self.sent, self.rows, self.deals, self.time = [], [], [], 1

    def initialize(self, *_, **__): return True
    def shutdown(self): pass
    def last_error(self): return (-1, "fake")
    def terminal_info(self): return NS(connected=True, trade_allowed=True)

    def account_info(self):
        return NS(server="S", login=1, equity=1000.0, currency="USD", trade_mode=self.mode,
                  trade_allowed=True, trade_expert=True, margin_mode=self.margin_mode)

    def symbol_info(self, name):
        if name != "XAUUSDm":
            return None
        return NS(visible=True, digits=3, point=0.001, trade_stops_level=0, volume_min=0.01,
                  volume_max=200.0, volume_step=0.01, filling_mode=self.filling)

    def symbol_info_tick(self, _): return NS(bid=3642.0, ask=3642.2, time_msc=self.time)
    def order_calc_profit(self, side, _, lots, a, b):
        return (b - a) * (1 if side == 0 else -1) * 100 * lots
    def order_check(self, _): return NS(retcode=0, comment="Done")

    def order_send(self, r):
        self.sent.append(r)
        if self.retcode is None:
            return None
        if self.retcode == 10009 and r["action"] == 1 and "position" not in r:
            self.rows.append(NS(ticket=55, symbol=r["symbol"], type=r["type"], volume=r["volume"],
                                price_open=r["price"], sl=r["sl"], tp=r["tp"], profit=0.0,
                                swap=0.0, comment=r["comment"], magic=r["magic"]))
        return NS(retcode=self.retcode, comment="x", order=55)

    def positions_get(self, symbol=None):
        return None if self.rows is None else tuple(
            p for p in self.rows if symbol in (None, p.symbol))
    def history_deals_get(self, position): return tuple(self.deals)


def make(**settings):
    fake = FakeMT5()
    return fake, MT5Broker(Config(**settings), mt5=fake, clock=lambda: fake.now)


FakeMT5.now = 0.0
ORDER = ("XAUUSDm", "SELL", 0.05, 3654.0, 3620.0, "hx-h1")


def test_order_carries_stop_target_magic_and_filling():
    fake, broker = make()
    position = broker.open(*ORDER)
    request = fake.sent[0]
    assert (request["sl"], request["tp"], request["price"]) == (3654.0, 3620.0, 3642.0)
    assert request["type_filling"] == fake.ORDER_FILLING_IOC and request["magic"] == 440044
    assert (position.ticket, position.side, position.tag) == (55, "SELL", "hx-h1")
    broker.close(position)
    assert fake.sent[1]["position"] == 55 and fake.sent[1]["type"] == fake.ORDER_TYPE_BUY


def test_real_account_needs_explicit_permission():
    fake, broker = make()
    fake.mode = 2
    with pytest.raises(OrderRejected, match="REAL"):
        broker.open(*ORDER)
    assert not fake.sent
    fake, broker = make(allow_real=True)
    fake.mode = 2
    assert broker.open(*ORDER).ticket == 55


@pytest.mark.parametrize("retcode, error", [
    (None, OrderUnknown), (10012, OrderUnknown), (10031, OrderUnknown),
    (10018, OrderRejected), (10019, OrderRejected), (10030, OrderRejected),
])
def test_only_definite_answers_count_as_rejected(retcode, error):
    fake, broker = make()
    fake.retcode = retcode
    with pytest.raises(error):
        broker.open(*ORDER)


def test_position_errors_are_not_read_as_empty():
    fake, broker = make()
    fake.rows = None
    with pytest.raises(BrokerError):
        broker.positions()


def test_other_peoples_positions():
    fake, broker = make()
    fake.rows = [NS(ticket=1, symbol="XAUUSDm", type=0, volume=1.0, price_open=1.0, sl=0.0, tp=0.0,
                    profit=0.0, swap=0.0, comment="", magic=0)]
    assert broker.positions() == [] and not broker.symbol_busy("XAUUSDm")
    fake.margin_mode = 0  # netting: an order would change that manual position
    assert broker.symbol_busy("XAUUSDm")


def test_frozen_ticks_are_stale():
    fake, broker = make()
    assert broker.quote("XAUUSDm")
    fake.now += 61
    assert broker.quote("XAUUSDm") is None
    fake.time = 2
    assert broker.quote("XAUUSDm")


def test_closed_profit_includes_costs_and_waits_for_the_exit_deal():
    fake, broker = make()
    entry = NS(entry=0, profit=0.0, swap=0.0, commission=-1.0, fee=0.0)
    fake.deals = [entry]
    assert broker.closed_pnl(55) is None
    fake.deals = [entry, NS(entry=1, profit=50.0, swap=-2.0, commission=-1.0, fee=0.0)]
    assert broker.closed_pnl(55) == 46.0


def test_unknown_symbol_points_to_the_setting():
    _, broker = make()
    with pytest.raises(OrderRejected, match="SYMBOL_MAP"):
        broker.quote("XAUUSD")
