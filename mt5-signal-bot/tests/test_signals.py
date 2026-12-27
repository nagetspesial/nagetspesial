import pytest

from hermes_bot.signals import Signal, SignalError, parse_feed, parse_text

SYMBOLS = frozenset({"XAUUSD"})
ROW = {
    "id": 7, "symbol": "XAUUSD", "direction": "SELL", "status": "CONFIRMED_ENTRY",
    "entry_low": 3640.0, "entry_high": 3645.0, "sl": 3654.0, "tp": 3625.25,
    "live_price": 3642.0, "created_at": "2026-12-24T14:34:57.722196+00:00",
}


def test_feed_row_is_read():
    snapshot = parse_feed({"trades": [ROW]})
    assert snapshot.items[0].signal == Signal("h7", "XAUUSD", "SELL", 3640, 3645, 3654, 3625.25)
    assert snapshot.prices == {"XAUUSD": 3642.0}


def test_bad_rows_are_dropped_but_a_changed_format_is_an_error():
    wrong_side = {**ROW, "id": 8, "sl": 3600}
    assert [i.signal.key for i in parse_feed({"trades": [wrong_side, ROW]}).items] == ["h7"]
    for broken in ({"trades": [{"foo": 1}]}, {"other": []}, []):
        with pytest.raises(SignalError):
            parse_feed(broken)


@pytest.mark.parametrize("text", [
    "XAUUSD SELL ENTRY 3640-3645 SL 3654 TP 3625.25",
    "🎯 GOLD (XAU/USD)\nSELL\nEntry: 3,640.00 – 3,645.00\nStop Loss: 3,654\n"
    "TP1: 3,625.25\nTP2: 3600",
])
def test_text_is_parsed(text):
    s = parse_text(text, "m1", SYMBOLS)
    assert (s.side, s.entry_low, s.entry_high, s.sl, s.tp) == ("SELL", 3640, 3645, 3654, 3625.25)


@pytest.mark.parametrize("text", [
    "hello",
    "XAUUSD BUY or SELL ENTRY 3640 SL 3654 TP 3625",
    "XAUUSD SELL ENTRY 3640 TP 3625",
    "XAUUSD BUY ENTRY 3640 SL 3654 TP 3625",
    "EURUSD SELL ENTRY 1.1 SL 1.2 TP 1.0",
])
def test_ambiguous_or_wrong_text_is_refused(text):
    with pytest.raises(SignalError):
        parse_text(text, "m1", SYMBOLS)
