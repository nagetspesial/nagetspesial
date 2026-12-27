"""Broker interface and the paper (simulated) implementation."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Protocol

from .store import Store


class BrokerError(Exception):
    """The broker cannot be reached or did not answer. Nothing can be concluded."""


class OrderRejected(Exception):
    """The order was definitely not filled."""


class OrderUnknown(Exception):
    """The order may or may not have been filled. Never resend blindly."""


@dataclass(frozen=True)
class Account:
    id: str
    equity: float
    currency: str
    is_real: bool
    can_trade: bool
    problem: str = ""


@dataclass(frozen=True)
class Quote:
    bid: float
    ask: float


@dataclass(frozen=True)
class Spec:
    volume_min: float
    volume_max: float
    volume_step: float
    min_stop_distance: float
    digits: int


@dataclass(frozen=True)
class Position:
    ticket: int
    symbol: str
    side: str
    lots: float
    entry: float
    sl: float
    tp: float
    profit: float
    tag: str


class Broker(Protocol):
    def account(self) -> Account: ...
    def quote(self, symbol: str) -> Quote | None: ...
    def spec(self, symbol: str) -> Spec: ...
    def loss_per_lot(self, symbol: str, side: str, entry: float, sl: float) -> float: ...
    def symbol_busy(self, symbol: str) -> bool: ...
    def positions(self) -> list[Position]: ...
    def open(self, symbol: str, side: str, lots: float, sl: float, tp: float,
             tag: str) -> Position: ...
    def set_sl(self, position: Position, sl: float) -> None: ...
    def close(self, position: Position) -> None: ...
    def closed_pnl(self, ticket: int) -> float | None: ...


PAPER_CONTRACTS = {"XAUUSD": 100.0, "XAGUSD": 5000.0, "BTCUSD": 1.0, "ETHUSD": 1.0}
PAPER_SPREADS = {"XAUUSD": 0.30, "XAGUSD": 0.03, "BTCUSD": 20.0, "ETHUSD": 2.0}


class PaperBroker:
    """Fills at the feed's price plus a spread. It only sees one price per poll, so it is
    a dry run of the bot's behaviour and not evidence about profitability."""

    STALE_SECONDS = 180

    def __init__(self, store: Store, balance: float, clock=time.time) -> None:
        self.store, self.clock = store, clock
        self.state = store.get("paper") or {
            "balance": balance, "next": 1, "open": {}, "closed": {},
        }
        self.prices: dict[str, tuple[float, float]] = {}

    def _save(self) -> None:
        self.store.set("paper", self.state)

    @staticmethod
    def _known(symbol: str) -> None:
        if symbol not in PAPER_CONTRACTS:
            raise OrderRejected(f"paper mode has no contract data for {symbol}")

    def feed_prices(self, prices: dict[str, float]) -> None:
        now = self.clock()
        for symbol, price in prices.items():
            if symbol in PAPER_CONTRACTS:
                self.prices[symbol] = (price, now)
        for ticket, p in list(self.state["open"].items()):
            quote = self.quote(p["symbol"])
            if quote is None:
                continue
            exit_price = quote.bid if p["side"] == "BUY" else quote.ask
            sign = 1 if p["side"] == "BUY" else -1
            # A stop fills at the price seen, so gaps cost extra. A target never fills better.
            if (exit_price - p["sl"]) * sign <= 0:
                self._settle(ticket, exit_price)
            elif (exit_price - p["tp"]) * sign >= 0:
                self._settle(ticket, p["tp"])

    def _profit(self, p: dict, price: float) -> float:
        sign = 1 if p["side"] == "BUY" else -1
        return (price - p["entry"]) * sign * p["lots"] * PAPER_CONTRACTS[p["symbol"]]

    def _settle(self, ticket: str, price: float) -> None:
        profit = self._profit(self.state["open"].pop(ticket), price)
        self.state["balance"] += profit
        self.state["closed"][ticket] = profit
        self._save()

    def account(self) -> Account:
        equity = self.state["balance"] + sum(p.profit for p in self.positions())
        return Account("paper", equity, "USD", is_real=False, can_trade=True)

    def quote(self, symbol: str) -> Quote | None:
        price, seen = self.prices.get(symbol, (0.0, 0.0))
        if not price or self.clock() - seen > self.STALE_SECONDS:
            return None
        half = PAPER_SPREADS[symbol] / 2
        return Quote(price - half, price + half)

    def spec(self, symbol: str) -> Spec:
        self._known(symbol)
        return Spec(0.01, 100.0, 0.01, 0.0, 2)

    def loss_per_lot(self, symbol: str, side: str, entry: float, sl: float) -> float:
        self._known(symbol)
        return abs(entry - sl) * PAPER_CONTRACTS[symbol]

    def symbol_busy(self, symbol: str) -> bool:
        return any(p.symbol == symbol for p in self.positions())

    def positions(self) -> list[Position]:
        result = []
        for ticket, p in self.state["open"].items():
            quote = self.quote(p["symbol"])
            price = p["entry"] if quote is None else quote.bid if p["side"] == "BUY" else quote.ask
            result.append(Position(int(ticket), profit=self._profit(p, price), **p))
        return result

    def open(self, symbol: str, side: str, lots: float, sl: float, tp: float, tag: str) -> Position:
        self._known(symbol)
        quote = self.quote(symbol)
        if quote is None:
            raise OrderRejected(f"no fresh price for {symbol}")
        entry = quote.ask if side == "BUY" else quote.bid
        ticket = self.state["next"]
        self.state["next"] += 1
        p = {"symbol": symbol, "side": side, "lots": lots, "entry": entry,
             "sl": sl, "tp": tp, "tag": tag}
        self.state["open"][str(ticket)] = p
        self._save()
        return Position(ticket, profit=0.0, **p)

    def set_sl(self, position: Position, sl: float) -> None:
        self.state["open"][str(position.ticket)]["sl"] = sl
        self._save()

    def close(self, position: Position) -> None:
        quote = self.quote(position.symbol)
        if quote is None:
            raise OrderRejected(f"no fresh price for {position.symbol}")
        self._settle(str(position.ticket), quote.bid if position.side == "BUY" else quote.ask)

    def closed_pnl(self, ticket: int) -> float | None:
        return self.state["closed"].get(str(ticket))
