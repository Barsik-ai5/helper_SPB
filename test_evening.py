import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from evening import APIError, MSK, BotAPI, Evening, moment, publication_html
from evening_rules import format_body, is_followup, night_key, read_notice, render
from evening_store import Store


class RulesTest(unittest.TestCase):
    def test_forecast_must_match_the_current_night(self):
        heading = "❗️⚠️ ПРОГНОЗ ОБСТАНОВКИ на ночь с 25 на 26 ноября"
        self.assertEqual(night_key(heading, date(2026, 11, 25)), "2026-11-25")
        self.assertIsNone(night_key(heading, date(2026, 11, 26)))
        self.assertIsNone(night_key("Репост: " + heading, date(2026, 11, 25)))
        self.assertEqual(night_key("Прогноз обстановки на ночь с 31 декабря на 1 января",
                                   date(2026, 12, 31)), "2026-12-31")

    def test_fact_selection_and_output(self):
        self.assertEqual(read_notice("Ленинградская область: отбой опасности по БПЛА"),
                         ("Ленинградская область", "сообщалось об отбое"))
        self.assertIsNone(read_notice("Ленинградская область: отбой не объявлен"))
        self.assertIsNone(read_notice("Ленинградская область → Псковская область"))
        self.assertIsNone(read_notice("В Ленинградской области сбито 275 БПЛА"))
        body = format_body({"Ленинградская область": "сообщалось об отбое"}, "21:17", 0)
        self.assertTrue(render(body).startswith("⚪ "))
        self.assertEqual(publication_html(body).count('href="https://t.me/RadarLO_SPB"'), 2)
        with self.assertRaises(ValueError):
            render("Вероятность 50%")

    def test_supplement_titles_do_not_accept_generic_or_stale_posts(self):
        night = date(2026, 11, 25)
        self.assertTrue(is_followup("❗ Доп. прогноз\nВышло обновление.", night))
        self.assertTrue(is_followup("Дополнение к ночному прогнозу на ночь с 25 на 26 ноября", night))
        self.assertFalse(is_followup("Дополнение к прогнозу на ночь с 24 на 25 ноября", night))
        self.assertFalse(is_followup("ПРОГНОЗ ОБСТАНОВКИ на ночь с 25 на 26 ноября", night))


class WorkflowTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        local = tempfile.TemporaryDirectory()
        self.addCleanup(local.cleanup)
        self.path = Path(local.name) / "state.sqlite3"
        self.store = Store(self.path)
        self.addCleanup(self.store.db.close)
        self.config = SimpleNamespace(owner=12, test_mode=True, source="preview_source", federal="daily")
        self.telegram = AsyncMock()
        self.telegram.send.return_value = {"message_id": 456}
        self.app = Evening(self.config, self.store, self.telegram, reader=None)
        self.today = moment().date()
        self.night = self.today.isoformat()
        self.app.source_post = AsyncMock(return_value=(11, moment(), "source-a"))
        self.app.history_facts = AsyncMock(return_value={})
        self.addCleanup(patch.stopall)
        patch("evening.pick_style", return_value=0).start()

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
        self.app.source_post.return_value = (11, moment(), "source-a")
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
        self.app.source_post.return_value = (11, moment(), "source-b")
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
        main = self.store.put_draft("2026-11-25", 1019, "first", {}, "21:17", "Основной обзор", 0)
        followup = SimpleNamespace(date=update_time, id=1020, caption=None, photo=None,
                                   text="Доп. прогноз\nНеоперативное обновление источника.")
        other = SimpleNamespace(date=update_time + timedelta(minutes=1), id=1021, caption=None, photo=None,
                                 text="Обычный пост.")
        older = SimpleNamespace(date=base_time, id=1019)

        async def history(_):
            for message in (other, followup, older):
                yield message

        async def tap(data):
            await self.app.update({"callback_query": {
                "id": "ok", "from": {"id": 12}, "message": {"chat": {"id": 12}}, "data": data,
            }})

        self.app.reader = SimpleNamespace(get_chat_history=history, get_messages=AsyncMock(return_value=followup))
        self.app.history_facts.return_value = {"Ленинградская область": "сообщалось о предупреждении"}
        with patch("evening.moment", return_value=update_time + timedelta(minutes=2)):
            await self.app.update({"message": {"from": {"id": 12}, "chat": {"id": 12}, "text": "/update"}})
            key = "2026-11-25~1020"
            extra = self.store.draft(key)
            self.assertIn("сообщалось о предупреждении", extra["body"])
            self.app.history_facts.assert_awaited_once_with(update_time, since=base_time)
            self.assertEqual(self.app.pending_targets(key), [])
            self.assertTrue(self.store.begin_delivery(main["night"], main["version"], -42))
            self.store.finish_delivery(main["night"], -42, "sent", 700)
            scan = self.telegram.send.await_args.args[2][-1][0]["callback_data"]
            await tap(scan)
            await tap(self.telegram.send.await_args.args[2][0][0]["callback_data"])
            await tap(self.telegram.send.await_args.args[2][0][0]["callback_data"])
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
            date=at, id=1019, caption="❗️⚠️ Прогноз обстановки на ночь с 25 на 26 ноября", photo=photo,
        )
        notices = [
            SimpleNamespace(date=at + timedelta(minutes=8), caption=None,
                            text="Ленинградская область: опасность по БПЛА"),
            SimpleNamespace(date=at - timedelta(minutes=20), caption=None,
                            text="Ленинградская область: отбой опасности по БПЛА"),
        ]

        async def history(channel, **kwargs):
            if channel == "daily":
                self.assertEqual(kwargs["offset_date"], at)
            for item in (notices if channel == "daily" else [forecast]):
                yield item

        calls = []

        def bot_api(url, json, **_):
            result = Mock()
            calls.append((url.rsplit("/", 1)[-1], json))
            result.json.return_value = {"ok": True, "result": {"message_id": len(calls)}}
            return result

        app = Evening(self.config, self.store, BotAPI("fake-token"), SimpleNamespace(get_chat_history=history))

        async def callback(data):
            await app.update({"callback_query": {"id": "ok", "from": {"id": 12},
                                                  "message": {"chat": {"id": 12}}, "data": data}})

        with patch("evening.moment", return_value=at), patch("evening.requests.post", side_effect=bot_api):
            await app.update({"my_chat_member": {"chat": {"id": -42, "type": "supergroup", "title": "Друзья"},
                                                 "new_chat_member": {"status": "member"}, "from": {"id": 12}}})
            await callback("approve:-42")
            await app.update({"message": {"from": {"id": 12}, "chat": {"id": 12}, "text": "/summary"}})
            preview = calls[-1][1]
            self.assertIn("сообщалось об отбое", preview["text"])
            self.assertIn("/1019", preview["text"])
            await callback(preview["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
            await callback(calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
            nonce = calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            self.assertFalse(any(m == "sendMessage" and p["chat_id"] == -42 for m, p in calls))
            await callback(nonce)
            await callback(nonce)

        sent = [p for m, p in calls if m == "sendMessage" and p["chat_id"] == -42]
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0]["text"].startswith("⚪ "))
        self.assertNotIn("/1019", sent[0]["text"])
        self.assertEqual(sent[0]["parse_mode"], "HTML")


if __name__ == "__main__":
    unittest.main()
