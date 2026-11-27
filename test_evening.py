import base64
import io
import json
import os
import re
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta
from getpass import getpass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from evening import APIError, MSK, BotAPI, Evening, SourceEdition, moment, publication_html
from evening_gemini import API, DEFAULT_GEMINI_MODEL, DigestError, ImageAttachment, generate_digest
from evening_rules import format_digest, is_followup, night_key, render
from evening_store import Store

NIGHT = date(2026, 11, 25)
MAIN_TEXT = (
    "⚠️ Прогноз обстановки на ночь с 25 на 26 ноября\n"
    "Городская информационная служба сообщает: «Часы работы справочных пунктов публикуются на городской странице».\n"
    "Редакция советует сверить график перед поездкой."
)
FOLLOWUP_TEXT = "Доп. прогноз\nЧасы работы справочного пункта уточнены на карточке."
FIXTURES = Path(__file__).parent / "testdata" / "evening"
MAIN_JSON = {
    "nightStart": NIGHT.isoformat(),
    "petersburg": "mentioned",
    "leningrad": "absent",
    "sourceNote": "На карточке для Санкт-Петербурга указано, что справочный пункт «Берег» открыт до 22:10.",
    "quotedAuthority": "Городская информационная служба",
    "authorityQuote": "Часы работы справочных пунктов публикуются на городской странице",
    "recommendations": "Редакция советует сверить график перед поездкой.",
    "imageChecks": ["readable"],
}
FOLLOWUP_JSON = {
    **MAIN_JSON,
    "sourceNote": "На новой карточке для Санкт-Петербурга уточнили график пункта «Берег». Он будет открыт до 23:20.",
    "quotedAuthority": "",
    "authorityQuote": "",
    "recommendations": "",
}


def gemini_reply(content, images=True, status=200, finish="STOP"):
    tokens = [{"modality": "IMAGE", "tokenCount": 200}] if images else [{"modality": "TEXT", "tokenCount": 200}]
    return Mock(status_code=status, **{"json.return_value": {
        "usageMetadata": {"promptTokensDetails": tokens},
        "candidates": [{"finishReason": finish, "content": {"parts": [{"text": json.dumps(content, ensure_ascii=False)}]}}],
    }})


def image_bytes(filename):
    return (FIXTURES / filename).read_bytes()


class RulesTest(unittest.TestCase):
    def test_forecast_must_match_the_current_night(self):
        heading = "❗️⚠️ ПРОГНОЗ ОБСТАНОВКИ на ночь с 25 на 26 ноября"
        self.assertEqual(night_key(heading, date(2026, 11, 25)), "2026-11-25")
        self.assertIsNone(night_key(heading, date(2026, 11, 26)))
        self.assertIsNone(night_key("Репост: " + heading, date(2026, 11, 25)))
        self.assertEqual(night_key("Прогноз обстановки на ночь с 31 декабря на 1 января",
                                   date(2026, 12, 31)), "2026-12-31")

    def test_fact_selection_and_output(self):
        body = format_digest(MAIN_JSON, NIGHT)
        self.assertTrue(render(body).startswith("⚪ "))
        self.assertEqual(render(body).count("Прогноз предварительный."), 1)
        self.assertIn("В гражданской части нет отдельных упоминаний Ленинградской области.", body)
        self.assertNotIn("Прямые упоминания", body)
        self.assertIn("Канал приводит цитату", body)
        self.assertEqual(publication_html(body).count('href="https://t.me/RadarLO_SPB"'), 2)
        for unsafe in ("Вероятность 50%", "Ленинградская область → Псковская область",
                       "Ожидается атака", "В Санкт-Петербурге угрозы нет"):
            with self.subTest(unsafe=unsafe), self.assertRaises(ValueError):
                render(unsafe)

    def test_supplement_uses_only_new_civil_information(self):
        main = format_digest(MAIN_JSON, NIGHT)
        self.assertIsNone(format_digest(MAIN_JSON, NIGHT, (main,)))
        update = format_digest(FOLLOWUP_JSON, NIGHT, (main,))
        self.assertIn("23:20", update)
        self.assertNotIn("22:10", update)
        self.assertNotIn("отдельных упоминаний", update)

    def test_supplement_titles_do_not_accept_generic_or_stale_posts(self):
        night = date(2026, 11, 25)
        self.assertTrue(is_followup("❗ Доп. прогноз\nВышло обновление.", night))
        self.assertTrue(is_followup("Дополнение к ночному прогнозу на ночь с 25 на 26 ноября", night))
        self.assertFalse(is_followup("Дополнение к прогнозу на ночь с 24 на 25 ноября", night))
        self.assertFalse(is_followup("ПРОГНОЗ ОБСТАНОВКИ на ночь с 25 на 26 ноября", night))


