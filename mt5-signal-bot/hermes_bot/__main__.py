"""Telegram front end. Run with: python -m hermes_bot"""

from __future__ import annotations

import asyncio
import logging
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from .broker import BrokerError, PaperBroker
from .config import Config, ConfigError, load
from .engine import Engine, Event
from .signals import SignalError, fetch_feed, parse_text
from .store import Store

log = logging.getLogger("hermes_bot")

HELP = """Commands
/status – account, limits, feed
/positions – open and waiting trades
/stats – your own real results
/mode auto|confirm|notify
/pause – no new trades, cancel waiting ones
/resume
/closeall – close the bot's trades and pause

Forward or type a signal and I ask before trading it:
XAUUSD SELL ENTRY 3640-3645 SL 3654 TP 3625"""


class Bot:
    def __init__(self, cfg: Config, engine: Engine) -> None:
        self.cfg, self.engine = cfg, engine
        # MT5 and SQLite are used from this one thread only.
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="engine")
        self.feed_down = 0
        self.sending = asyncio.Lock()
        self.retry_at = 0.0

    async def run(self, function, *args):
        return await asyncio.get_running_loop().run_in_executor(self.worker, function, *args)

    async def flush(self, app: Application) -> None:
        """Messages stay queued until every admin was tried, so a Telegram outage loses nothing."""
        async with self.sending:
            if time.monotonic() < self.retry_at:
                return
            while self.engine.outbox:
                event: Event = self.engine.outbox[0]
                markup = None
                if event.confirm_key:
                    markup = InlineKeyboardMarkup([[
                        InlineKeyboardButton("✅ Trade it", callback_data=f"y:{event.confirm_key}"),
                        InlineKeyboardButton("❌ Skip", callback_data=f"n:{event.confirm_key}"),
                    ]])
                delivered = False
                for admin in self.cfg.admin_ids:
                    try:
                        await app.bot.send_message(admin, event.text, reply_markup=markup)
                        delivered = True
                    except TelegramError as error:
                        log.warning("cannot message admin %s: %s", admin, error)
                if not delivered:
                    del self.engine.outbox[:-200]
                    self.retry_at = time.monotonic() + 30
                    return
                self.engine.outbox.remove(event)

    # --- timers ------------------------------------------------------------

    async def poll_feed(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            snapshot = await asyncio.to_thread(fetch_feed, self.cfg.feed_url)
        except (OSError, ValueError, EOFError, SignalError) as error:
            self.feed_down += 1
            log.warning("feed: %s", error)
            if self.feed_down == 10:
                self.engine.say(f"📴 The signal feed has failed 10 times in a row: {error}")
        else:
            if self.feed_down >= 10:
                self.engine.say("📶 The signal feed is back.")
            self.feed_down = 0
            await self.run(self.engine.on_feed, snapshot)
        await self.flush(context.application)

    async def tick(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.run(self.engine.tick)
        await self.flush(context.application)

    # --- commands ------------------------------------------------------------

    async def reply(self, update: Update, function, *args) -> None:
        try:
            text = await self.run(function, *args)
        except BrokerError as error:
            text = f"🔌 Broker problem: {error}"
        await update.effective_message.reply_text(text or "Done.")

    async def help(self, update: Update, _) -> None:
        await update.effective_message.reply_text(HELP)

    async def status(self, update: Update, _) -> None:
        await self.reply(update, self.engine.status)

    async def positions(self, update: Update, _) -> None:
        await self.reply(update, self.engine.list_positions)

    async def stats(self, update: Update, _) -> None:
        await self.reply(update, self.engine.stats)

    async def pause(self, update: Update, _) -> None:
        def act() -> str:
            count = self.engine.pause("paused by you")
            return f"⏸ Paused. {count} waiting signal(s) cancelled. Open trades keep their SL/TP."
        await self.reply(update, act)

    async def resume(self, update: Update, _) -> None:
        def act() -> str:
            self.engine.resume()
            return "▶️ Trading resumed."
        await self.reply(update, act)

    async def mode(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        wanted = (context.args or [""])[0].lower()
        if wanted not in ("auto", "confirm", "notify"):
            await update.effective_message.reply_text("Use /mode auto, confirm or notify")
            return

        def act() -> str:
            self.engine.set_execution(wanted)
            return f"New signals: {wanted}."
        await self.reply(update, act)

    async def close_all(self, update: Update, _) -> None:
        await update.effective_message.reply_text(
            "Close every trade this bot opened, and pause?",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("Close all", callback_data="closeall"),
                InlineKeyboardButton("Keep", callback_data="keep"),
            ]]),
        )

    async def button(self, update: Update, _) -> None:
        query = update.callback_query
        if query.from_user.id not in self.cfg.admin_ids:
            await query.answer("Not allowed.")
            return
        try:
            await query.answer()
            await query.edit_message_reply_markup(None)
        except TelegramError:
            pass  # an old or already used button; the engine decides what still counts
        if query.data == "closeall":
            await self.reply(update, self.engine.close_all)
        elif query.data[:2] in ("y:", "n:"):
            await self.reply(update, self.engine.answer, query.data[2:], query.data[0] == "y")

    async def message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        try:
            key = f"m{message.chat_id}-{message.message_id}"
            signal = parse_text(message.text or message.caption or "", key,
                                self.cfg.allowed_symbols)
        except SignalError as error:
            await message.reply_text(f"Not a signal I can use: {error}")
            return
        try:
            await self.run(self.engine.submit, signal, False)
        except BrokerError as error:
            await message.reply_text(f"🔌 Broker problem: {error}")
        await self.flush(context.application)

    async def error(self, _, context: ContextTypes.DEFAULT_TYPE) -> None:
        log.error("unhandled error", exc_info=context.error)

    def build(self) -> Application:
        app = Application.builder().token(self.cfg.telegram_token).build()
        admin = filters.User(user_id=list(self.cfg.admin_ids)) & filters.ChatType.PRIVATE \
            & filters.UpdateType.MESSAGE
        for names, handler in (
            (["start", "help"], self.help), ("status", self.status), ("positions", self.positions),
            ("stats", self.stats), ("pause", self.pause), ("resume", self.resume),
            ("mode", self.mode), ("closeall", self.close_all),
        ):
            app.add_handler(CommandHandler(names, handler, filters=admin))
        app.add_handler(CallbackQueryHandler(self.button))
        app.add_handler(MessageHandler(admin & (filters.TEXT | filters.CAPTION) & ~filters.COMMAND,
                                       self.message))
        app.add_error_handler(self.error)
        once = {"max_instances": 1, "coalesce": True, "misfire_grace_time": None}
        app.job_queue.run_repeating(self.poll_feed, self.cfg.feed_poll_seconds, first=1,
                                    job_kwargs=once)
        app.job_queue.run_repeating(self.tick, 2, first=2, job_kwargs=once)
        return app


def single_instance() -> socket.socket:
    """Two copies would trade every signal twice."""
    lock = socket.socket()
    if sys.platform == "win32":
        lock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        lock.bind(("127.0.0.1", 47653))
    except OSError:
        raise ConfigError("the bot is already running on this computer") from None
    return lock


def main() -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "apscheduler"):  # httpx logs URLs, which contain the bot token
        logging.getLogger(noisy).setLevel(logging.WARNING)
    try:
        cfg = load()
        lock = single_instance()
        store = Store(cfg.db_path)
        if cfg.broker == "mt5":
            from .broker_mt5 import MT5Broker
            broker = MT5Broker(cfg)
        else:
            broker = PaperBroker(store, cfg.paper_balance)
    except (ConfigError, BrokerError) as error:
        sys.exit(f"Cannot start: {error}")
    engine = Engine(cfg, store, broker)
    engine.say(f"🤖 Started. Broker: {cfg.broker}, mode: {engine.execution}. /help for commands.")
    bot = Bot(cfg, engine)
    bot.build().run_polling(allowed_updates=["message", "callback_query"], bootstrap_retries=-1)
    lock.close()


if __name__ == "__main__":
    main()
