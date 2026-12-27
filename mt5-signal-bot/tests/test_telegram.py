"""Real Telegram updates through the real handlers, with only the network replaced."""

import asyncio
import json
from datetime import datetime, timezone

from telegram import Update
from telegram.ext import Application
from telegram.request import BaseRequest

from hermes_bot.__main__ import Bot
from hermes_bot.broker import PaperBroker
from hermes_bot.config import Config
from hermes_bot.engine import Engine
from hermes_bot.signals import Signal
from hermes_bot.store import Store

ADMIN, STRANGER = 111, 222


class Offline(BaseRequest):
    read_timeout = 1

    def __init__(self):
        self.sent = []

    async def initialize(self): pass
    async def shutdown(self): pass

    async def do_request(self, url, method, request_data=None, **_):
        name = url.rsplit("/", 1)[1]
        if name == "getMe":
            result = {"id": 1, "is_bot": True, "first_name": "b", "username": "b"}
        elif name == "sendMessage":
            self.sent.append(request_data.parameters)
            result = {"message_id": 9, "date": 0, "chat": {"id": ADMIN, "type": "private"}}
        else:
            result = True
        return 200, json.dumps({"ok": True, "result": result}).encode()


def run(scenario):
    async def main():
        cfg = Config(telegram_token="1:x", admin_ids=frozenset({ADMIN}))
        store = Store(":memory:")
        engine = Engine(cfg, store, PaperBroker(store, 10_000))
        bot, net = Bot(cfg, engine), Offline()
        real = Application.builder

        Application.builder = staticmethod(lambda: real().request(net).get_updates_request(net))
        try:
            app = bot.build()
        finally:
            Application.builder = real
        await app.initialize()

        async def deliver(user, text=None, data=None):
            who = {"id": user, "is_bot": False, "first_name": "u"}
            message = {"message_id": 5, "date": int(datetime.now(timezone.utc).timestamp()),
                       "chat": {"id": user, "type": "private"}, "from": who, "text": text or "x"}
            if text and text.startswith("/"):
                message["entities"] = [
                    {"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
            update = {"update_id": 1, "message": message}
            if data:
                update = {"update_id": 1, "callback_query": {
                    "id": "1", "from": who, "chat_instance": "1", "data": data,
                    "message": message}}
            await app.process_update(Update.de_json(update, app.bot))
        await scenario(engine, net, deliver)
        await app.shutdown()
    asyncio.run(main())


def test_strangers_are_ignored():
    async def scenario(engine, net, deliver):
        engine._account()
        engine.submit(Signal("h1", "XAUUSD", "SELL", 3640, 3645, 3654, 3620), trusted=False)
        await deliver(STRANGER, "/pause")
        await deliver(STRANGER, data="closeall")
        await deliver(STRANGER, data="y:h1")
        assert not engine.paused and not net.sent
        assert engine.store.trade("paper", "h1")["status"] == "confirm"
    run(scenario)


def test_admin_commands_and_buttons():
    async def scenario(engine, net, deliver):
        await deliver(ADMIN, "/status")
        assert "PAPER" in net.sent[-1]["text"]
        await deliver(ADMIN, "/mode confirm")
        assert engine.execution == "confirm"
        await deliver(ADMIN, "XAUUSD SELL ENTRY 3640-3645 SL 3654 TP 3620")
        button = net.sent[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        await deliver(ADMIN, data=button)
        assert engine.store.trade("paper", button[2:])["status"] == "waiting"
        await deliver(ADMIN, data="closeall")
        assert engine.paused
        await deliver(ADMIN, "good morning")
        assert "Not a signal" in net.sent[-1]["text"]
    run(scenario)
