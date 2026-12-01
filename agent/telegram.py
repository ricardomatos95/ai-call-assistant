"""Telegram front door: same assistant as the WhatsApp one, no business account and no tunnel needed.

You message your bot: "Book a table for 2 at Il Girasole in Trastevere on Friday around 8:30".
It works out the request, finds the number, replies with the plan, calls after you answer "yes",
and reports back. It asks Telegram for new messages itself (long polling), so nothing on your Mac
is exposed to the internet.

    python -m agent.telegram

Setup (2 minutes): in Telegram, open @BotFather > /newbot > pick a name > copy the token into .env as
TELEGRAM_BOT_TOKEN. Start this, message your bot: it replies with your user id; put it in .env as
TELEGRAM_ALLOWED and restart. From then on it only listens to you.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys

import httpx
from loguru import logger

from .config import ROOT, Config
from .whatsapp import Bot, Conversations

STATE_FILE = ROOT / "data" / "telegram_state.json"
API = "https://api.telegram.org/bot{token}/{method}"


class TGConfig:
    """What the shared assistant (whatsapp.Bot) needs, read from TELEGRAM_* settings."""

    def __init__(self) -> None:
        Config.load()  # loads .env
        env = os.getenv
        self.token = env("TELEGRAM_BOT_TOKEN", "").strip()
        self.allowed = {x.strip() for x in env("TELEGRAM_ALLOWED", "").split(",") if x.strip()}
        # same knobs as WhatsApp: TELEGRAM_* first, then WHATSAPP_*, then defaults
        self.call_via = (env("TELEGRAM_CALL_VIA") or env("WHATSAPP_CALL_VIA") or "iphone").strip().lower()
        self.call_provider = (env("TELEGRAM_CALL_PROVIDER") or env("WHATSAPP_CALL_PROVIDER") or "").strip()
        self.call_model = (env("TELEGRAM_CALL_MODEL") or env("WHATSAPP_CALL_MODEL") or "").strip()


class TelegramSender:
    def __init__(self, token: str, client: httpx.AsyncClient | None = None):
        self.token = token
        self.client = client or httpx.AsyncClient(timeout=20)

    async def call(self, method: str, **params) -> dict:
        r = await self.client.post(API.format(token=self.token, method=method), json=params)
        try:
            return r.json()
        except ValueError:
            return {"ok": False, "description": r.text[:200]}

    async def text(self, to: str, body: str) -> None:
        for i in range(0, max(len(body), 1), 4000):  # Telegram's limit is 4096 characters
            chunk = body[i:i + 4000]
            # The plan uses *bold* / _italic_ (Telegram's simple Markdown). If a name or link has a
            # stray * or _ that Telegram can't parse, send it as plain text instead.
            r = await self.call("sendMessage", chat_id=to, text=chunk, parse_mode="Markdown",
                                disable_web_page_preview=True)
            if not r.get("ok"):
                r = await self.call("sendMessage", chat_id=to, text=chunk, disable_web_page_preview=True)
                if not r.get("ok"):
                    logger.error(f"Telegram send failed: {r.get('description')}")

    async def typing(self, to: str) -> None:
        await self.call("sendChatAction", chat_id=to, action="typing")


async def handle_update(update: dict, tg: TGConfig, bot: Bot, sender: TelegramSender) -> None:
    msg = update.get("message") or {}
    chat = str((msg.get("chat") or {}).get("id", ""))
    user = str((msg.get("from") or {}).get("id", ""))
    if not chat:
        return
    if user not in tg.allowed:
        logger.warning(f"message from Telegram user {user}, not in TELEGRAM_ALLOWED")
        await sender.text(chat, f"This bot is private. Your Telegram user id is {user}. To use it, add "
                                f"TELEGRAM_ALLOWED={user} to the project's .env and restart `python -m agent.telegram`.")
        return
    text = (msg.get("text") or "").strip()
    if not text:
        await sender.text(chat, "I can only read text messages for now.")
        return
    text = re.sub(r"^/(\w+)(@\w+)?", r"\1", text)  # "/start", "/help@MyBot" -> "start", "help"
    await sender.typing(chat)
    asyncio.get_running_loop().create_task(bot.handle(chat, text))


async def poll(tg: TGConfig, bot: Bot, sender: TelegramSender, *, once: bool = False) -> None:
    """Long polling: ask Telegram for new messages (it holds the request up to 50 s), forever."""
    await sender.call("deleteWebhook")  # getUpdates doesn't work while a webhook is set
    offset: int | None = None
    while True:
        try:
            params: dict = {"timeout": 0 if once else 50, "allowed_updates": json.dumps(["message"])}
            if offset is not None:
                params["offset"] = offset
            r = await sender.client.get(API.format(token=tg.token, method="getUpdates"), params=params, timeout=65)
            data = r.json()
            if not data.get("ok"):
                if r.status_code == 401:
                    raise SystemExit("Telegram rejected TELEGRAM_BOT_TOKEN (401). Copy it again from @BotFather.")
                logger.warning(f"getUpdates: {data.get('description')}")
                await asyncio.sleep(5)
                continue
            for update in data.get("result", []):
                offset = update["update_id"] + 1
                await handle_update(update, tg, bot, sender)
        except (httpx.HTTPError, ValueError) as e:
            logger.warning(f"Telegram connection problem ({e.__class__.__name__}); retrying")
            await asyncio.sleep(3)
        if once:
            return


async def amain() -> None:
    from . import clock

    clock.use_real()  # requests are about real dates ("Friday" = this Friday), never the practice week
    tg = TGConfig()
    if not tg.token:
        sys.exit("Set TELEGRAM_BOT_TOKEN in .env (from @BotFather: /newbot).")
    sender = TelegramSender(tg.token)
    me = await sender.call("getMe")
    if not me.get("ok"):
        sys.exit(f"Telegram rejected the token: {me.get('description')}")
    bot = Bot(tg, sender)
    bot.convos = Conversations(STATE_FILE)
    name = me["result"].get("username")
    print(f"Telegram bot @{name} is listening (calls via: {tg.call_via}). Ctrl+C to stop.")
    if not tg.allowed:
        print("  ! TELEGRAM_ALLOWED is empty: message the bot once and it will tell you your user id.")
    await poll(tg, bot, sender)


def main() -> None:
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
