# MT5 signal bot

A private Telegram bot that reads the public [Phantom Analyst / Hermes](https://hermes.phantom-intelligence.com/) signal feed, alerts you, and trades the signals automatically on MetaTrader 5. Not affiliated with that site.

> Trading leveraged gold can lose your whole deposit. A signal feed is not proof of an edge. Start with `paper`, then an MT5 demo account.

## What it does

- Polls the feed and takes new `CONFIRMED_ENTRY` signals, once each.
- Enters **only while price is inside the published zone**. If price never comes back within 90 minutes, or hits the target or stop first, the signal is dropped.
- Sizes each trade from the stop distance (0.5% of equity by default) and sends SL and TP with the order.
- Moves the stop to entry at +1R.
- Stops itself at a daily loss limit and at a total drawdown limit.
- Asks for approval before trading any signal you forward or type.
- Records your own results from the broker (`/stats`).

## Setup

You need Python 3.11+. The `MetaTrader5` package only exists for Windows, so for MT5 use a Windows PC or VPS that stays on. Paper mode runs anywhere.

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy the token. Get your numeric user ID from [@userinfobot](https://t.me/userinfobot).
2. In this folder:
   ```
   python -m venv .venv
   .venv\Scripts\activate          (Linux/macOS: source .venv/bin/activate)
   pip install -r requirements.txt
   copy .env.example .env          (Linux/macOS: cp .env.example .env)
   ```
3. Put `TELEGRAM_TOKEN` and `ADMIN_IDS` in `.env`.
4. Press **Start** in your bot's chat, then run `python -m hermes_bot`.

### Move to an MT5 demo account

1. Install MT5, log in to a **demo** account, and turn on the **Algo Trading** button.
2. In `.env` set `BROKER=mt5` and `SYMBOL_MAP=XAUUSD=<name in Market Watch>` (Exness Standard accounts usually use `XAUUSDm`).
3. Restart the bot and send `/status`. It should say `MT5 demo` with no warning.

Orders on a real account are refused unless you set `ALLOW_REAL_ACCOUNT=yes`.

On Windows, `start.bat` runs the bot and restarts it if it stops. To launch it at log-on, press Win+R, open `shell:startup`, and put a shortcut to `start.bat` there. MT5 needs a logged-in desktop session, so on a VPS **disconnect** from Remote Desktop instead of signing out.

## Commands

| Command | Effect |
|---|---|
| `/status` | Account, limits, feed health |
| `/positions` | Open and waiting trades |
| `/stats` | Your own results |
| `/mode auto` / `confirm` / `notify` | Trade alone / ask first / alerts only |
| `/pause`, `/resume` | Stop and restart new trades. `/resume` also restarts the drawdown count |
| `/closeall` | Close the bot's trades and pause |

All settings are explained in [`.env.example`](.env.example).

## Good to know

- The feed is undocumented. If its format changes, the bot reports it and stops taking new signals.
- After an outage of more than 2 minutes, signals that appeared meanwhile are ignored as old news.
- If the broker's answer to an order is unclear, the bot looks the order up and never sends it twice.
- SL and TP are stored at the broker, so they work while the bot is off. Break-even does not.
- Limits block *new* trades. Slippage or a price gap can still lose more than the set risk.
- The daily limit resets at 00:00 UTC. A withdrawal looks like a loss to the limits.
- There is no news filter: use `/pause` before major releases.
- Polling uses roughly 0.5 GB of traffic a day at the default 15 seconds.
- Paper mode sees one price per poll. It tests the bot, not the strategy.

## Tests

```
pip install pytest
python -m pytest
```
