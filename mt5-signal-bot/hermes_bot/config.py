"""Settings, read from the environment and an optional .env file."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from pathlib import Path


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    telegram_token: str = field(default="", repr=False)
    admin_ids: frozenset[int] = frozenset()
    broker: str = "paper"
    execution: str = "auto"
    allow_real: bool = False

    mt5_path: str = ""
    mt5_login: int = 0
    mt5_password: str = field(default="", repr=False)
    mt5_server: str = ""
    magic: int = 440044
    symbol_map: dict[str, str] = field(default_factory=dict)
    deviation_points: int = 50

    feed_url: str = "https://hermes.phantom-intelligence.com/api/"
    feed_poll_seconds: float = 15
    allowed_symbols: frozenset[str] = frozenset({"XAUUSD"})
    signal_ttl_minutes: float = 90

    risk_pct: float = 0.5
    max_daily_loss_pct: float = 2
    max_drawdown_pct: float = 10
    max_trades_per_day: int = 5
    max_open_trades: int = 2
    max_lot: float = 1.0
    min_rr: float = 1.0
    max_spread_pct_of_sl: float = 15
    break_even_at_r: float = 1.0

    paper_balance: float = 10_000
    db_path: str = "hermes_bot.db"

    def broker_symbol(self, symbol: str) -> str:
        return self.symbol_map.get(symbol, symbol)


def read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip("\"'")
    return values


def load(env_file: str = ".env") -> Config:
    raw = {**read_env_file(Path(env_file)), **os.environ}

    def text(name: str, default: str) -> str:
        return raw.get(name, "").strip() or default

    def number(name: str, default: float, low: float, high: float) -> float:
        value = text(name, str(default))
        try:
            result = float(value)
        except ValueError:
            raise ConfigError(f"{name} must be a number, got {value!r}") from None
        if not math.isfinite(result) or not low <= result <= high:
            raise ConfigError(f"{name} must be between {low:g} and {high:g}, got {value}")
        return result

    def choice(name: str, default: str, options: tuple[str, ...]) -> str:
        value = text(name, default).lower()
        if value not in options:
            raise ConfigError(f"{name} must be one of {', '.join(options)}, got {value!r}")
        return value

    token = text("TELEGRAM_TOKEN", "")
    if not token:
        raise ConfigError("TELEGRAM_TOKEN is missing (create a bot with @BotFather)")
    try:
        admins = frozenset(int(x) for x in text("ADMIN_IDS", "").split(",") if x.strip())
    except ValueError:
        raise ConfigError("ADMIN_IDS must be numeric Telegram user ids, comma separated") from None
    if not admins:
        raise ConfigError("ADMIN_IDS is missing: without it nobody could control the bot")

    symbol_map = {}
    for pair in text("SYMBOL_MAP", "").split(","):
        if pair.strip():
            name, sep, target = pair.partition("=")
            if not sep or not target.strip():
                raise ConfigError(f"SYMBOL_MAP entry {pair!r} should look like XAUUSD=XAUUSDm")
            symbol_map[name.strip().upper()] = target.strip()

    feed_url = text("FEED_URL", Config.feed_url)
    if not feed_url.startswith("https://"):
        raise ConfigError("FEED_URL must start with https://")

    return Config(
        telegram_token=token,
        admin_ids=admins,
        broker=choice("BROKER", "paper", ("paper", "mt5")),
        execution=choice("EXECUTION", "auto", ("auto", "confirm", "notify")),
        allow_real=text("ALLOW_REAL_ACCOUNT", "no").lower() == "yes",
        mt5_path=text("MT5_PATH", ""),
        mt5_login=int(number("MT5_LOGIN", 0, 0, 1e15)),
        mt5_password=text("MT5_PASSWORD", ""),
        mt5_server=text("MT5_SERVER", ""),
        magic=int(number("MAGIC", 440044, 1, 2**31)),
        symbol_map=symbol_map,
        deviation_points=int(number("DEVIATION_POINTS", 50, 0, 10_000)),
        feed_url=feed_url,
        feed_poll_seconds=number("FEED_POLL_SECONDS", 15, 5, 60),
        allowed_symbols=frozenset(
            s.strip().upper() for s in text("ALLOWED_SYMBOLS", "XAUUSD").split(",") if s.strip()
        ),
        signal_ttl_minutes=number("SIGNAL_TTL_MINUTES", 90, 1, 1440),
        risk_pct=number("RISK_PCT", 0.5, 0.01, 5),
        max_daily_loss_pct=number("MAX_DAILY_LOSS_PCT", 2, 0.1, 20),
        max_drawdown_pct=number("MAX_DRAWDOWN_PCT", 10, 1, 50),
        max_trades_per_day=int(number("MAX_TRADES_PER_DAY", 5, 1, 100)),
        max_open_trades=int(number("MAX_OPEN_TRADES", 2, 1, 20)),
        max_lot=number("MAX_LOT", 1, 0.001, 100),
        min_rr=number("MIN_RR", 1, 0, 20),
        max_spread_pct_of_sl=number("MAX_SPREAD_PCT_OF_SL", 15, 0.1, 100),
        break_even_at_r=number("BREAK_EVEN_AT_R", 1, 0, 20),
        paper_balance=number("PAPER_BALANCE", 10_000, 1, 1e9),
        db_path=text("DB_PATH", "hermes_bot.db"),
    )