class GeminiTest(unittest.TestCase):
    def setUp(self):
        self.config = SimpleNamespace(gemini_key="fake-gemini-key", model=DEFAULT_GEMINI_MODEL)
        self.main_image = ImageAttachment.from_bytes(image_bytes("main.png"))
        self.followup_image = ImageAttachment.from_bytes(image_bytes("followup.png"))

    def test_full_text_previous_edition_and_original_images_in_one_request(self):
        main = format_digest(MAIN_JSON, NIGHT)
        model_json = {**FOLLOWUP_JSON, "imageChecks": ["no_civil_text", "readable"]}
        with patch("evening_gemini.requests.post", return_value=gemini_reply(model_json)) as post:
            body = generate_digest(self.config, FOLLOWUP_TEXT, [self.main_image, self.followup_image], NIGHT, (main,))
        post.assert_called_once()
        url = post.call_args.args[0]
        self.assertTrue(url.endswith(":generateContent"))
        parts = post.call_args.kwargs["json"]["contents"][0]["parts"]
        text_part = json.loads(parts[0]["text"])
        self.assertEqual(text_part["originalTelegramText"], FOLLOWUP_TEXT)
        self.assertEqual(text_part["previousEditions"], [main])
        self.assertEqual([part["inlineData"]["mimeType"] for part in parts[1:]], ["image/png", "image/png"])
        self.assertEqual([base64.b64decode(part["inlineData"]["data"]) for part in parts[1:]],
                         [self.main_image.data, self.followup_image.data])
        self.assertIn("23:20", body)
        self.assertNotIn("22:10", body)

    def test_model_errors_cannot_create_a_template_or_unguarded_draft(self):
        cases = (
            (gemini_reply(MAIN_JSON, status=401), "HTTP 401"),
            (gemini_reply(MAIN_JSON, status=429), "HTTP 429"),
            (gemini_reply(MAIN_JSON, images=False), "обработку изображений"),
            (gemini_reply(MAIN_JSON, finish="MAX_TOKENS"), "не завершил"),
            (gemini_reply({**MAIN_JSON, "nightStart": "2026-11-24"}), "не совпала с датой"),
            (gemini_reply({**MAIN_JSON, "authorityQuote": "Ложное подтверждение"}), "не совпали с текстом"),
            (gemini_reply({**MAIN_JSON, "sourceNote": "В Санкт-Петербурге угрозы нет."}), "не прошёл проверку"),
        )
        for response, error in cases:
            with self.subTest(error=error), patch("evening_gemini.requests.post", return_value=response):
                with self.assertRaisesRegex(DigestError, error):
                    generate_digest(self.config, MAIN_TEXT, [self.main_image], NIGHT)

    def test_unreadable_image_cannot_support_a_negative_mention_claim(self):
        content = {**MAIN_JSON, "imageChecks": ["unreadable"]}
        with patch("evening_gemini.requests.post", return_value=gemini_reply(content)):
            body = generate_digest(self.config, MAIN_TEXT, [self.main_image], NIGHT)
        self.assertIn("не удалось проверить упоминания Ленинградской области", body)
        self.assertNotIn("нет отдельных упоминаний Ленинградской области", body)

    def test_large_original_is_sent_without_recompression_and_removed_afterward(self):
        upload_url = API + "/upload/v1beta/files?upload_id=synthetic"
        start = Mock(status_code=200, headers={"X-Goog-Upload-URL": upload_url})
        finished = Mock(status_code=200, **{"json.return_value": {"file": {"name": "files/synthetic"}}})
        with patch("evening_gemini.INLINE_LIMIT", 1):
            with patch("evening_gemini.requests.post", side_effect=[start, finished, gemini_reply(MAIN_JSON)]) as post:
                with patch("evening_gemini.requests.delete", return_value=Mock(status_code=200)) as delete:
                    generate_digest(self.config, MAIN_TEXT, [self.main_image], NIGHT)
        _, upload, generation = post.call_args_list
        self.assertEqual(upload.args[0], upload_url)
        self.assertEqual(upload.kwargs["data"], self.main_image.data)
        image_part = generation.kwargs["json"]["contents"][0]["parts"][1]["fileData"]
        self.assertEqual(image_part["fileUri"], API + "/v1beta/files/synthetic")
        self.assertEqual(delete.call_args.args[0], API + "/v1beta/files/synthetic")


class WorkflowTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        local = tempfile.TemporaryDirectory()
        self.addCleanup(local.cleanup)
        self.path = Path(local.name) / "state.sqlite3"
        self.store = Store(self.path)
        self.addCleanup(self.store.db.close)
        self.config = SimpleNamespace(owner=12, test_mode=True, source="preview_source",
                                      gemini_key="fake-gemini-key", model=DEFAULT_GEMINI_MODEL)
        self.telegram = AsyncMock()
        self.telegram.send.return_value = {"message_id": 456}
        self.app = Evening(self.config, self.store, self.telegram, reader=None)
        self.today = moment().date()
        self.night = self.today.isoformat()
        self.original = SourceEdition(11, moment(), MAIN_TEXT, (), "source-a")
        self.app.source_post = AsyncMock(return_value=self.original)
        self.app.build_body = AsyncMock(return_value=format_digest(MAIN_JSON, NIGHT))

    def approve(self, chat=-42):
        self.store.membership(chat, "Друзья", "supergroup", True)
        self.assertTrue(self.store.approve(chat, self.config.test_mode))

    async def test_combined_helper_routes_owner_commands_and_keeps_editor(self):
        with patch.dict("os.environ", {"BOT_TOKEN": "fake-token", "CHANNEL_ID": "@fake-channel"}):
            from main import route_combined_update

        def message(text, user=12, chat=12, **extra):
            return {"message": {"from": {"id": user}, "chat": {"id": chat}, "text": text, **extra}}

        def callback(data, user=12, chat=12):
            return {"callback_query": {"id": "query", "from": {"id": user},
                                      "message": {"chat": {"id": chat}}, "data": data}}

        forwarded = message("Пост для редактора")
        private_start = message("/start")
        selector = callback("circle_red")
        summary = message("/summary")
        edit_reply = message("Исправленный черновик", reply_to_message={"message_id": 500})
        destination = {"my_chat_member": {"chat": {"id": -42, "type": "supergroup", "title": "Друзья"},
                                          "new_chat_member": {"status": "member"}, "from": {"id": 12}}}
        approval = callback("approve:-42")
        outsiders = [message("/summary", user=99, chat=99), message("Групповое сообщение", chat=-42),
                     callback("pub_123", user=99, chat=99), callback("send:123", user=99, chat=99)]
        self.app.edit_target = ("2026-11-25:1", 500)

        with patch("main.handle_message") as editor, patch("main.handle_callback") as legacy_button:
            with patch.object(self.app, "update", wraps=self.app.update) as digest_update:
                for item in (forwarded, private_start, selector, summary, edit_reply, destination, approval, *outsiders):
                    await route_combined_update(item, 12, self.app, self.telegram)
            self.assertEqual([call.args[0] for call in editor.call_args_list],
                             [forwarded["message"], private_start["message"]])
            self.assertTrue(all(call.kwargs["evening_menu"] for call in editor.call_args_list))
            legacy_button.assert_called_once_with(selector["callback_query"])
            self.assertEqual([call.args[0] for call in digest_update.await_args_list],
                             [summary, edit_reply, destination, approval])
        self.assertEqual([chat["id"] for chat in self.store.destinations(True)], [-42])
        self.assertNotIn(-42, [call.args[0] for call in self.telegram.send.await_args_list])

    async def test_editor_start_opens_evening_menu_with_inline_buttons(self):
        with patch.dict("os.environ", {"BOT_TOKEN": "fake-token", "CHANNEL_ID": "@fake-channel"}):
            from main import route_combined_update

        async def tap(button):
            update = {"callback_query": {"id": "click", "from": {"id": 12},
                                         "message": {"chat": {"id": 12}}, "data": button["callback_data"]}}
            await route_combined_update(update, 12, self.app, self.telegram)

        start = {"message": {"from": {"id": 12}, "chat": {"id": 12}, "text": "/start"}}
        with patch("main.requests.post") as request:
            await route_combined_update(start, 12, self.app, self.telegram)
        start_button = request.call_args.kwargs["json"]["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(start_button["text"], "Вечерние сводки")

        self.app.source_post.return_value = None
        await tap(start_button)
        buttons = [row[0] for row in self.telegram.send.await_args.args[2]]
        self.assertEqual([button["text"] for button in buttons],
                         ["Основной выпуск", "Проверить дополнение", "Получатели"])
        await tap(buttons[0])
        self.assertIn("Жду сегодняшний вечерний пост", self.telegram.send.await_args.args[1])
        await tap(buttons[1])
        response = self.telegram.send.await_args.args[1]
        self.assertIn("после появления основного", response)
        self.assertNotIn("06:00", response)
        await tap(buttons[2])
        self.assertIn("списке получателей", self.telegram.send.await_args.args[1])

    async def test_trigger_creates_only_owner_preview_and_reuses_draft_after_restart(self):
        self.app.source_post.return_value = None
        self.assertIsNone(await self.app.refresh(self.today, notify=True))
        self.telegram.send.assert_not_awaited()
        self.app.source_post.return_value = self.original
        first = await self.app.refresh(self.today, notify=True)
        self.assertEqual(self.telegram.send.await_args.args[0], self.config.owner)
        restarted = Store(self.path)
        self.addCleanup(restarted.db.close)
        self.app.store = restarted
        again = await self.app.refresh(self.today, notify=True)
        self.assertEqual(first["version"], again["version"])
        self.telegram.send.assert_awaited_once()

    async def test_approval_is_required_and_repeated_confirm_cannot_duplicate(self):
        self.approve()
        draft = await self.app.refresh(self.today)
        await self.app.select(draft, "-42")
        self.assertEqual(self.telegram.send.await_args.args[0], self.config.owner)
        nonce = self.telegram.send.await_args.args[2][0][0]["callback_data"].split(":")[1]
        await self.app.callback({"id": "x", "from": {"id": 900}, "message": {"chat": {"id": 12}},
                                 "data": f"send:{nonce}"})
        await self.app.deliver(nonce)
        await self.app.deliver(nonce)
        posts = [call for call in self.telegram.send.await_args_list if call.args[0] == -42]
        self.assertEqual(len(posts), 1)
        self.assertTrue(posts[0].args[1].startswith("⚪ "))

    async def test_edit_of_source_invalidates_pending_confirmation(self):
        self.approve()
        draft = await self.app.refresh(self.today)
        await self.app.select(draft, "-42")
        nonce = self.telegram.send.await_args.args[2][0][0]["callback_data"].split(":")[1]
        self.app.source_post.return_value = replace(self.original, fingerprint="source-b")
        await self.app.deliver(nonce)
        self.assertNotIn(-42, [call.args[0] for call in self.telegram.send.await_args_list])
        self.assertEqual(self.store.draft(self.night)["version"], 2)

    async def test_test_mode_rejects_channels_and_second_group(self):
        self.approve()
        self.store.membership(-43, "Канал", "channel", True)
        self.store.membership(-44, "Другая группа", "group", True)
        self.assertFalse(self.store.approve(-43, True))
        self.assertFalse(self.store.approve(-44, True))
        self.assertEqual([row["id"] for row in self.app.pending_targets(self.night)], [-42])

    async def test_failed_batch_retries_only_explicit_rejection(self):
        self.config.test_mode = False
        for chat_id in (-41, -42, -43):
            self.approve(chat_id)

        async def fake_send(chat_id, text, rows=None, markup_html=False):
            if chat_id == -42:
                raise APIError("sendMessage", 429)
            if chat_id == -43:
                raise APIError("sendMessage")
            return {"message_id": 456}

        self.telegram.send.side_effect = fake_send
        draft = await self.app.refresh(self.today)
        await self.app.select(draft, "all")
        nonce = self.telegram.send.await_args.args[2][0][0]["callback_data"].split(":")[1]
        await self.app.deliver(nonce)
        self.assertEqual([row["id"] for row in self.app.pending_targets(self.night)], [-42])
        self.assertTrue(self.store.frozen(self.night))

    async def test_separate_database_connections_cannot_reserve_same_delivery(self):
        self.approve()
        draft = await self.app.refresh(self.today)
        other = Store(self.path)
        self.addCleanup(other.db.close)
        self.assertTrue(self.store.begin_delivery(self.night, draft["version"], -42))
        self.assertFalse(other.begin_delivery(self.night, draft["version"], -42))
        self.store.finish_delivery(self.night, -42, "rejected")
        self.assertTrue(other.begin_delivery(self.night, draft["version"], -42))
        self.assertFalse(self.store.begin_delivery(self.night, draft["version"], -42))

    async def test_supplement_after_midnight_requires_parent_and_approval(self):
        base_time = datetime(2026, 11, 25, 21, 17, tzinfo=MSK)
        update_time = datetime(2026, 11, 26, 0, 17, tzinfo=MSK)
        self.approve()
        main = self.store.put_draft("2026-11-25", 1019, "first", "21:17", "Основной обзор")
        followup = SimpleNamespace(date=update_time, id=1020, caption=None, photo=None,
                                   text=FOLLOWUP_TEXT)
        other = SimpleNamespace(date=update_time + timedelta(minutes=1), id=1021, caption=None, photo=None,
                                 text="Дополнение к основному прогнозу\nУточнено время работы городского справочного пункта.")
        duplicate = SimpleNamespace(date=update_time + timedelta(minutes=2), id=1022, caption=None, photo=None,
                                    text="Уточнение прогноза\nПовтор гражданской информации.")
        expired = SimpleNamespace(date=update_time.replace(hour=6, minute=0), id=1023, caption=None, photo=None,
                                  text="Доп. прогноз\nМатериал после окончания окна.")
        older = SimpleNamespace(date=base_time, id=1019)

        async def history(channel):
            self.assertEqual(channel, self.config.source)
            for message in (expired, duplicate, other, followup, older):
                yield message

        async def tap(data):
            await self.app.update({"callback_query": {
                "id": "ok", "from": {"id": 12}, "message": {"chat": {"id": 12}}, "data": data,
            }})

        self.app.reader = SimpleNamespace(get_chat_history=history, get_messages=AsyncMock(return_value=followup))
        first_body = "Дополнение к сводке\nНа карточке указано время работы до 23:20."
        second_body = "Дополнение к сводке\nКанал сообщает, что справочная открыта и после полуночи."
        self.app.build_body.side_effect = [first_body, second_body, None]
        with patch("evening.moment", return_value=update_time + timedelta(minutes=3)):
            await self.app.update({"message": {"from": {"id": 12}, "chat": {"id": 12}, "text": "/update"}})
            key = "2026-11-25~1020"
            extra = self.store.draft(key)
            self.assertEqual(first_body, extra["body"])
            self.assertEqual(second_body, self.store.draft("2026-11-25~1021")["body"])
            self.assertEqual("no_change", self.store.draft("2026-11-25~1022")["state"])
            self.assertIsNone(self.store.draft("2026-11-25~1023"))
            self.assertEqual([call.args[0].id for call in self.app.build_body.await_args_list], [1020, 1021, 1022])
            self.assertEqual([call.args[2] for call in self.app.build_body.await_args_list],
                             [("Основной обзор",), ("Основной обзор", first_body), ("Основной обзор", first_body, second_body)])
            await self.app.check_followup(notify=True)
            self.assertEqual(self.app.build_body.await_count, 3)
            self.assertEqual(self.app.pending_targets(key), [])
            self.assertTrue(self.store.begin_delivery(main["night"], main["version"], -42))
            self.store.finish_delivery(main["night"], -42, "sent", 700)
            await self.app.select(extra, "-42")
            confirm = self.telegram.send.await_args.args[2][0][0]["callback_data"]
            self.assertNotIn(-42, [call.args[0] for call in self.telegram.send.await_args_list])
            await tap(confirm)
            await tap(confirm)
        posts = [call for call in self.telegram.send.await_args_list if call.args[0] == -42]
        self.assertEqual(len(posts), 1)
        self.assertTrue(posts[0].args[1].startswith("⚪ Дополнение"))
        self.assertEqual(posts[0].kwargs["reply_to"], 700)

    async def test_raw_telegram_updates_drive_full_admin_flow(self):
        at = datetime(2026, 11, 25, 21, 17, tzinfo=MSK)
        photo = SimpleNamespace(file_unique_id="example-photo")
        forecast = SimpleNamespace(
            date=at, id=1019, caption=MAIN_TEXT, text=None, photo=photo, media_group_id="synthetic-album",
        )
        second_photo = SimpleNamespace(
            date=at, id=1020, caption=None, text=None, photo=SimpleNamespace(file_unique_id="second-photo"),
            media_group_id="synthetic-album",
        )

        async def history(channel):
            self.assertEqual(channel, self.config.source)
            yield second_photo
            yield forecast

        calls = []
        generation_calls = []

        def mock_http(url, json, **_):
            if url.startswith(API):
                generation_calls.append(json)
                return gemini_reply({**MAIN_JSON, "imageChecks": ["readable", "readable"]})
            result = Mock()
            calls.append((url.rsplit("/", 1)[-1], json))
            result.json.return_value = {"ok": True, "result": {"message_id": len(calls)}}
            return result

        main_bytes = image_bytes("main.png")

        def downloaded_image(message, **_):
            stream = io.BytesIO()
            stream.write(main_bytes)
            return stream

        reader = SimpleNamespace(
            get_chat_history=history,
            get_media_group=AsyncMock(return_value=[second_photo, forecast]),
            download_media=AsyncMock(side_effect=downloaded_image),
        )
        app = Evening(self.config, self.store, BotAPI("fake-token"), reader)

        async def callback(data):
            await app.update({"callback_query": {"id": "ok", "from": {"id": 12},
                                                  "message": {"chat": {"id": 12}}, "data": data}})

        with patch("evening.moment", return_value=at), patch("evening.requests.post", side_effect=mock_http):
            await app.update({"my_chat_member": {"chat": {"id": -42, "type": "supergroup", "title": "Друзья"},
                                                 "new_chat_member": {"status": "member"}, "from": {"id": 12}}})
            await callback("approve:-42")
            await app.update({"message": {"from": {"id": 12}, "chat": {"id": 12}, "text": "/summary"}})
            preview = calls[-1][1]
            self.assertIn("справочный пункт «Берег» открыт до 22:10", preview["text"])
            self.assertIn("/1019", preview["text"])
            await callback(preview["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
            await callback(calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
            nonce = calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            self.assertFalse(any(m == "sendMessage" and p["chat_id"] == -42 for m, p in calls))
            await callback(nonce)
            await callback(nonce)

        sent = [p for m, p in calls if m == "sendMessage" and p["chat_id"] == -42]
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(generation_calls), 1)
        self.assertEqual([call.args[0].id for call in reader.download_media.await_args_list], [1019, 1020])
        self.assertTrue(all(call.kwargs["in_memory"] for call in reader.download_media.await_args_list))
        self.assertTrue(sent[0]["text"].startswith("⚪ "))
        self.assertNotIn("/1019", sent[0]["text"])
        self.assertEqual(sent[0]["parse_mode"], "HTML")

    async def test_generation_failure_leaves_no_publishable_draft(self):
        self.app.build_body.side_effect = DigestError("HTTP 429.")
        with self.assertRaises(DigestError):
            await self.app.refresh(self.today, notify=True)
        self.assertIsNone(self.store.draft(self.night))
        self.assertIn("HTTP 429", self.telegram.send.await_args.args[1])
        self.assertIsNone(await self.app.refresh(self.today, notify=True))
        self.app.build_body.assert_awaited_once()

    async def test_rephrase_uses_same_original_and_advances_draft_version(self):
        original = await self.app.refresh(self.today)
        replacement = "Вечерняя сводка\nНа карточке уточнён график городской справочной."
        self.app.build_body.return_value = replacement
        await self.app.rewrite(original)
        revised = self.store.draft(self.night)
        self.assertEqual(revised["body"], replacement)
        self.assertEqual(revised["version"], original["version"] + 1)
        self.assertEqual(self.app.build_body.await_args.args[0], self.original)
        self.assertEqual(self.app.build_body.await_args.kwargs["revision"], original["body"])


def show_examples(live=False):
    key = "mock"
    if live:
        key = os.getenv("GEMINI_API_KEY") or getpass("GEMINI_API_KEY: ")
        if not key:
            raise SystemExit("Для живой проверки нужен GEMINI_API_KEY.")
    config = SimpleNamespace(gemini_key=key, model=DEFAULT_GEMINI_MODEL)
    original_image = ImageAttachment.from_bytes(image_bytes("main.png"))
    update_image = ImageAttachment.from_bytes(image_bytes("followup.png"))

    def build():
        main = generate_digest(config, MAIN_TEXT, [original_image], NIGHT)
        followup = generate_digest(config, FOLLOWUP_TEXT, [update_image], NIGHT, (main,))
        return main, followup

    try:
        if live:
            main, followup = build()
        else:
            with patch("evening_gemini.requests.post", side_effect=[gemini_reply(MAIN_JSON), gemini_reply(FOLLOWUP_JSON)]):
                main, followup = build()
    except DigestError as error:
        raise SystemExit(str(error)) from None
    main_sample = render(main)
    followup_sample = render(followup) if followup else ""
    label = "Синтетические публикации. " + ("Живой ответ Gemini." if live else "Подставленные ответы Gemini.")
    report = "\n\n".join([label, main_sample, followup_sample]).strip()
    print(report)
    if not re.search(r"\b22[.:]10\b", main_sample) or not re.search(r"\b23[.:]20\b", followup_sample):
        raise SystemExit("Пример не прошёл проверку сведений, которые есть только на карточках.")
    if re.search(r"\b22[.:]10\b", followup_sample):
        raise SystemExit("Пример не прошёл проверку сведений, которые есть только на карточках.")
    if live:
        result = Path(__file__).parent / ".evening" / "gemini-live-examples.txt"
        result.parent.mkdir(exist_ok=True)
        result.write_text(report + "\n", encoding="utf-8")
        print(f"Проверка завершена. Только синтетические выпуски сохранены в {result.name}.")


if __name__ == "__main__":
    if sys.argv[1:] in (["--examples"], ["--live-gemini"]):
        show_examples(live="--live-gemini" in sys.argv)
    else:
        unittest.main()
