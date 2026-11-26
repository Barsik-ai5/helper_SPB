"""Use an interactive local terminal to create a dedicated Telegram authorization."""

import asyncio
import os
from getpass import getpass
from pathlib import Path


async def main():
    from pyrogram import Client

    path = Path(".evening") / "telegram-session.txt"
    path.parent.mkdir(exist_ok=True)
    if path.exists():
        raise SystemExit("В .evening уже лежит telegram-session.txt. Используй или убери его вручную.")
    api_id = int(input("Telegram API_ID: ").strip())
    api_hash = getpass("Telegram API_HASH: ").strip()
    phone = getpass("Номер Telegram с кодом страны: ").strip()
    async with Client("new-evening-reader", api_id=api_id, api_hash=api_hash,
                      phone_number=phone, in_memory=True, no_updates=True) as client:
        for username in ("den_v_kadre", "Dozor_Ru_RF"):
            await client.get_chat(username)
            print(f"Источник доступен: @{username}")
        session = await client.export_session_string()
    with open(path, "x", encoding="utf-8", opener=lambda name, flags: os.open(name, flags, 0o600)) as result:
        result.write(session + "\n")
    print("Сессия сохранена локально в .evening/telegram-session.txt для поля SESSION_STRING на BotHost.")


if __name__ == "__main__":
    asyncio.run(main())
