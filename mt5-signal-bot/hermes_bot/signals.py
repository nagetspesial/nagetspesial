"""Turning the public feed, or a forwarded message, into a validated Signal."""

from __future__ import annotations

import gzip
import json
import math
import re
import urllib.request
from dataclasses import dataclass
from datetime import datetime

CONFIRMED = "CONFIRMED_ENTRY"
MAX_FEED_BYTES = 20_000_000


class SignalError(Exception):
    pass


@dataclass(frozen=True)
class Signal:
    key: str
    symbol: str
    side: str  # BUY or SELL
    entry_low: float
    entry_high: float
    sl: float
    tp: float

    def __post_init__(self) -> None:
        prices = (self.entry_low, self.entry_high, self.sl, self.tp)
        if not all(math.isfinite(p) and p > 0 for p in prices):
            raise SignalError("prices must be positive numbers")
        if self.side == "BUY":
            ordered = self.sl < self.entry_low <= self.entry_high < self.tp
        elif self.side == "SELL":
            ordered = self.tp < self.entry_low <= self.entry_high < self.sl
        else:
            raise SignalError(f"unknown side {self.side!r}")
        if not ordered:
            raise SignalError(f"SL/entry/TP are in the wrong order for a {self.side}")


@dataclass(frozen=True)
class FeedItem:
    signal: Signal
    status: str
    created: float  # unix time


@dataclass(frozen=True)
class Snapshot:
    items: list[FeedItem]
    prices: dict[str, float]


def parse_feed(data: dict) -> Snapshot:
    """Unusable rows are dropped: one bad row must not hide the good ones."""
    if not isinstance(data, dict) or not isinstance(data.get("trades"), list):
        raise SignalError("feed has no 'trades' list; its format may have changed")
    items, prices = [], {}
    for row in data["trades"]:
        try:
            symbol = str(row["symbol"]).upper()
            live = float(row.get("live_price") or 0)
            if math.isfinite(live) and live > 0:
                prices[symbol] = live
            signal = Signal(
                key=f"h{int(row['id'])}",
                symbol=symbol,
                side=str(row["direction"]).upper(),
                entry_low=float(row["entry_low"]),
                entry_high=float(row["entry_high"]),
                sl=float(row["sl"]),
                tp=float(row["tp"]),
            )
            created = datetime.fromisoformat(row["created_at"]).timestamp()
            items.append(FeedItem(signal, str(row["status"]), created))
        except (KeyError, TypeError, ValueError, AttributeError, SignalError):
            continue
    if data["trades"] and not items:
        raise SignalError("no feed row could be read; its format may have changed")
    return Snapshot(items, prices)


def fetch_feed(url: str, timeout: float = 10) -> Snapshot:
    request = urllib.request.Request(
        url, headers={"User-Agent": "signal-bot/1.0", "Accept-Encoding": "gzip"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read(MAX_FEED_BYTES)
        if response.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
    return parse_feed(json.loads(body))


_NUM = r"(\d+(?:[.,]\d+)*)"
_GAP = r"[^\d\n]{0,25}?"


def _price(text: str) -> float:
    # "3,640.50" -> 3640.50. A lone comma before 1-2 digits is a decimal comma.
    if "." not in text and re.fullmatch(r"\d+,\d{1,2}", text):
        text = text.replace(",", ".")
    try:
        return float(text.replace(",", ""))
    except ValueError:
        raise SignalError(f"cannot read the price {text!r}") from None


def parse_text(text: str, key: str, symbols: frozenset[str]) -> Signal:
    """Read a forwarded signal card or a typed line. Refuses anything ambiguous."""
    upper = text.upper()
    found = {s for s in symbols if s in upper.replace("/", "")}
    if "XAUUSD" in symbols and re.search(r"\bGOLD\b", upper):
        found.add("XAUUSD")
    if len(found) != 1:
        raise SignalError("need exactly one allowed symbol: " + ", ".join(sorted(symbols)))
    sides = set()
    if re.search(r"\b(BUY|LONG)\b", upper):
        sides.add("BUY")
    if re.search(r"\b(SELL|SHORT)\b", upper):
        sides.add("SELL")
    if len(sides) != 1:
        raise SignalError("need exactly one direction, BUY or SELL")

    entry = re.search(rf"\bENTRY\b{_GAP}{_NUM}(?:\s*(?:-|–|—|TO)\s*{_NUM})?", upper)
    sl = re.search(rf"\b(?:SL|STOP\s*LOSS)\b{_GAP}{_NUM}", upper)
    tp = re.search(rf"\b(?:TP|TAKE\s*PROFIT)(?:\s*1(?=\s*[:=\s]))?\b{_GAP}{_NUM}", upper)
    if not (entry and sl and tp):
        raise SignalError("need ENTRY, SL and TP, e.g. XAUUSD SELL ENTRY 3640-3645 SL 3654 TP 3625")
    first = _price(entry[1])
    second = _price(entry[2]) if entry[2] else first
    return Signal(
        key, found.pop(), sides.pop(), min(first, second), max(first, second),
        _price(sl[1]), _price(tp[1]),
    )
