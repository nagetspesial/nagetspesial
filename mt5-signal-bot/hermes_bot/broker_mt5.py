"""MetaTrader 5 through the official Python package (Windows, terminal running).

All calls must come from one thread; the engine guarantees that.
"""

from __future__ import annotations

import time

from .broker import (
    Account,
    BrokerError,
    OrderRejected,
    OrderUnknown,
    Position,
    Quote,
    Spec,
)
from .config import Config

# Bits of symbol_info().filling_mode (they differ from the ORDER_FILLING_* values).
FILL_FOK_BIT, FILL_IOC_BIT = 1, 2


class MT5Broker:
    STALE_SECONDS = 60

    def __init__(self, cfg: Config, mt5=None, clock=time.monotonic) -> None:
        if mt5 is None:
            try:
                import MetaTrader5 as mt5
            except ImportError as error:
                raise BrokerError(
                    "The MetaTrader5 package is not installed. It only exists for Windows; "
                    "use BROKER=paper elsewhere."
                ) from error
        self.mt5, self.cfg, self.clock = mt5, cfg, clock
        self.connected = False
        self.ticks: dict[str, tuple[int, float]] = {}

    # --- connection -------------------------------------------------------

    def _connect(self) -> None:
        if self.connected:
            terminal = self.mt5.terminal_info()
            if terminal is not None and terminal.connected:
                return
            self.connected = False
            self.mt5.shutdown()
        options = {"timeout": 15_000}
        if self.cfg.mt5_login:
            options |= {"login": self.cfg.mt5_login, "password": self.cfg.mt5_password,
                        "server": self.cfg.mt5_server}
        args = (self.cfg.mt5_path,) if self.cfg.mt5_path else ()
        if not self.mt5.initialize(*args, **options):
            raise BrokerError(f"cannot connect to the MT5 terminal: {self.mt5.last_error()}")
        terminal = self.mt5.terminal_info()
        if terminal is None or not terminal.connected:
            raise BrokerError("the MT5 terminal is not connected to the broker")
        self.connected = True

    def _need(self, value, what: str):
        if value is None:
            raise BrokerError(f"{what} failed: {self.mt5.last_error()}")
        return value

    def account(self) -> Account:
        self._connect()
        info = self._need(self.mt5.account_info(), "account_info")
        terminal = self._need(self.mt5.terminal_info(), "terminal_info")
        is_real = info.trade_mode == self.mt5.ACCOUNT_TRADE_MODE_REAL
        problem = ""
        if not terminal.trade_allowed:
            problem = "the 'Algo Trading' button in MT5 is off"
        elif not (info.trade_allowed and info.trade_expert):
            problem = "the broker does not allow automated trading on this login"
        elif is_real and not self.cfg.allow_real:
            problem = "this is a REAL account and ALLOW_REAL_ACCOUNT is not 'yes'"
        return Account(f"{info.server}:{info.login}", info.equity, info.currency,
                       is_real, can_trade=not problem, problem=problem)

    # --- market data ------------------------------------------------------

    def _info(self, symbol: str):
        info = self.mt5.symbol_info(symbol)
        if info is None:
            raise OrderRejected(f"{symbol} does not exist at this broker; check SYMBOL_MAP")
        if not info.visible and not self.mt5.symbol_select(symbol, True):
            raise BrokerError(f"cannot add {symbol} to Market Watch")
        return info

    def quote(self, symbol: str) -> Quote | None:
        self._info(symbol)
        tick = self.mt5.symbol_info_tick(symbol)
        if tick is None or tick.bid <= 0 or tick.ask <= 0:
            return None
        # Tick times are in broker server time, so staleness is judged by "has it changed".
        now = self.clock()
        stamp, seen = self.ticks.get(symbol, (None, now))
        if stamp != tick.time_msc:
            self.ticks[symbol] = (tick.time_msc, now)
        elif now - seen > self.STALE_SECONDS:
            return None
        return Quote(tick.bid, tick.ask)

    def spec(self, symbol: str) -> Spec:
        info = self._info(symbol)
        return Spec(info.volume_min, info.volume_max, info.volume_step,
                    info.trade_stops_level * info.point, info.digits)

    def _order_type(self, side: str) -> int:
        return self.mt5.ORDER_TYPE_BUY if side == "BUY" else self.mt5.ORDER_TYPE_SELL

    def loss_per_lot(self, symbol: str, side: str, entry: float, sl: float) -> float:
        profit = self.mt5.order_calc_profit(self._order_type(side), symbol, 1.0, entry, sl)
        loss = -self._need(profit, "order_calc_profit")
        if loss <= 0:
            raise BrokerError("order_calc_profit returned no loss at the stop")
        return loss

    # --- positions --------------------------------------------------------

    def _wrap(self, p) -> Position:
        side = "BUY" if p.type == self.mt5.POSITION_TYPE_BUY else "SELL"
        return Position(p.ticket, p.symbol, side, p.volume, p.price_open, p.sl, p.tp,
                        p.profit + p.swap, p.comment)

    def positions(self) -> list[Position]:
        # None means an error; an empty tuple means "no positions". Never mix them up.
        rows = self._need(self.mt5.positions_get(), "positions_get")
        return [self._wrap(p) for p in rows if p.magic == self.cfg.magic]

    def symbol_busy(self, symbol: str) -> bool:
        rows = self._need(self.mt5.positions_get(symbol=symbol), "positions_get")
        info = self._need(self.mt5.account_info(), "account_info")
        if info.margin_mode == self.mt5.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING:
            return any(p.magic == self.cfg.magic for p in rows)
        return bool(rows)  # netting account: a new order would merge into your own position

    # --- orders -----------------------------------------------------------

    def _send(self, request: dict):
        """Returns the result of a filled/accepted request, or raises."""
        mt5 = self.mt5
        if request["action"] == mt5.TRADE_ACTION_DEAL:
            check = mt5.order_check(request)
            if check is None:
                raise OrderRejected(f"order_check failed: {mt5.last_error()}")
            if check.retcode != 0:
                raise OrderRejected(f"order_check: {check.comment} ({check.retcode})")
        result = mt5.order_send(request)
        if result is None:
            raise OrderUnknown(f"order_send gave no answer: {mt5.last_error()}")
        if result.retcode in (mt5.TRADE_RETCODE_DONE, mt5.TRADE_RETCODE_DONE_PARTIAL):
            return result
        if result.retcode in (mt5.TRADE_RETCODE_PLACED, mt5.TRADE_RETCODE_TIMEOUT,
                              mt5.TRADE_RETCODE_CONNECTION, mt5.TRADE_RETCODE_ERROR):
            raise OrderUnknown(f"{result.comment} ({result.retcode})")
        raise OrderRejected(f"{result.comment} ({result.retcode})")

    def _filling(self, symbol: str) -> int:
        mode = self._info(symbol).filling_mode
        if mode & FILL_FOK_BIT:
            return self.mt5.ORDER_FILLING_FOK
        if mode & FILL_IOC_BIT:
            return self.mt5.ORDER_FILLING_IOC
        return self.mt5.ORDER_FILLING_RETURN

    def _deal(self, symbol: str, side: str, lots: float, comment: str, **extra) -> dict:
        tick = self._need(self.mt5.symbol_info_tick(symbol), "symbol_info_tick")
        return {
            "action": self.mt5.TRADE_ACTION_DEAL, "symbol": symbol, "volume": lots,
            "type": self._order_type(side), "price": tick.ask if side == "BUY" else tick.bid,
            "deviation": self.cfg.deviation_points, "magic": self.cfg.magic, "comment": comment,
            "type_time": self.mt5.ORDER_TIME_GTC, "type_filling": self._filling(symbol), **extra,
        }

    def open(self, symbol: str, side: str, lots: float, sl: float, tp: float, tag: str) -> Position:
        account = self.account()  # re-checked for every order: the terminal may switch login
        if not account.can_trade:
            raise OrderRejected(account.problem)
        digits = self._info(symbol).digits
        sl, tp = round(sl, digits), round(tp, digits)
        result = self._send(self._deal(symbol, side, lots, tag, sl=sl, tp=tp))
        # From here on the order IS filled, so every failure must read as "unknown".
        try:
            mine = [p for p in self.positions() if p.ticket == result.order or p.tag == tag]
        except BrokerError as error:
            raise OrderUnknown(f"filled, but the position could not be read: {error}") from error
        if not mine:
            raise OrderUnknown("filled, but the position is not listed yet")
        return mine[0]

    def set_sl(self, position: Position, sl: float) -> None:
        self._send({
            "action": self.mt5.TRADE_ACTION_SLTP, "position": position.ticket,
            "symbol": position.symbol, "tp": position.tp, "magic": self.cfg.magic,
            "sl": round(sl, self._info(position.symbol).digits),
        })

    def close(self, position: Position) -> None:
        opposite = "SELL" if position.side == "BUY" else "BUY"
        self._send(self._deal(position.symbol, opposite, position.lots, "close",
                              position=position.ticket))

    def closed_pnl(self, ticket: int) -> float | None:
        deals = self._need(self.mt5.history_deals_get(position=ticket), "history_deals_get")
        exits = (self.mt5.DEAL_ENTRY_OUT, self.mt5.DEAL_ENTRY_OUT_BY)
        if not any(d.entry in exits for d in deals):
            return None
        return sum(d.profit + d.swap + d.commission + d.fee for d in deals)
