"""Evening digests for Helper_SPB."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from html import escape
from pathlib import Path

import requests

from evening_rules import LINK, format_body, is_followup, night_key, read_notice, render
from evening_store import Store

LOG = logging.getLogger("evening")
MSK = timezone(timedelta(hours=3))
POLL_SECONDS = 60
MIN_HOUR = 17
FOLLOWUP_END_HOUR = 6
EVENING_COMMANDS = {"/evening": "menu", "/summary": "summary", "/update": "scan", "/destinations": "destinations"}
EVENING_CALLBACKS = {"approve", "revoke", "send", "cancel", "redo", "edit", "skip", "dest", "select"} | set(
    EVENING_COMMANDS.values()
)


def message_command(message):
    words = (message.get("text") or "").split(maxsplit=1)
    return words[0].split("@", 1)[0] if words else ""


def moment():
    return datetime.now(MSK)


def active_followup_date(now):
    if now.hour < FOLLOWUP_END_HOUR:
        return now.date() - timedelta(days=1)
    return now.date() if now.hour >= MIN_HOUR else None


def draft_is_open(key, now):
    day, separator, _ = key.partition("~")
    current = active_followup_date(now) if separator else now.date()
    return current is not None and day == current.isoformat()


def source_details(post, published, caption):
    photo_id = post.photo.file_unique_id if post.photo else ""
    fingerprint = hashlib.sha256(f"{caption}\n{photo_id}".encode()).hexdigest()
    return post.id, published, fingerprint


@dataclass(frozen=True)
class Config:
    owner: int
    token: str
    api_id: int
    api_hash: str
    session: str
    gemini_key: str
    model: str
    test_mode: bool
    data: Path
    source: str = "den_v_kadre"
    federal: str = "Dozor_Ru_RF"

    @classmethod
    def load(cls, token=None):
        invisibles = str.maketrans("", "", "\ufeff\u200b")
        env = {key.translate(invisibles).strip(): value.translate(invisibles).strip().strip("\"'").strip()
               for key, value in os.environ.items()}
        if token is not None:
            env["BOT_TOKEN"] = token
        required = ("ADMIN_ID", "BOT_TOKEN", "API_ID", "API_HASH", "SESSION_STRING", "GEMINI_API_KEY")
        missing = [key for key in required if not env.get(key)]
        if missing:
            raise ValueError("Требуются переменные: " + ", ".join(missing))
        try:
            owner, api_id = int(env["ADMIN_ID"]), int(env["API_ID"])
            if owner <= 0 or api_id <= 0:
                raise ValueError
        except ValueError:
            raise ValueError("ADMIN_ID и API_ID должны быть положительными числами") from None
        model = env.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
        if not re.fullmatch(r"gemini-[a-z0-9.-]+", model):
            raise ValueError("GEMINI_MODEL должен быть идентификатором модели Gemini")
        mode = env.get("EVENING_MODE", "test")
        if mode not in {"test", "production"}:
            raise ValueError("EVENING_MODE: test или production")
        data_default = "/app/data/evening" if Path("/app/data").is_dir() else ".evening"
        return cls(owner, env["BOT_TOKEN"], api_id, env["API_HASH"], env["SESSION_STRING"],
                   env["GEMINI_API_KEY"], model, mode == "test", Path(env.get("EVENING_DATA_DIR", data_default)))


class APIError(RuntimeError):
    def __init__(self, method, code=None):
        super().__init__(method)
        self.code = code


class BotAPI:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}"

    def _call(self, method, payload):
        try:
            response = requests.post(
                f"{self.base}/{method}", json=payload, timeout=(5, 30), allow_redirects=False,
            )
            result = response.json()
        except (requests.RequestException, ValueError):
            raise APIError(method) from None
        if isinstance(result, dict) and result.get("ok") is True and "result" in result:
            return result["result"]
        code = result.get("error_code") if isinstance(result, dict) and result.get("ok") is False else None
        raise APIError(method, code if isinstance(code, int) else None)

    async def call(self, method, **payload):
        return await asyncio.to_thread(self._call, method, payload)

    async def send(self, chat_id, text, rows=None, markup_html=False, reply_to=None):
        payload = {"chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True}}
        if rows:
            payload["reply_markup"] = {"inline_keyboard": rows}
        if markup_html:
            payload["parse_mode"] = "HTML"
        if reply_to is not None:
            payload["reply_parameters"] = {"message_id": reply_to}
        return await self.call("sendMessage", **payload)


async def poll_bot(telegram, process_update):
    offset = None
    while True:
        try:
            updates = await telegram.call("getUpdates", offset=offset, timeout=20,
                                          allowed_updates=["message", "callback_query", "my_chat_member"])
            for item in updates:
                offset = item["update_id"] + 1
                try:
                    await process_update(item)
                except Exception as error:
                    LOG.warning("Обработка обновления: %s", type(error).__name__)
        except APIError as error:
            LOG.warning("Telegram polling: %s", error.code or "сеть")
            await asyncio.sleep(5)


def pick_style(config, facts, previous=None):
    """Gemini selects a wording variant. Facts and publishable text remain bounded."""
    fallback = 0 if previous is None else (previous + 1) % 3
    allowed = [style for style in range(3) if style != previous]
    instructions = (
        "Выбери вариант вступления для спокойной вечерней сводки по готовым редакционным фактам. "
        "0 — прямой, 1 — разговорный, 2 — обзорный. Верни только одну цифру из "
        + ", ".join(map(str, allowed)) + ". Факты: " + json.dumps(facts, ensure_ascii=False)
    )
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{config.model}:generateContent"
    try:
        response = requests.post(url, headers={"x-goog-api-key": config.gemini_key},
                                 json={"contents": [{"parts": [{"text": instructions}]}],
                                       "generationConfig": {"temperature": 0.3, "maxOutputTokens": 128}},
                                 timeout=(5, 20), allow_redirects=False)
        response.raise_for_status()
        parts = response.json()["candidates"][0]["content"]["parts"]
        raw = "".join(part.get("text", "") for part in parts if not part.get("thought")).strip()
        return int(raw) if raw in {str(style) for style in allowed} else fallback
    except (requests.RequestException, ValueError, KeyError, IndexError, TypeError) as error:
        LOG.warning("Gemini: использован шаблон (%s)", type(error).__name__)
        return fallback


def button(label, action):
    return {"text": label, "callback_data": action}


def member_can_post(kind, member):
    status = member.get("status")
    if status == "creator":
        return True
    if kind == "channel":
        return status == "administrator" and bool(member.get("can_post_messages"))
    if status == "restricted":
        return bool(member.get("is_member") and member.get("can_send_messages"))
    return status in {"member", "administrator"}


def publication_html(body):
    text = escape(render(body))
    title, action = "Дозор.ру | Питер и Ленинградская область", "Подписаться"
    prefix = text.rsplit(f"{title} — {action}", 1)[0]
    return f'{prefix}<a href="{LINK}">{title}</a> — <a href="{LINK}">{action}</a>'


class Evening:
    def __init__(self, config, store, telegram, reader):
        self.config = config
        self.store = store
        self.telegram = telegram
        self.reader = reader
        self.edit_target = None
        self.lock = asyncio.Lock()

    async def tell(self, text, rows=None):
        return await self.telegram.send(self.config.owner, text, rows)

    async def history_facts(self, source_date, since=None):
        start = since or source_date.replace(hour=0, minute=0, second=0, microsecond=0)
        facts = {}
        async for item in self.reader.get_chat_history(self.config.federal, offset_date=source_date):
            if not item.date:
                continue
            time_posted = datetime.fromtimestamp(item.date.timestamp(), MSK)
            if time_posted < start:
                break
            if time_posted > source_date:
                continue
            notice = read_notice(str(item.text or item.caption or ""))
            if notice:
                region, state = notice
                facts.setdefault(region, state)
        return facts

    async def source_post(self, day):
        async for post in self.reader.get_chat_history(self.config.source, limit=60):
            if not post.date:
                continue
            local = datetime.fromtimestamp(post.date.timestamp(), MSK)
            if local.date() < day:
                break
            caption = str(post.caption or post.text or "")
            if local.date() == day and post.photo and night_key(caption, day):
                return source_details(post, local, caption)
        return None

    async def followup_post(self, base, requested=None):
        evening = date.fromisoformat(base["night"])
        start = datetime.fromisoformat(f'{evening}T{base["stamp"]}').replace(tzinfo=MSK)
        end = (start + timedelta(days=1)).replace(hour=FOLLOWUP_END_HOUR, minute=0)

        def matches(post):
            if not post or not post.date or post.id <= base["post_id"]:
                return None
            published = datetime.fromtimestamp(post.date.timestamp(), MSK)
            caption = str(post.caption or post.text or "")
            if start <= published < end and is_followup(caption, evening):
                return source_details(post, published, caption)
            return None

        if requested is not None:
            return matches(await self.reader.get_messages(self.config.source, requested))
        async for post in self.reader.get_chat_history(self.config.source):
            if post.id <= base["post_id"]:
                break
            result = matches(post)
            if result:
                return result
        return None

    async def refresh_followup(self, base, post):
        post_id, published, fingerprint = post
        key = f'{base["night"]}~{post_id}'
        current = self.store.draft(key)
        if current and (current["fingerprint"] == fingerprint or current["state"] == "skipped" or self.store.frozen(key)):
            return current
        start = datetime.fromisoformat(f'{base["night"]}T{base["stamp"]}').replace(tzinfo=MSK)
        facts = await self.history_facts(published, since=start)
        stamp = published.strftime("%H:%M")
        style = await asyncio.to_thread(pick_style, self.config, facts)
        body = format_body(facts, stamp, style, followup=True)
        return self.store.put_draft(key, post_id, fingerprint, facts, stamp, body, style)

    async def check_followup(self):
        night = active_followup_date(moment())
        base = self.store.draft(night.isoformat()) if night else None
        if not base:
            await self.tell("Дополнение можно проверить после появления основного вечернего черновика.",
                            [[button("Основной выпуск", "summary"), button("Меню", "menu")]])
            return
        try:
            post = await self.followup_post(base)
            draft = await self.refresh_followup(base, post) if post else None
        except Exception as error:
            LOG.warning("Проверка дополнения: %s", type(error).__name__)
            await self.tell("Источник сейчас недоступен. Попробуй проверить дополнение позже.")
            return
        if not draft:
            await self.tell("Нового дополнения к этому выпуску пока нет.",
                            [[button("Проверить ещё раз", "scan"), button("Меню", "menu")]])
        elif draft["state"] == "skipped":
            await self.tell("Это дополнение уже пропущено.")
        elif self.store.frozen(draft["night"]) and draft["fingerprint"] != post[2]:
            await self.tell("Источник изменил уже отправленное дополнение. Повторной отправки нет.")
        else:
            await self.preview(draft)

    async def refresh(self, day, notify=False):
        key = day.isoformat()
        current = self.store.draft(key)
        if current and (current["state"] == "skipped" or self.store.frozen(key)):
            return current
        post = await self.source_post(day)
        if post is None:
            if current and current["state"] == "ready":
                self.store.edit(key, current["body"], current["style"], "stale")
                if notify:
                    await self.tell("Исходный пост больше не найден. Черновик снят с отправки.")
            return None
        post_id, local, fingerprint = post
        preview_key = f"preview:{key}:{fingerprint}"
        if current and current["fingerprint"] == fingerprint and current["state"] == "ready":
            if notify and not self.store.has_action(preview_key):
                await self.preview(current)
                self.store.once(preview_key)
            return current
        facts = await self.history_facts(local)
        stamp = local.strftime("%H:%M")
        style = await asyncio.to_thread(pick_style, self.config, facts)
        draft = self.store.put_draft(key, post_id, fingerprint, facts, stamp, format_body(facts, stamp, style), style)
        if notify:
            await self.preview(draft)
            self.store.once(preview_key)
        return draft

    async def preview(self, draft):
        tag = f'{draft["night"]}:{draft["version"]}'
        rows = [[button("Выбрать получателей", "dest:" + tag)]]
        if not self.store.frozen(draft["night"]):
            rows.extend([[button("Перефразировать", "redo:" + tag), button("Редактировать", "edit:" + tag)],
                         [button("Пропустить выпуск", "skip:" + tag)]])
        rows.append([button("Проверить дополнение", "scan")])
        label = "ТЕСТ · черновик" if self.config.test_mode else "Черновик"
        day, _, supplement = draft["night"].partition("~")
        edition = " · дополнение" if supplement else ""
        await self.tell(f'{label}, {day}{edition} · v{draft["version"]}\n\n'
                        f'{render(draft["body"])}\n\nОригинал для сверки: '
                        f'https://t.me/{self.config.source}/{draft["post_id"]}', rows)

    async def list_destinations(self):
        rows = []
        for chat in self.store.destinations():
            approved = chat["approved"]
            label = f'{"Отключить" if approved else "Разрешить"} · {chat["title"][:45]}'
            rows.append([button(label, f'{"revoke" if approved else "approve"}:{chat["id"]}')])
        text = ("Одобри получателей здесь. В тестовом режиме можно включить один групповой чат."
                if rows else "Добавь бота в чат, чтобы он появился в списке получателей.")
        await self.tell(text, rows + [[button("Меню", "menu")]])

    async def show_menu(self):
        await self.tell("Вечерние сводки", [
            [button("Основной выпуск", "summary")],
            [button("Проверить дополнение", "scan")],
            [button("Получатели", "destinations")],
        ])

    async def show_summary(self):
        draft = await self.refresh(moment().date())
        if draft and draft["state"] == "ready":
            await self.preview(draft)
            self.store.once(f'preview:{draft["night"]}:{draft["fingerprint"]}')
        else:
            text = "Выпуск на сегодня пропущен." if draft else "Жду сегодняшний вечерний пост источника."
            await self.tell(text, [[button("Меню", "menu")]])

    async def navigate(self, action):
        handlers = {
            "menu": self.show_menu,
            "summary": self.show_summary,
            "scan": self.check_followup,
            "destinations": self.list_destinations,
        }
        await handlers[action]()

    def pending_targets(self, night):
        targets = self.store.destinations(True)
        if self.config.test_mode and (len(targets) != 1 or targets[0]["kind"] == "channel"):
            return []
        parent, separator, _ = night.partition("~")
        if separator:
            sent = self.store.published_messages(parent)
            targets = [chat for chat in targets if chat["id"] in sent]
        return [chat for chat in targets if self.store.can_send(night, chat["id"])]

    async def choose_targets(self, draft):
        tag = f'{draft["night"]}:{draft["version"]}'
        targets = self.pending_targets(draft["night"])
        if not targets:
            await self.tell("Дополнение можно отправить только туда, где уже опубликован основной выпуск."
                            if "~" in draft["night"] else "Нет доступных получателей для этого выпуска. Проверь /destinations.")
            return
        rows = [[button(chat["title"][:54], f'select:{tag}:{chat["id"]}')] for chat in targets]
        if len(targets) > 1:
            rows.append([button("Отправить везде", f"select:{tag}:all")])
        await self.tell("Куда отправить эту версию?", rows)

    async def select(self, draft, destination):
        targets = [chat for chat in self.pending_targets(draft["night"])
                   if destination == "all" or str(chat["id"]) == destination]
        if not targets:
            await self.tell("Этот получатель больше недоступен.")
            return
        nonce = self.store.confirm(draft, [chat["id"] for chat in targets], int(time.time()))
        names = "\n".join(f'• {chat["title"]}' for chat in targets)
        await self.tell(f'Выпуск {draft["night"]} · версия {draft["version"]}\nПолучатели:\n{names}',
                        [[button("Подтвердить отправку", "send:" + nonce), button("Отмена", "cancel:" + nonce)]])

    async def deliver(self, nonce):
        plan = self.store.consume_confirmation(nonce, int(time.time()))
        if not plan:
            await self.tell("Подтверждение уже использовано или истекло.")
            return
        key = plan["night"]
        if not draft_is_open(key, moment()):
            await self.tell("Время отправки этого выпуска истекло.")
            return
        day, _, supplement = key.partition("~")
        parent = self.store.draft(day)
        try:
            current = self.store.draft(key)
            if supplement:
                original = await self.followup_post(parent, requested=int(supplement)) if parent else None
                if not original:
                    await self.tell("Оригинал дополнения больше не найден. Отправка отменена.")
                    return
                if current and self.store.frozen(key) and original[2] != current["fingerprint"]:
                    await self.tell("Источник изменил уже отправленное дополнение. Повторной отправки нет.")
                    return
                current = await self.refresh_followup(parent, original)
            elif current and self.store.frozen(key):
                original = await self.source_post(date.fromisoformat(day))
                if not original or original[2] != current["fingerprint"]:
                    await self.tell("Оригинал изменился после первой отправки. Дополнительная отправка отменена.")
                    return
            else:
                current = await self.refresh(date.fromisoformat(day))
        except Exception as error:
            LOG.warning("Проверка перед отправкой: %s", type(error).__name__)
            await self.tell("Не удалось сверить оригинал прогноза. Отправка отменена, открой /summary и попробуй снова.")
            return
        if not draft_is_open(key, moment()):
            await self.tell("Время отправки этого выпуска истекло.")
            return
        if not current or current["state"] != "ready" or current["version"] != plan["version"]:
            await self.tell("Черновик изменился. Подтверди актуальную версию.")
            if current and current["state"] == "ready":
                await self.preview(current)
            return
        names = {chat["id"]: chat["title"] for chat in self.pending_targets(plan["night"])}
        parent_messages = self.store.published_messages(day) if supplement else {}
        body = publication_html(current["body"])
        outcomes = []
        for dest in json.loads(plan["destinations"]):
            if dest not in names or not self.store.begin_delivery(plan["night"], plan["version"], dest):
                outcomes.append("Пропущен получатель, который уже получил выпуск или больше не одобрен.")
                continue
            try:
                reply = {"reply_to": parent_messages[dest]} if supplement else {}
                result = await self.telegram.send(dest, body, markup_html=True, **reply)
            except APIError as error:
                rejected = error.code is not None and 400 <= error.code < 500
                self.store.finish_delivery(plan["night"], dest, "rejected" if rejected else "unknown")
                description = "Telegram отклонил отправку, можно повторить" if rejected else "Доставка не подтверждена. Проверь чат вручную"
                outcomes.append(f"{names[dest]} — {description}.")
            else:
                self.store.finish_delivery(plan["night"], dest, "sent", result["message_id"])
                outcomes.append(f"{names[dest]} — опубликовано.")
        await self.tell("\n".join(outcomes), [[button("Проверить дополнение", "scan")]])

    async def callback(self, callback):
        message = callback.get("message") or {}
        if callback.get("from", {}).get("id") != self.config.owner or message.get("chat", {}).get("id") != self.config.owner:
            await self.telegram.call("answerCallbackQuery", callback_query_id=callback["id"], text="Нет доступа.")
            return
        try:
            await self.telegram.call("answerCallbackQuery", callback_query_id=callback["id"])
        except APIError:
            pass
        action, _, value = callback.get("data", "").partition(":")
        if action in EVENING_COMMANDS.values():
            await self.navigate(action)
            return
        if action in {"approve", "revoke"} and re.fullmatch(r"-\d+", value):
            if action == "approve" and not self.store.approve(int(value), self.config.test_mode):
                await self.tell("Получатель недоступен. В тестовом режиме разрешён один групповой чат.")
            elif action == "revoke":
                self.store.revoke(int(value))
            await self.list_destinations()
            return
        if action == "send":
            await self.deliver(value)
            return
        if action == "cancel":
            self.store.consume_confirmation(value, int(time.time()))
            await self.tell("Отправка отменена.")
            return
        if action not in {"redo", "edit", "skip", "dest", "select"} or ":" not in value:
            return
        tag, _, destination = value.rpartition(":") if action == "select" else (value, "", "")
        draft = self.store.usable_draft(tag)
        if not draft or not draft_is_open(draft["night"], moment()):
            await self.tell("Эта версия устарела. Открой /summary.")
            return
        night = draft["night"]
        if action == "dest":
            await self.choose_targets(draft)
        elif action == "select":
            await self.select(draft, destination)
        elif self.store.frozen(night):
            await self.tell("Доставка уже началась. Можно отправить эту же версию другим получателям.")
        elif action == "skip":
            self.store.edit(night, draft["body"], draft["style"], "skipped")
            await self.tell("Выпуск на эту ночь пропущен.")
        elif action == "edit":
            prompt = await self.tell("Ответь на это сообщение исправленным текстом сводки.")
            self.edit_target = (tag, prompt["message_id"])
        else:
            facts = json.loads(draft["facts"])
            style = await asyncio.to_thread(pick_style, self.config, facts, draft["style"])
            body = format_body(facts, draft["stamp"], style, followup="~" in night)
            await self.preview(self.store.edit(night, body, style))

    async def message(self, message):
        if (message.get("from", {}).get("id") != self.config.owner
                or message.get("chat", {}).get("id") != self.config.owner):
            return
        text = message.get("text", "").strip()
        command = message_command(message)
        action = "menu" if command == "/start" else EVENING_COMMANDS.get(command)
        if action:
            await self.navigate(action)
        elif self.is_edit_reply(message):
            tag, _ = self.edit_target
            draft = self.store.usable_draft(tag)
            if not draft or self.store.frozen(draft["night"]) or not draft_is_open(draft["night"], moment()):
                self.edit_target = None
                await self.tell("Черновик устарел. Открой /summary.")
                return
            try:
                render(text)
            except ValueError as error:
                await self.tell(str(error))
                return
            self.edit_target = None
            await self.preview(self.store.edit(draft["night"], text, draft["style"]))

    def is_edit_reply(self, message):
        reply = message.get("reply_to_message") or {}
        return self.edit_target is not None and reply.get("message_id") == self.edit_target[1]

    async def update(self, update):
        async with self.lock:
            if "callback_query" in update:
                await self.callback(update["callback_query"])
            elif "my_chat_member" in update:
                change = update["my_chat_member"]
                chat = change["chat"]
                if chat["id"] < 0 and chat["type"] in {"group", "supergroup", "channel"}:
                    available = member_can_post(chat["type"], change["new_chat_member"])
                    self.store.membership(chat["id"], chat.get("title", str(chat["id"])), chat["type"], available)
                    if available and change.get("from", {}).get("id") == self.config.owner:
                        await self.tell("Получатель появился в /destinations. Одобри его перед отправкой.")
            elif "message" in update:
                await self.message(update["message"])

    async def poll_source(self):
        while True:
            now = moment()
            try:
                async with self.lock:
                    if now.hour >= MIN_HOUR:
                        await self.refresh(now.date(), notify=True)
                    if now.hour == 0:
                        previous = now.date() - timedelta(days=1)
                        if not self.store.draft(previous.isoformat()):
                            if self.store.once("missing:" + previous.isoformat()):
                                await self.tell("За прошедший вечер черновик не создан. Проверь публикацию источника.")
            except Exception as error:
                LOG.warning("Проверка источника: %s", type(error).__name__)
            await asyncio.sleep(POLL_SECONDS)


@asynccontextmanager
async def open_evening(config, telegram):
    from pyrogram import Client

    store = Store(config.data / "state.sqlite3")
    try:
        async with Client("evening-reader", api_id=config.api_id, api_hash=config.api_hash,
                          session_string=config.session, in_memory=True, no_updates=True) as reader:
            for channel in (config.source, config.federal):
                await reader.get_chat(channel)
            yield Evening(config, store, telegram, reader)
    finally:
        store.db.close()


async def run(config):
    telegram = BotAPI(config.token)
    async with open_evening(config, telegram) as evening:
        identity = await telegram.call("getMe")
        LOG.info("Вечерний Helper запущен: @%s · %s", identity["username"], "test" if config.test_mode else "production")
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(poll_bot(telegram, evening.update))
            tasks.create_task(evening.poll_source())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        asyncio.run(run(Config.load()))
    except ValueError as error:
        LOG.error("%s", error)
        raise SystemExit(1) from None
    except Exception as error:
        LOG.error("Вечерний Helper не запущен: %s", type(error).__name__)
        raise SystemExit(1) from None
