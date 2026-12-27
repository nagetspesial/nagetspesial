"""All trading decisions. Synchronous, and only ever run from one thread.

Life of a trade:
  confirm -> waiting -> sending -> open -> closed
  with side exits: notified, skipped, declined, expired, cancelled, rejected, unknown
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from sqlite3 import Row

from .broker import (
    Account,
    Broker,
    BrokerError,
    OrderRejected,
    OrderUnknown,
    PaperBroker,
    Position,
    Quote,
)
from .config import Config
from .signals import CONFIRMED, Signal, Snapshot
from .store import Store

log = logging.getLogger(__name__)

CONFIRM_SECONDS = 600
FEED_GAP_SECONDS = 120  # after a longer outage, "new" signals may be old news
UNKNOWN_SECONDS = 120
VANISHED_SECONDS = 900


@dataclass(frozen=True)
class Event:
    text: str
    confirm_key: str | None = None


class Engine:
    def __init__(self, cfg: Config, store: Store, broker: Broker, clock=time.time) -> None:
        self.cfg, self.store, self.broker, self.clock = cfg, store, broker, clock
        self.outbox: list[Event] = []
        self.account_id: str | None = None
        self.broker_down = False
        self.vanished: dict[str, float] = {}
        self.unprotected: set[str] = set()

    def say(self, text: str, confirm_key: str | None = None) -> None:
        log.info(text.replace("\n", " | "))
        self.outbox.append(Event(text, confirm_key))

    # --- settings that survive restarts -------------------------------------

    @property
    def execution(self) -> str:
        return self.store.get("execution", self.cfg.execution)

    def set_execution(self, mode: str) -> None:
        self.store.set("execution", mode)

    @property
    def paused(self) -> str:
        """The reason for the pause, or an empty string."""
        return self.store.get("paused", "")

    def pause(self, reason: str) -> int:
        self.store.set("paused", reason)
        waiting = self._trades("waiting", "confirm")
        for trade in waiting:
            self._update(trade["key"], status="cancelled", reason="paused")
        return len(waiting)

    def resume(self) -> None:
        account = self._account()  # fails first if the broker is unreachable
        self.store.set(f"peak:{account.id}", account.equity)
        self.store.set("paused", "")

    # --- small helpers --------------------------------------------------------

    def _account(self) -> Account:
        account = self.broker.account()
        if account.id != self.account_id:
            self.account_id = account.id
            # A crash between "about to send" and "sent" leaves this state behind.
            for trade in self.store.trades(account.id, "sending"):
                self._update(trade["key"], status="unknown", expires=self.clock() + UNKNOWN_SECONDS)
        return account

    def _trades(self, *statuses: str) -> list[Row]:
        return self.store.trades(self.account_id, *statuses) if self.account_id else []

    def _update(self, key: str, **fields) -> None:
        self.store.update(self.account_id, key, **fields)

    @staticmethod
    def _describe(s: Signal | Row) -> str:
        get = (lambda n: getattr(s, n)) if isinstance(s, Signal) else (lambda n: s[n])
        return (f"#{get('key')} {get('symbol')} {get('side')}\n"
                f"Entry {get('entry_low'):g} – {get('entry_high'):g}\n"
                f"SL {get('sl'):g} | TP {get('tp'):g}")

    # --- signals in -------------------------------------------------------------

    def on_feed(self, snapshot: Snapshot) -> None:
        now = self.clock()
        if isinstance(self.broker, PaperBroker):
            self.broker.feed_prices(snapshot.prices)
        last_ok, seen = self.store.get("feed_ok", 0), self.store.get("feed_seen", {})
        continuous = now - last_ok <= FEED_GAP_SECONDS
        handled = True
        for item in snapshot.items:
            key = item.signal.key
            if item.status != CONFIRMED or seen.get(key) == CONFIRMED:
                continue
            if item.signal.symbol not in self.cfg.allowed_symbols:
                continue
            if continuous or now - item.created <= FEED_GAP_SECONDS:
                try:
                    self.submit(item.signal, trusted=True)
                except BrokerError as error:
                    self._broker_failed(error)
                    handled = False  # look at this snapshot's signals again next poll
        if handled:
            # Remember rows that left the feed: an old signal that reappears is not a new one.
            for item in snapshot.items:
                seen.pop(item.signal.key, None)
                seen[item.signal.key] = item.status
            self.store.set("feed_seen", dict(list(seen.items())[-1000:]))
            self.store.set("feed_ok", now)

    def submit(self, signal: Signal, trusted: bool) -> str:
        """Record a signal once. Untrusted (hand-typed, parsed) ones always ask first."""
        self._account()
        now = self.clock()
        mode = self.execution
        status, reason = "waiting", ""
        if mode == "notify":
            status = "notified"
        elif self.paused:
            status, reason = "skipped", "paused"
        elif any(t["symbol"] == signal.symbol for t in self._trades("sending", "unknown", "open")):
            status, reason = "skipped", f"already in a {signal.symbol} trade"
        else:
            for other in self._trades("waiting", "confirm"):
                if other["symbol"] != signal.symbol or other["key"] == signal.key:
                    continue
                if other["side"] == signal.side:
                    status, reason = "skipped", f"duplicate of #{other['key']}"
                else:
                    self._update(other["key"], status="cancelled", reason="opposite signal")
                    self.say(f"↩️ #{other['key']} cancelled: newer opposite signal.")
            if status == "waiting" and (mode == "confirm" or not trusted):
                status = "confirm"
        ttl = CONFIRM_SECONDS if status == "confirm" else self.cfg.signal_ttl_minutes * 60
        added = self.store.add(
            account=self.account_id, key=signal.key, symbol=signal.symbol, side=signal.side,
            entry_low=signal.entry_low, entry_high=signal.entry_high, sl=signal.sl, tp=signal.tp,
            status=status, reason=reason, created=now, expires=now + ttl,
        )
        if not added:
            return "known"
        note = {
            "waiting": "Auto: will enter only if price is inside the zone.",
            "confirm": "Approve within 10 minutes?",
            "notified": "Alerts only, no order.",
            "skipped": f"Skipped: {reason}.",
        }[status]
        self.say(f"📡 {self._describe(signal)}\n{note}",
                 signal.key if status == "confirm" else None)
        return status

    def answer(self, key: str, approve: bool) -> str:
        self._account()
        trade = self.store.trade(self.account_id, key)
        if trade is None or trade["status"] != "confirm":
            return "This signal is no longer waiting for an answer."
        if self.clock() > trade["expires"]:
            self._update(key, status="expired", reason="not approved in time")
            return "Too late, the signal expired."
        if not approve:
            self._update(key, status="declined")
            return f"#{key} declined."
        self._update(key, status="waiting",
                     expires=self.clock() + self.cfg.signal_ttl_minutes * 60)
        return f"#{key} approved. It enters only if price is inside the zone."

    # --- main loop ----------------------------------------------------------------

    def tick(self) -> None:
        try:
            account = self._account()
            self._roll_limits(account)
            positions = {p.ticket: p for p in self.broker.positions()}
            self._resolve_unknown(positions)
            for trade in self._trades("open"):
                try:
                    self._manage(trade, positions.get(trade["ticket"]))
                except OrderRejected as error:
                    log.warning("managing %s: %s", trade["key"], error)
            now = self.clock()
            for trade in self._trades("confirm", "waiting"):
                if now > trade["expires"]:
                    reason = trade["reason"] or "price never came into the entry zone"
                    if trade["status"] == "confirm":
                        reason = "not approved in time"
                    self._update(trade["key"], status="expired", reason=reason)
                    self.say(f"⌛ #{trade['key']} expired: {reason}.")
                elif trade["status"] == "waiting":
                    self._try_enter(trade)
        except BrokerError as error:
            self._broker_failed(error)
        else:
            if self.broker_down:
                self.broker_down = False
                self.say("✅ Broker connection is back.")

    def _broker_failed(self, error: BrokerError) -> None:
        if not self.broker_down:
            self.broker_down = True
            self.say(f"🔌 Broker problem: {error}\nOpen trades keep the SL/TP set at the broker.")

    # --- risk -----------------------------------------------------------------------

    def _day(self) -> tuple[str, float]:
        day = datetime.fromtimestamp(self.clock(), timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0)
        return day.date().isoformat(), day.timestamp()

    def _roll_limits(self, account: Account) -> None:
        day, _ = self._day()
        stored = self.store.get(f"day:{account.id}")
        if not stored or stored[0] != day:
            self.store.set(f"day:{account.id}", [day, account.equity])
        peak = max(self.store.get(f"peak:{account.id}", 0), account.equity)
        self.store.set(f"peak:{account.id}", peak)
        limit = self.cfg.max_drawdown_pct
        if not self.paused and account.equity <= peak * (1 - limit / 100):
            self.pause("drawdown limit")
            self.say(f"🛑 Equity is {limit:g}% below its peak. New trades are stopped until you "
                     "send /resume, which restarts the drawdown count from today's equity.")

    def _blocker(self, account: Account, new_risk: float) -> str:
        """Why no trade may be opened now, or an empty string."""
        if self.paused:
            return "paused"
        if not account.can_trade:
            return account.problem
        if self._trades("sending", "unknown"):
            return "an earlier order is still unconfirmed"
        open_trades = self._trades("open")
        if len(open_trades) >= self.cfg.max_open_trades:
            return "maximum number of open trades reached"
        _, midnight = self._day()
        if self.store.opened_since(account.id, midnight) >= self.cfg.max_trades_per_day:
            return "maximum trades for today reached"
        # Count what is already at stake, so several open trades cannot add up past the limit.
        at_stake = sum(t["risk_money"] or 0 for t in open_trades if not t["be_done"])
        start = self.store.get(f"day:{account.id}")[1]
        floor = start * (1 - self.cfg.max_daily_loss_pct / 100)
        if account.equity - at_stake - new_risk < floor:
            return "daily loss limit"
        return ""

    # --- entering ---------------------------------------------------------------------

    def _try_enter(self, trade: Row) -> None:
        key, side = trade["key"], trade["side"]
        symbol = self.cfg.broker_symbol(trade["symbol"])
        sign = 1 if side == "BUY" else -1
        try:
            quote = self.broker.quote(symbol)
            if quote is None:
                self._update(key, reason="no fresh price (market closed?)")
                return
            exit_price = quote.bid if side == "BUY" else quote.ask
            if (exit_price - trade["tp"]) * sign >= 0 or (exit_price - trade["sl"]) * sign <= 0:
                self._update(key, status="cancelled", reason="target or stop hit before entry")
                self.say(f"↩️ #{key} cancelled: price reached the TP or SL before the entry zone.")
                return
            price = quote.ask if side == "BUY" else quote.bid
            if not trade["entry_low"] <= price <= trade["entry_high"] and not self._point_entry(
                    trade, price):
                self._update(key, reason="price never came into the entry zone")
                return
            lots, risk, blocker = self._size(trade, symbol, price, quote)
        except OrderRejected as error:
            self._reject(key, str(error))
            return
        if blocker:
            self._update(key, reason=blocker)
            return
        # Written before sending: after a crash this order is looked up, never sent twice.
        self._update(key, status="sending", lots=lots, risk_money=risk, opened=self.clock())
        try:
            position = self.broker.open(symbol, side, lots, trade["sl"], trade["tp"], f"hx-{key}")
        except OrderRejected as error:
            self._reject(key, str(error))
        except (OrderUnknown, BrokerError) as error:
            self._update(key, status="unknown", expires=self.clock() + UNKNOWN_SECONDS)
            self.say(f"❓ #{key}: the broker's answer is unclear ({error}). "
                     "Checking, not resending.")
        else:
            self._opened(trade, position)

    @staticmethod
    def _point_entry(trade: Row, price: float) -> bool:
        """A single-price entry is almost never touched exactly, so allow 10% of the stop."""
        if trade["entry_low"] != trade["entry_high"]:
            return False
        entry = trade["entry_low"]
        return abs(price - entry) <= 0.1 * abs(entry - trade["sl"])

    def _reject(self, key: str, reason: str) -> None:
        self._update(key, status="rejected", reason=reason, opened=None)
        self.say(f"🚫 #{key} not opened: {reason}")

    def _size(self, trade: Row, symbol: str, price: float,
              quote: Quote) -> tuple[float, float, str]:
        """(lots, money at risk, blocker)"""
        cfg = self.cfg
        stop = abs(price - trade["sl"])
        spec = self.broker.spec(symbol)
        if quote.ask - quote.bid > stop * cfg.max_spread_pct_of_sl / 100:
            return 0, 0, "spread too wide"
        if abs(trade["tp"] - price) / stop < cfg.min_rr:
            return 0, 0, f"reward/risk below {cfg.min_rr:g}"
        if stop < spec.min_stop_distance:
            return 0, 0, "stop is closer than the broker allows"
        if self.broker.symbol_busy(symbol):
            return 0, 0, f"a {symbol} position is already open"
        account = self._account()
        per_lot = self.broker.loss_per_lot(symbol, trade["side"], price, trade["sl"])
        wanted = min(account.equity * cfg.risk_pct / 100 / per_lot, cfg.max_lot, spec.volume_max)
        steps = math.floor(wanted / spec.volume_step + 1e-9)
        lots = round(steps * spec.volume_step, 8)
        if lots < spec.volume_min or lots <= 0:
            need = spec.volume_min * per_lot
            return 0, 0, (f"account too small: the minimum lot risks {need:.2f} "
                          f"{account.currency}, more than {cfg.risk_pct:g}%")
        risk = lots * per_lot
        return lots, risk, self._blocker(account, risk)

    def _opened(self, trade: Row, position: Position) -> None:
        self._update(trade["key"], status="open", ticket=position.ticket, fill=position.entry,
                     lots=position.lots, reason="")
        self.say(f"🟢 Opened #{trade['key']} {position.side} {position.lots:g} {position.symbol} "
                 f"@ {position.entry:g}\nSL {trade['sl']:g} | TP {trade['tp']:g} | "
                 f"risk ≈ {self._risk_of(trade['key']):.2f}")
        self._protect(trade, position)

    def _risk_of(self, key: str) -> float:
        return self.store.trade(self.account_id, key)["risk_money"] or 0

    def _protect(self, trade: Row, position: Position) -> None:
        """A position without a stop gets one, or gets closed."""
        if position.sl:
            self.unprotected.discard(trade["key"])
            return
        try:
            self.broker.set_sl(position, trade["sl"])
        except (OrderRejected, OrderUnknown) as error:
            first = trade["key"] not in self.unprotected
            self.unprotected.add(trade["key"])
            if first:
                self.say(f"⚠️ #{trade['key']} has no stop loss ({error}). Closing it.")
            try:
                self.broker.close(position)
            except (OrderRejected, OrderUnknown) as close_error:
                if first:
                    self.say(f"🚨 Could not close #{trade['key']} ({close_error}). "
                             "CLOSE IT BY HAND in MT5. I keep trying.")

    # --- after entering -----------------------------------------------------------------

    def _resolve_unknown(self, positions: dict[int, Position]) -> None:
        for trade in self._trades("unknown"):
            tag = f"hx-{trade['key']}"
            match = next((p for p in positions.values() if p.tag == tag), None)
            if match:
                self._opened(trade, match)
            elif self.clock() > trade["expires"]:
                self._reject(trade["key"], "no open position was found. Please check MT5 yourself")

    def _manage(self, trade: Row, position: Position | None) -> None:
        key = trade["key"]
        if position is None:
            self._finish(trade)
            return
        self.vanished.pop(key, None)
        if not position.sl:
            self._protect(trade, position)
            return
        target_r = self.cfg.break_even_at_r
        if not target_r or trade["be_done"]:
            return
        quote = self.broker.quote(position.symbol)
        if quote is None:
            return
        sign = 1 if position.side == "BUY" else -1
        price = quote.bid if position.side == "BUY" else quote.ask
        gained = (price - position.entry) * sign
        if gained < target_r * abs(position.entry - trade["sl"]):
            return
        if (position.sl - position.entry) * sign < 0:
            if gained <= self.broker.spec(position.symbol).min_stop_distance:
                return
            try:
                self.broker.set_sl(position, position.entry)
            except (OrderRejected, OrderUnknown) as error:
                log.warning("break-even for %s failed, will retry: %s", key, error)
                return
        self._update(key, be_done=1)
        self.say(f"🛡 #{key}: stop moved to entry {position.entry:g}.")

    def _finish(self, trade: Row) -> None:
        key = trade["key"]
        pnl = self.broker.closed_pnl(trade["ticket"])
        if pnl is None:
            since = self.vanished.setdefault(key, self.clock())
            if self.clock() - since < VANISHED_SECONDS:
                return  # the deal history can lag behind the position list
            self.say(f"❓ #{key} is gone but has no closing deal in the history. Check MT5.")
        self.vanished.pop(key, None)
        self._update(key, status="closed", closed=self.clock(), pnl=pnl)
        if pnl is not None:
            multiple = f" ({pnl / trade['risk_money']:+.2f}R)" if trade["risk_money"] else ""
            self.say(f"{'✅' if pnl > 0 else '🔴'} Closed #{key}: {pnl:+.2f}{multiple}")

    # --- commands ------------------------------------------------------------------------

    def close_all(self) -> str:
        cancelled = self.pause("closed by you")
        lines = [f"Paused, {cancelled} waiting signal(s) cancelled."]
        for position in self.broker.positions():
            try:
                self.broker.close(position)
                lines.append(f"Closed {position.symbol} {position.lots:g} ({position.profit:+.2f})")
            except (OrderRejected, OrderUnknown) as error:
                lines.append(f"🚨 {position.symbol} ticket {position.ticket} NOT closed: {error}")
        return "\n".join(lines)

    def status(self) -> str:
        account = self._account()
        self._roll_limits(account)
        start = self.store.get(f"day:{account.id}")[1]
        peak = self.store.get(f"peak:{account.id}") or 1
        age = self.clock() - self.store.get("feed_ok", 0)
        kind = "PAPER" if account.id == "paper" else "REAL MONEY" if account.is_real else "MT5 demo"
        return "\n".join([
            f"Account: {kind} | equity {account.equity:.2f} {account.currency}",
            f"Trading: {'⏸ ' + self.paused if self.paused else '▶️ ' + self.execution}"
            + (f"\n⚠️ {account.problem}" if account.problem else ""),
            f"Today {account.equity - start:+.2f} | "
            f"from peak {(account.equity / peak - 1) * 100:.1f}%",
            f"Open {len(self._trades('open'))} | waiting {len(self._trades('waiting', 'confirm'))}",
            f"Signal feed: {'ok' if age < FEED_GAP_SECONDS else 'NOT UPDATING'}",
            f"Risk {self.cfg.risk_pct:g}% per trade, {self.cfg.max_daily_loss_pct:g}% per day",
        ])

    def list_positions(self) -> str:
        self._account()
        lines = [f"{p.symbol} {p.side} {p.lots:g} @ {p.entry:g} | SL {p.sl:g} TP {p.tp:g} | "
                 f"{p.profit:+.2f}" for p in self.broker.positions()]
        lines += [f"⏳ {self._describe(t)}" for t in self._trades("waiting", "confirm")]
        return "\n".join(lines) or "Nothing open, nothing waiting."

    def stats(self) -> str:
        self._account()
        closed = [t for t in self._trades("closed") if t["pnl"] is not None]
        if not closed:
            return "No closed trades yet."
        wins = sum(t["pnl"] for t in closed if t["pnl"] > 0)
        losses = -sum(t["pnl"] for t in closed if t["pnl"] < 0)
        multiples = [t["pnl"] / t["risk_money"] for t in closed if t["risk_money"]]
        lines = [
            f"Your own results: {len(closed)} trades",
            f"Net {wins - losses:+.2f} | profit factor {wins / losses:.2f}" if losses
            else f"Net {wins:+.2f}",
            f"Win rate {sum(t['pnl'] > 0 for t in closed) / len(closed):.0%}",
        ]
        if multiples:
            lines.append(f"Average {sum(multiples) / len(multiples):+.2f}R per trade")
        if len(closed) < 100:
            lines.append("Under 100 trades this is mostly luck, good or bad.")
        return "\n".join(lines)
