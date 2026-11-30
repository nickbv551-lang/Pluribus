import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

from pluribus.admin_data import activity_filters, activity_page, log_activity, save_welcome, welcome_settings
from pluribus.bot import Bot, welcome_messages
from pluribus.storage import last_update, open_database
from pluribus.telegram import TelegramError, flush_outbox


INTRO_VIDEO = {"video": "intro-file", "width": 720, "height": 1280, "duration": 135}


def message(user, text=None, **fields):
    telegram_user = {"id": user, "first_name": f"Участник {user}", "username": f"user{user}"}
    body = {"chat": {"id": user, "type": "private"}, "from": telegram_user, **fields}
    if text is not None:
        body["text"] = text
    return {"message": body}


def callback(user, data):
    body = message(user)["message"]
    return {"callback_query": {"id": "callback", "from": body["from"], "message": body, "data": data}}


class BotTest(unittest.TestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.bot = Bot(self.db, "PluribusTestBot")
        self.update_id = 0

    def update(self, data):
        self.update_id += 1
        update = {"update_id": self.update_id, **data}
        self.bot.process_update(update)
        return update

    def outbox(self, chat_id):
        messages = []
        for row in self.db.execute("SELECT * FROM outbox ORDER BY id"):
            payload = json.loads(row["payload"])
            if payload["chat_id"] == chat_id:
                messages.append((row["method"], payload))
        return messages

    def click(self, user, text):
        _, payload = self.outbox(user)[-1]
        for row in payload["reply_markup"]["inline_keyboard"]:
            for key in row:
                if key["text"] == text:
                    return self.update(callback(user, key["callback_data"]))
        self.fail(f"Button missing: {text}")

    def connect(self, recipient):
        payload = self.group_invite()
        self.update(message(recipient, f"/start {payload}"))
        self.click(recipient, "Попроситься в круг")
        self.click(1, "Добавить")
        return payload

    def assert_home_screen(self, owner=1):
        self.assertIn("Матрица намерений", self.outbox(owner)[-1][1]["text"])
        self.assertIn("Создать пинг", [key["text"] for key in self.keys(owner)])

    def test_back_and_home_from_circle_share_and_other_sections(self):
        self.bot = Bot(self.db, "TestBot", welcome_video=INTRO_VIDEO)
        self.update(message(1, "/start"))
        paths = [
            (["Мой круг", "Пригласить", "Пригласить в мой круг"], 3),
            (["Мой круг", "Пригласить", "Поделиться ботом"], 3),
            (["Мой круг", "Список"], 2),
            (["Мой круг", "Близкие", "Выбрать близких"], 3),
            (["Мой круг", "Заблокированные"], 2),
            (["Мой круг", "Заявки в мой круг"], 2),
            (["Поиск пингов", "Инф ↑ · 0"], 2),
            (["Мои пинги"], 1),
            (["Как это работает", "Мой первый пинг"], 2),
        ]
        for path, depth in paths:
            with self.subTest(path=path):
                for key in path:
                    self.click(1, key)
                before = len(self.outbox(1))
                for _ in range(depth):
                    self.assertIn("В главное меню", [key["text"] for key in self.keys(1)])
                    self.click(1, "Назад")
                self.assert_home_screen()
                self.assertTrue(all(method == "sendMessage" for method, _ in self.outbox(1)[before:]))
                for key in path:
                    self.click(1, key)
                self.click(1, "В главное меню")
                self.assert_home_screen()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM network_requests").fetchone()[0], 0)

    def test_draft_back_retains_content_until_exit_and_stale_actions_cannot_publish(self):
        self.update(message(1, "/browse"))
        self.click(1, "Вне моего круга")
        self.click(1, "Создать пинг")
        self.assertEqual([k["text"] for k in self.keys(1)][-2:], ["Назад", "В главное меню"])
        self.click(1, "B2 Отдать")
        self.update(message(1, voice={"file_id": "draft-voice"}))
        self.click(1, "Всем в боте")
        old_publish = self.keys(1)[0]["callback_data"]
        self.click(1, "Назад")
        self.click(1, "Отправить сейчас")
        self.click(1, "Назад")
        self.click(1, "Назад")
        self.assertIn("Сообщение уже добавлено", self.outbox(1)[-1][1]["text"])
        self.click(1, "Назад")
        self.click(1, "C2 Отдать")
        self.click(1, "Продолжить")
        self.assertEqual(self.db.execute("SELECT cell, content FROM drafts").fetchone()["content"], "draft-voice")
        self.click(1, "Назад")
        self.click(1, "Назад")
        self.click(1, "Назад")
        self.assertIn("✓ Вне моего круга", [k["text"] for k in self.keys(1)])
        self.click(1, "Назад")
        self.assert_home_screen()
        self.assertFalse(self.db.execute("SELECT 1 FROM drafts").fetchone())
        self.update(callback(1, old_publish))
        self.assertFalse(self.db.execute("SELECT 1 FROM pings").fetchone())
        self.update(message(1, "/menu"))
        self.assert_home_screen()
        self.click(1, "Создать пинг")
        self.click(1, "A1 Взять")
        self.click(1, "В главное меню")
        self.assert_home_screen()
        self.assertFalse(self.db.execute("SELECT 1 FROM drafts").fetchone())

    def test_back_from_media_result_restores_search_filters(self):
        self.connect(2)
        self.publish_active(1, "B2 Отдать", voice={"file_id": "my-voice"})
        self.publish_active(2, "B1 Взять", text="Готов слушать")
        self.update(message(2, "/browse"))
        self.click(2, "Подходят мне")
        self.click(2, "Инф ↑ · 1")
        result = self.keys(2)[0]["text"]
        self.click(2, result)
        self.assertEqual(self.outbox(2)[-1][0], "sendVoice")
        self.click(2, "Назад")
        self.assertEqual(self.keys(2)[0]["text"], result)
        self.click(2, "Назад")
        self.assertIn("✓ Подходят мне", [key["text"] for key in self.keys(2)])
        self.click(2, "Назад")
        self.assert_home_screen(2)

    def test_greeting_shows_three_by_three_matrix(self):
        self.update(message(2, "/start"))
        _, payload = self.outbox(2)[-1]
        self.assertEqual(payload["parse_mode"], "HTML")
        matrix = payload["text"].split("<pre>")[1].split("</pre>")[0]
        self.assertEqual([line.split() for line in matrix.splitlines()], [
            ["Взять", "Отдать", "Создать"],
            ["Ресурс", "A1", "A2", "A3"],
            ["Информация", "B1", "B2", "B3"],
            ["Состояние", "C1", "C2", "C3"],
        ])

    def test_every_distinct_start_sends_video_before_greeting(self):
        self.bot = Bot(self.db, "PluribusTestBot", welcome_video=INTRO_VIDEO)
        update = self.update(message(2, "/start"))
        self.bot.process_update(update)
        self.bot = Bot(self.db, "PluribusTestBot", welcome_video=INTRO_VIDEO)
        self.update(message(2, "/start"))
        video, greeting, second_video, second_greeting = self.outbox(2)
        self.assertEqual(video, second_video)
        self.assertEqual(video, ("sendVideo", {"chat_id": 2, "supports_streaming": True, **INTRO_VIDEO}))
        self.assertEqual(greeting, second_greeting)
        self.assertIn("Матрица намерений", greeting[1]["text"])

    def test_returning_user_sees_video_when_configured(self):
        self.update(message(2, "/start"))
        self.bot = Bot(self.db, "PluribusTestBot", welcome_video=INTRO_VIDEO)
        self.update(message(2, "/start"))
        self.assertEqual([method for method, _ in self.outbox(2)], ["sendMessage", "sendVideo", "sendMessage"])

    def test_invited_new_member_gets_video_greeting_and_invitation(self):
        self.bot = Bot(self.db, "PluribusTestBot", welcome_video=INTRO_VIDEO)
        self.connect(2)
        video, greeting, invitation, submitted, joined = self.outbox(2)
        self.assertEqual(video[0], "sendVideo")
        self.assertIn("Матрица намерений", greeting[1]["text"])
        self.assertIn("приглашает тебя", invitation[1]["text"])
        self.assertIn("в вашем круге", joined[1]["text"])

    def test_returning_user_gets_video_then_greeting_then_group_invitation(self):
        self.bot = Bot(self.db, "TestBot", welcome_video=INTRO_VIDEO)
        self.update(message(2, "/start"))
        invite = self.group_invite()
        self.update(message(2, f"/start {invite}"))
        video, greeting, invitation = self.outbox(2)[-3:]
        self.assertEqual(video[0], "sendVideo")
        self.assertIn("Матрица намерений", greeting[1]["text"])
        self.assertEqual(invitation[1]["reply_markup"]["inline_keyboard"][0][0]["text"], "Попроситься в круг")

    def test_saved_welcome_sends_photo_first_and_preserves_it_on_text_edit(self):
        with self.db:
            save_welcome(self.db, "Привет!", "photo-file")
            save_welcome(self.db, "Привет <друг>", None)
        self.update(message(2, "/start"))
        photo, welcome = self.outbox(2)
        self.assertEqual(photo, ("sendPhoto", {"chat_id": 2, "photo": "photo-file"}))
        self.assertIn("Привет &lt;друг&gt;", welcome[1]["text"])
        self.assertIn("Матрица намерений", welcome[1]["text"])
        with self.db:
            preview = list(welcome_messages(1, {"text": "Черновик", "photo": ""}))
            self.assertEqual([method for method, _ in preview], ["sendMessage"])
            self.assertIn("Черновик", preview[0][1]["text"])
            self.assertEqual(welcome_settings(self.db), {"text": "Привет <друг>", "photo": "photo-file"})
            save_welcome(self.db, "Привет!", "")
        self.update(message(3, "/start"))
        self.assertEqual([method for method, _ in self.outbox(3)], ["sendMessage"])

    def test_activity_filters_counts_and_pagination(self):
        self.connect(2)
        self.connect(3)
        self.create_ping(text="Текст пинга")
        self.click(2, "Посмотреть")
        self.click(2, "Принять")
        self.click(3, "Отказаться")
        page = activity_page(self.db, activity_filters("cell=B1"))
        self.assertEqual([event["action"] for event in page["events"]], ["declined", "accepted", "viewed", "sent"])
        self.assertEqual(page["cells"], [{"cell": "B1", "count": 1}])
        self.assertEqual(page["authors"][0]["id"], 1)
        self.assertEqual(page["events"][0]["author_name"], "Участник 1")
        self.assertEqual(page["events"][0]["kind"], "text")
        self.assertNotIn("Текст пинга", json.dumps(page, ensure_ascii=False))
        selected = activity_page(self.db, activity_filters("user=%40user2&cell=B1"))
        self.assertEqual([event["action"] for event in selected["events"]], ["accepted", "viewed"])
        self.assertEqual(selected["cells"], [])
        self.assertEqual(activity_page(self.db, activity_filters("start=9999999999999"))["events"], [])
        with self.db:
            for _ in range(55):
                log_activity(self.db, 2, "start")
        newest = activity_page(self.db, activity_filters(""))
        tail = activity_page(self.db, activity_filters(f"before={newest['next']}"))
        self.assertEqual(len(newest["events"]), 50)
        self.assertEqual(len(tail["events"]), 13)
        self.assertLess(tail["events"][0]["id"], newest["events"][-1]["id"])

    def create_ping(self, recipient=None, cell="B1 Взять", **content):
        self.update(message(1, "/ping"))
        _, matrix = self.outbox(1)[-1]
        self.assertEqual([len(row) for row in matrix["reply_markup"]["inline_keyboard"]], [3, 3, 3, 2])
        self.click(1, cell)
        self.update(message(1, **content))
        self.click(1, "Отправить сейчас")
        if recipient:
            return self.click(1, f"Участник {recipient} (@user{recipient})")
        count = self.db.execute("SELECT COUNT(*) FROM contacts WHERE user_id = 1").fetchone()[0]
        return self.click(1, f"Отправить в мой круг ({count})")

    def test_text_ping_is_hidden_until_opened_by_recipient(self):
        self.connect(2)
        self.connect(3)
        update = self.create_ping(recipient=2, text="Ищу мотомастерскую")
        self.bot.process_update(update)
        method, ping = self.outbox(2)[-1]
        self.assertEqual(method, "sendMessage")
        self.assertIn("B1 · Взять информацию", ping["text"])
        self.assertNotIn("Ищу мотомастерскую", ping["text"])
        self.assertEqual(
            [key["text"] for key in ping["reply_markup"]["inline_keyboard"][0]],
            ["Посмотреть", "Отказаться"],
        )
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM pings").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0], 1)

        unrelated_count = len(self.outbox(3))
        self.update(callback(3, "view:1"))
        self.assertEqual(len(self.outbox(3)), unrelated_count)
        self.update(callback(2, "accept:1"))
        self.assertEqual(self.db.execute("SELECT status FROM deliveries").fetchone()[0], "pending")
        self.update(callback(2, "view:1"))
        content = self.outbox(2)[-1][1]
        self.assertIn("Ищу мотомастерскую", content["text"])
        self.assertEqual(
            [key["text"] for key in content["reply_markup"]["inline_keyboard"][0]],
            ["Принять", "Отказаться"],
        )
        self.click(2, "Принять")
        links = [self.outbox(user)[-1][1]["reply_markup"]["inline_keyboard"][0][0]["url"] for user in (1, 2)]
        self.assertEqual(links, ["https://t.me/user2", "https://t.me/user1"])

        sender_count = len(self.outbox(1))
        self.update(callback(2, "decline:1"))
        self.assertEqual(len(self.outbox(1)), sender_count)
        self.assertEqual(self.db.execute("SELECT status FROM deliveries").fetchone()[0], "accepted")

    def test_legacy_ping_can_still_request_details(self):
        self.connect(2)
        self.create_ping(recipient=2, text="Ищу мотомастерскую")
        with self.db:
            self.db.execute("DELETE FROM delivery_previews WHERE ping_id = 1 AND recipient = 2")
        self.update(callback(2, "details:1"))
        self.click(1, "Ответить")
        self.update(message(1, "Предпочтительно рядом с Банг-Тао"))
        self.assertIn("Банг-Тао", self.outbox(2)[-1][1]["text"])
        self.click(2, "Принять")
        self.assertEqual(self.db.execute("SELECT status FROM deliveries").fetchone()[0], "accepted")

    def test_network_voice_and_independent_responses(self):
        self.connect(2)
        self.connect(3)
        self.create_ping(cell="A2 Отдать", voice={"file_id": "voice-file"}, caption="Описание")
        for user in (2, 3):
            method, payload = self.outbox(user)[-1]
            self.assertEqual(method, "sendMessage")
            self.assertIn("A2 · Отдать ресурс", payload["text"])
            self.assertNotIn("Описание", payload["text"])
        sender_count = len(self.outbox(1))
        self.click(2, "Отказаться")
        self.assertEqual(len(self.outbox(1)), sender_count)
        self.assertEqual(self.outbox(2)[-1][1]["text"], "Пинг отклонён.")
        self.update(callback(2, "view:1"))
        self.assertFalse(any(method == "sendVoice" for method, _ in self.outbox(2)))
        self.click(3, "Посмотреть")
        method, payload = self.outbox(3)[-1]
        self.assertEqual(method, "sendVoice")
        self.assertEqual(payload["voice"], "voice-file")
        self.assertIn("Описание", payload["caption"])
        self.click(3, "Принять")
        self.assertEqual(len(self.outbox(1)), sender_count + 1)
        states = self.db.execute("SELECT status FROM deliveries ORDER BY recipient").fetchall()
        self.assertEqual([row["status"] for row in states], ["declined", "accepted"])

    def test_video_keeps_full_caption(self):
        self.connect(2)
        caption = "x" * 1024
        self.create_ping(recipient=2, cell="C3 Создать", video={"file_id": "video-file"}, caption=caption)
        self.assertEqual(self.outbox(2)[-1][0], "sendMessage")
        self.click(2, "Посмотреть")
        heading, video = self.outbox(2)[-2:]
        self.assertIn("C3 · Создать состояние", heading[1]["text"])
        self.assertEqual(video[0], "sendVideo")
        self.assertEqual(video[1]["video"], "video-file")
        self.assertEqual(video[1]["caption"], caption)
        self.update(callback(2, "view:1"))
        self.assertEqual(sum(method == "sendVideo" for method, _ in self.outbox(2)), 1)

    def test_draft_survives_connecting(self):
        self.update(message(1, "/ping"))
        self.click(1, "C2 Отдать")
        self.update(message(1, "Помогу настроиться на выступление"))
        self.click(1, "Отправить сейчас")
        audience = self.outbox(1)[-1][1]
        refresh = audience["reply_markup"]["inline_keyboard"][1][0]["callback_data"]
        self.connect(2)
        self.update(callback(1, refresh))
        self.click(1, "Участник 2 (@user2)")
        self.click(2, "Посмотреть")
        self.assertIn("настроиться", self.outbox(2)[-1][1]["text"])

    def group_invite(self):
        self.update(message(1, "/network"))
        self.click(1, "Пригласить")
        self.click(1, "Пригласить в мой круг")
        invitation = self.outbox(1)[-2][1]
        return invitation["reply_markup"]["inline_keyboard"][0][0]["url"].split("?start=")[1]

    def test_share_video_to_channel_and_personal_circle(self):
        from pluribus.sharing import INVITE, POST, share_controls

        page = "https://example.test/share/"
        self.bot = Bot(self.db, "TestBot", welcome_video=INTRO_VIDEO, share_page=page)
        self.update(message(1, "/circle"))
        self.click(1, "Пригласить")
        self.click(1, "Поделиться ботом")
        for personal, caption, cta in ((False, POST, "Открыть бота"), (True, INVITE, "Попроситься в круг")):
            if personal:
                self.update(message(1, "/circle"))
                self.click(1, "Пригласить")
                self.click(1, "Пригласить в мой круг")
            (video_method, video), (prepare_method, task) = self.outbox(1)[-2:]
            self.assertEqual((video_method, prepare_method), ("sendVideo", "prepareShare"))
            self.assertEqual(video["video"], INTRO_VIDEO["video"])
            result = task["result"]
            self.assertEqual(result["video_file_id"], video["video"])
            self.assertEqual(result["caption"], video["caption"])
            self.assertEqual(result["reply_markup"], video["reply_markup"])
            ((link,),) = result["reply_markup"]["inline_keyboard"]
            self.assertEqual(link["text"], cta)
            self.assertEqual(result["caption"], caption + "\n\n" + link["url"])
            if personal:
                self.assertTrue(link["url"].startswith("https://t.me/TestBot?start=group_"))
            else:
                self.assertEqual(link["url"], "https://t.me/TestBot")
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM group_invites").fetchone()[0], 0)
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM network_requests").fetchone()[0], 0)
            controls = share_controls(1, task["controls"], page, {"id": "A+B", "expiration_date": 100})
            self.assertEqual(controls["reply_markup"]["inline_keyboard"][0][0]["web_app"]["url"],
                             page + "?id=A%2BB&until=100")

    def test_group_invite_approval_revocation_and_replayed_buttons(self):
        invite = self.group_invite()
        self.assertEqual(invite, self.group_invite())
        revoke = next(k["callback_data"] for k in self.keys(1) if k["text"] == "Закрыть ссылку")
        for user in (2, 3, 4):
            self.update(message(user, f"/start {invite}"))
        self.click(2, "Попроситься в круг")
        approve = self.keys(1)[0]["callback_data"]
        before = len(self.outbox(1))
        self.update(callback(2, "net:ask:" + invite[6:]))
        self.assertEqual(len(self.outbox(1)), before)
        self.click(3, "Попроситься в круг")
        self.update(callback(3, approve))
        self.update(callback(2, revoke))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM contacts").fetchone()[0], 0)
        self.update(callback(1, revoke))
        self.click(4, "Попроситься в круг")
        self.assertIn("закрыта", self.outbox(4)[-1][1]["text"])
        self.assertNotEqual(invite, self.group_invite())
        self.update(callback(1, revoke))
        self.update(message(1, "/network"))
        self.click(1, "Заявки в мой круг")
        self.click(1, "Участник 3 (@user3)")
        before = len(self.outbox(3))
        self.click(1, "Пропустить")
        self.assertEqual(len(self.outbox(3)), before)
        self.update(callback(1, approve))
        self.assertIn("в вашем круге", self.outbox(2)[-1][1]["text"])
        before = len(self.outbox(2))
        self.update(callback(1, approve))
        self.assertEqual(len(self.outbox(2)), before)
        contacts = self.db.execute("SELECT * FROM contacts ORDER BY user_id").fetchall()
        self.assertEqual([tuple(row) for row in contacts], [(1, 2), (2, 1)])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM group_invites").fetchone()[0], 1)

    def test_duplicate_approval_of_group_request_is_harmless(self):
        invite = self.group_invite()
        self.update(message(2, f"/start {invite}"))
        self.click(2, "Попроситься в круг")
        approve = self.keys(1)[0]["callback_data"]
        self.update(callback(1, approve))
        before = len(self.outbox(2))
        self.update(callback(1, approve))
        self.assertEqual(len(self.outbox(2)), before)
        self.update(message(2, f"/start {invite}"))
        self.assertIn("уже в твоём круге", self.outbox(2)[-1][1]["text"])

    def test_private_stars_combine_with_intention_filter(self):
        self.connect(2)
        self.connect(3)
        self.update(message(1, "/network"))
        self.click(1, "Близкие")
        self.click(1, "Выбрать близких")
        before = len(self.outbox(2))
        self.click(1, "Участник 2 (@user2)")
        self.assertIn("⭐ Участник 2 (@user2)", [k["text"] for k in self.keys(1)])
        self.assertEqual(len(self.outbox(2)), before)
        self.update(message(2, "/network"))
        self.click(2, "Близкие")
        self.click(2, "Выбрать близких")
        self.assertEqual(self.keys(2)[0]["text"], "Участник 1 (@user1)")
        self.publish_active(2, "B2 Отдать", text="Из близкого круга")
        self.publish_active(3, "B2 Отдать", text="Из всего круга")
        self.publish_active(2, "A3 Создать", text="Другая ячейка")
        self.publish_active(1, "B1 Взять", text="Послушаю")
        self.update(message(1, "/browse"))
        self.assertIn("Инф ↑ · 2", [k["text"] for k in self.keys(1)])
        self.click(1, "Близкие")
        self.assertIn("Инф ↑ · 1", [k["text"] for k in self.keys(1)])
        self.assertIn("Рес ✦ · 1", [k["text"] for k in self.keys(1)])
        self.click(1, "Подходят мне")
        self.assertIn("Рес ✦ · 0", [k["text"] for k in self.keys(1)])
        self.click(1, "Инф ↑ · 1")
        self.assertEqual(len(self.keys(1)), 3)
        self.click(1, "Посмотреть · ⭐ Участник 2 (@user2) · №1")
        self.assertIn("от ⭐ Участник 2", self.outbox(1)[-1][1]["text"])
        self.update(message(1, "/network"))
        self.click(1, "Близкие")
        self.click(1, "Выбрать близких")
        self.click(1, "⭐ Участник 2 (@user2)")
        self.update(callback(1, "browse:fit_close"))
        self.assertIn("Инф ↑ · 0", [k["text"] for k in self.keys(1)])
        self.click(1, "Мой круг")
        self.assertIn("Инф ↑ · 2", [k["text"] for k in self.keys(1)])

    def test_star_on_delivered_ping_is_recipient_specific(self):
        self.connect(2)
        self.connect(3)
        self.update(callback(2, "net:star:1:0"))
        self.update(callback(3, "net:star:2:0"))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM close_contacts").fetchone()[0], 1)
        self.create_ping(text="История")
        self.assertIn("от ⭐ Участник 1", self.outbox(2)[-1][1]["text"])
        self.assertNotIn("⭐", self.outbox(3)[-1][1]["text"])
        self.click(2, "Посмотреть")
        self.assertIn("от ⭐ Участник 1", self.outbox(2)[-1][1]["text"])

    def publish_active(self, author, cell, hours="3 часа · по умолчанию", public=False, **content):
        self.update(message(author, "/ping"))
        self.click(author, cell)
        self.update(message(author, **content))
        self.click(author, "Всем в боте" if public else "Только моему кругу")
        return self.click(author, hours)

    def test_public_discovery_consent_removal_and_block(self):
        self.publish_active(1, "B2 Отдать", public=True, text="Публичная история")
        self.publish_active(1, "B2 Отдать", text="Только для круга")
        self.publish_active(2, "B1 Взять", public=True, text="Послушаю")
        self.update(message(2, "/browse"))
        self.click(2, "Вне моего круга")
        self.click(2, "Подходят мне")
        self.click(2, "Инф ↑ · 1")
        self.click(2, "Посмотреть · Участник 1 (@user1) · №1")
        self.assertNotIn("Добавить в мой круг", [k["text"] for k in self.keys(2)])
        self.click(2, "Откликнуться")
        self.update(callback(2, "net:addmeet:1"))
        self.update(callback(3, "net:yesmeet:1"))
        self.update(callback(2, "net:yesmeet:1"))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM network_requests").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT state FROM meetings").fetchone()[0], "waiting")
        self.click(1, "Принять")
        for person in (1, 2):
            self.assertIn("Добавить в мой круг", [k["text"] for k in self.keys(person)])
        self.click(1, "Добавить в мой круг")
        self.assertFalse(self.bot.network.connected(1, 2))
        self.update(message(2, "/network"))
        self.click(2, "Заявки в мой круг")
        self.click(2, "Участник 1 (@user1)")
        self.click(2, "Добавить")
        self.assertTrue(self.bot.network.connected(1, 2))
        self.update(callback(1, "net:star:2:0"))
        self.update(callback(2, "net:star:1:0"))
        self.update(message(1, "/network"))
        self.click(1, "Список")
        self.click(1, "⭐ Участник 2 (@user2)")
        self.click(1, "Удалить из моего круга")
        self.assertTrue(self.bot.network.connected(1, 2))
        self.click(1, "Удалить из круга")
        self.assertFalse(self.bot.network.connected(1, 2))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM close_contacts").fetchone()[0], 0)
        self.update(callback(2, "net:addmeet:1"))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM network_requests WHERE status='pending'").fetchone()[0], 0)
        self.update(callback(1, "browse:all_out"))
        self.assertIn("Инф ↓ · 1", [k["text"] for k in self.keys(1)])
        self.update(callback(1, "net:card:2"))
        self.click(1, "Заблокировать")
        self.click(1, "Заблокировать")
        for user, cell in ((1, "Инф ↓ · 0"), (2, "Инф ↑ · 0")):
            self.update(callback(user, "browse:all_out"))
            self.assertIn(cell, [k["text"] for k in self.keys(user)])
        self.update(callback(2, "view:1"))
        self.assertIn("недоступен", self.outbox(2)[-1][1]["text"])
        invite = self.group_invite()
        self.update(message(2, "/start " + invite))
        self.update(callback(2, "net:ask:" + invite[6:]))
        self.assertIn("недоступно", self.outbox(2)[-1][1]["text"])
        self.update(message(1, "/network"))
        self.click(1, "Заблокированные")
        self.click(1, "Участник 2 (@user2)")
        self.click(1, "Разблокировать")
        self.assertFalse(self.bot.network.connected(1, 2))
        self.update(callback(1, "browse:all_out"))
        self.assertIn("Инф ↓ · 1", [k["text"] for k in self.keys(1)])

    def test_old_single_use_link_requires_approval_and_is_consumed_once(self):
        self.update(message(1, "/start"))
        self.db.execute("INSERT INTO invitations VALUES ('legacy', 1, 4000000000)")
        self.update(message(2, "/start join_legacy"))
        self.click(2, "Попроситься в круг")
        self.assertFalse(self.bot.network.connected(1, 2))
        self.update(callback(3, "join:legacy"))
        self.assertIn("закрыта", self.outbox(3)[-1][1]["text"])
        self.click(1, "Добавить")
        self.assertTrue(self.bot.network.connected(1, 2))

    def test_private_ping_never_available_outside_and_pending_offer_expires(self):
        self.publish_active(1, "B2 Отдать", text="Закрытый пинг")
        self.update(callback(2, "view:1"))
        self.assertIn("недоступен", self.outbox(2)[-1][1]["text"])
        self.publish_active(1, "B2 Отдать", public=True, text="Открытый пинг")
        self.update(callback(2, "view:2"))
        self.click(2, "Откликнуться")
        self.update(callback(1, "close:2"))
        self.update(callback(1, "net:yesmeet:1"))
        self.update(callback(2, "net:addmeet:1"))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM network_requests").fetchone()[0], 0)

    def keys(self, user):
        return [btn for row in self.outbox(user)[-1][1]["reply_markup"]["inline_keyboard"] for btn in row]

    def test_active_notifications_reach_visible_audience_once_with_optional_match(self):
        self.connect(2)
        for user in (3, 4, 5):
            self.update(message(user, "/start"))
        self.db.execute("INSERT INTO blocks VALUES (1, 4), (5, 1)")
        self.update(callback(2, "net:star:1:0"))
        self.publish_active(2, "B1 Взять", text="Могу послушать")
        self.publish_active(3, "A2 Отдать", public=True, text="Помогу делом")
        with self.db:
            self.db.execute("DELETE FROM outbox")
        self.publish_active(1, "B2 Отдать", text="Частный текст")
        update = self.publish_active(1, "B2 Отдать", public=True, voice={"file_id": "private-recording"})
        self.bot.process_update(update)
        self.update(callback(1, "term:4:24"))
        self.update(message(6, "/start"))
        api = Mock()
        flush_outbox(self.db, api)
        notices = [call.kwargs for call in api.call.call_args_list if
                   call.args == ("sendMessage",) and call.kwargs["text"].startswith("Новый активный пинг")]
        self.assertEqual(sorted((n["chat_id"], n["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
                                for n in notices), [(2, "view:3"), (2, "view:4"), (3, "view:4")])
        for n in notices:
            self.assertIn("B2 · Отдать информацию", n["text"])
            self.assertEqual("⭐" in n["text"], n["chat_id"] == 2)
            self.assertEqual("Подходит к твоему" in n["text"], n["chat_id"] == 2)
            self.assertNotIn("Частный текст", str(n))
            self.assertNotIn("private-recording", str(n))
        self.update(callback(3, "decline:4"))
        self.assertFalse(self.outbox(1))
        self.update(callback(3, "view:4"))
        self.assertEqual(self.outbox(3)[-1][0], "sendMessage")
        self.update(callback(2, "view:4"))
        self.assertEqual(self.outbox(2)[-1][0], "sendVoice")

    def test_stale_notifications_are_skipped_even_on_retry(self):
        self.connect(2)
        with self.db:
            self.db.execute("DELETE FROM outbox")
        self.publish_active(1, "B2 Отдать", text="Истекает")
        self.publish_active(1, "B2 Отдать", text="Закрывается")
        self.publish_active(1, "B2 Отдать", text="Уже просмотрен")
        api = Mock()
        with self.db:
            self.db.execute("DELETE FROM outbox WHERE method<>'activePingNotice'")
        api.call.side_effect = TelegramError("sendMessage", 429, 1)
        flush_outbox(self.db, api)
        self.assertIn("Новый активный пинг", api.call.call_args_list[-1].kwargs["text"])
        self.update(callback(1, "close:2"))
        self.update(callback(2, "view:3"))
        with self.db:
            self.db.execute("UPDATE active_pings SET expires_at = 1 WHERE ping_id = 1")
            self.db.execute("UPDATE outbox SET due_at=0")
        api.reset_mock()
        api.call.side_effect = None
        flush_outbox(self.db, api)
        self.assertFalse(any(call.kwargs.get("text", "").startswith("Новый активный пинг")
                             for call in api.call.call_args_list))
        self.publish_active(1, "B2 Отдать", text="Меняется круг")
        self.update(callback(2, "net:removeok:1"))
        self.assertFalse(self.db.execute("SELECT 1 FROM outbox WHERE method='activePingNotice'").fetchone())

    def test_active_discovery_from_menu_and_private_contact(self):
        self.connect(2)
        before = len(self.outbox(2))
        sent = self.publish_active(1, "B2 Отдать", voice={"file_id": "recording"}, caption="История")
        self.bot.process_update(sent)
        self.update(callback(1, sent["callback_query"]["data"]))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM active_pings").fetchone()[0], 1)
        self.assertEqual(len(self.outbox(2)), before + 1)
        self.update(message(2, "/start"))
        self.click(2, "Поиск пингов")
        self.click(2, "Инф ↑ · 1")
        self.assertNotIn("История", str(self.outbox(2)[-1]))
        author_messages = len(self.outbox(1))
        self.click(2, "Посмотреть · Участник 1 (@user1) · №1")
        method, voice = self.outbox(2)[-1]
        self.assertEqual((method, voice["voice"]), ("sendVoice", "recording"))
        self.assertEqual(len(self.outbox(1)), author_messages)
        self.click(2, "Откликнуться")
        self.assertEqual(len(self.outbox(1)), author_messages + 1)
        self.assertEqual(self.keys(1)[0]["url"], "https://t.me/user2")
        self.assertEqual(self.keys(2)[0]["url"], "https://t.me/user1")
        self.update(callback(2, "accept:1"))
        self.assertEqual(len(self.outbox(1)), author_messages + 1)
        self.update(message(2, "/browse"))
        self.assertIn("Инф ↑ · 0", [key["text"] for key in self.keys(2)])

    def test_active_filters_multiple_cells_silent_decline_and_pagination(self):
        self.connect(2)
        self.publish_active(2, "B1 Взять", text="Послушаю")
        self.publish_active(2, "C3 Создать", text="Сыграем вместе")
        self.publish_active(1, "A1 Взять", text="Помоги")
        self.publish_active(1, "C3 Создать", text="Ищу дуэт")
        for i in range(7):
            self.publish_active(1, "B2 Отдать", text=f"История {i}")
        self.update(message(2, "/browse"))
        self.assertIn("Рес ↓ · 1", [key["text"] for key in self.keys(2)])
        self.click(2, "Подходят мне")
        labels = [key["text"] for key in self.keys(2)]
        for key in ("Рес ↓ · 0", "● Инф ↓ · 0", "Инф ↑ · 7", "● Сост ✦ · 1"):
            self.assertIn(key, labels)
        self.click(2, "Инф ↑ · 7")
        self.assertEqual(len([k for k in self.keys(2) if k["callback_data"].startswith("open:")]), 6)
        self.click(2, "Ещё пинги")
        self.assertTrue(self.keys(2)[0]["callback_data"].startswith("open:5:fit:B2:"))
        author_messages = len(self.outbox(1))
        self.click(2, self.keys(2)[0]["text"])
        self.click(2, "Отказаться")
        self.assertEqual(len(self.outbox(1)), author_messages)
        self.update(message(2, "/browse"))
        self.assertIn("Инф ↑ · 6", [key["text"] for key in self.keys(2)])

    def test_mine_previews_original_content_privately(self):
        self.connect(2)
        for kind, method, caption, public in [
            ("text", "sendMessage", "", False),
            ("voice", "sendVoice", "", True),
            ("video", "sendVideo", "Репетиция\nвдвоём", False),
        ]:
            with self.subTest(kind=kind):
                text = "Моя история " * 340
                content = {"text": text} if kind == "text" else {kind: {"file_id": "media-id"}, "caption": caption}
                self.publish_active(1, "B2 Отдать", public=public, **content)
                other_messages = len(self.outbox(2))
                self.click(1, "Мои пинги")
                label = self.keys(1)[0]["text"]
                self.assertIn("B2", label)
                self.assertIn({"text": "Моя история", "voice": "🎙 Голосовое", "video": "Репетиция вдвоём"}[kind], label)
                self.click(1, label)
                last_method, payload = self.outbox(1)[-1]
                self.assertEqual(last_method, method)
                if kind == "text":
                    self.assertTrue(label.endswith("…"))
                    self.assertEqual(payload["text"], text)
                    heading = self.outbox(1)[-2][1]["text"]
                else:
                    self.assertEqual(payload[kind], "media-id")
                    heading = payload["caption"]
                    self.assertIn(caption, heading)
                self.assertIn("B2 · Отдать информацию", heading)
                self.assertIn("Всем в боте" if public else "Только моему кругу", heading)
                self.assertIn("Действует", heading)
                self.assertEqual([k["text"] for k in self.keys(1)],
                                 ["Изменить срок", "Закрыть пинг", "Назад", "В главное меню"])
                self.click(1, "Изменить срок")
                self.click(1, "Назад")
                self.assertEqual(self.outbox(1)[-1][0], method)
                self.click(1, "Назад")
                self.assertEqual(self.keys(1)[0]["text"], label)
                self.assertEqual(len(self.outbox(2)), other_messages)
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0], 0)

    def test_active_lifetime_owner_controls_and_stale_buttons(self):
        from unittest.mock import patch

        self.connect(2)
        with patch("time.time", return_value=1000):
            self.publish_active(1, "A2 Отдать", text="Секретное содержание")
            self.assertEqual(self.db.execute("SELECT expires_at FROM active_pings").fetchone()[0], 11800)
            for data in ("view:1", "manage:1", "term:1", "term:1:0", "close:1"):
                self.update(callback(3, data))
                self.assertNotIn("Секретное содержание", str(self.outbox(3)[-1]))
            self.update(callback(2, "view:1"))
            self.update(message(1, "/mine"))
            self.click(1, self.keys(1)[0]["text"])
            self.click(1, "Изменить срок")
            self.click(1, "1 час")
        with patch("time.time", return_value=4600):
            self.update(message(2, "/browse"))
            self.assertIn("Рес ↑ · 0", [key["text"] for key in self.keys(2)])
            self.update(callback(2, "accept:1"))
            self.assertIn("недоступен", self.outbox(2)[-1][1]["text"])
            self.update(callback(1, "term:1:0"))
            self.assertIn("недоступен", self.outbox(1)[-1][1]["text"])
            self.publish_active(1, "C3 Создать", "Пока не закрою", video={"file_id": "guitar"})
            self.update(callback(2, "view:2"))
            self.assertEqual(self.outbox(2)[-1][1]["video"], "guitar")
            self.update(message(1, "/mine"))
            self.click(1, self.keys(1)[0]["text"])
            self.click(1, "Изменить срок")
            self.click(1, "Сутки")
            self.assertEqual(self.db.execute("SELECT expires_at FROM active_pings WHERE ping_id=2").fetchone()[0], 91000)
            self.click(1, "Изменить срок")
            self.click(1, "Пока не закрою")
            self.click(1, "Закрыть пинг")
            self.update(callback(2, "accept:2"))
            self.assertIn("недоступен", self.outbox(2)[-1][1]["text"])

    def test_help_and_once_only_welcome_migration(self):
        from pluribus.admin_data import DEFAULT_WELCOME, migrate_welcome

        self.update(message(2, "/help"))
        sections = self.keys(2)[:-2]
        for section in sections:
            self.click(2, section["text"])
            self.assertIn(section["text"], self.outbox(2)[-1][1]["text"])
            self.click(2, "Назад")
        self.assertEqual(len(sections), 4)
        with self.db:
            self.db.execute("DELETE FROM app_migrations")
            save_welcome(self.db, "Предыдущая версия", "photo")
            migrate_welcome(self.db)
            self.assertEqual(welcome_settings(self.db), {"text": DEFAULT_WELCOME, "photo": "photo"})
            save_welcome(self.db, "Мой новый текст", None)
            migrate_welcome(self.db)
            self.assertEqual(welcome_settings(self.db)["text"], "Мой новый текст")

    def test_outbox_retries_without_overtaking_earlier_message(self):
        self.update(message(1, "/start"))
        self.update(message(1, "/network"))
        self.update(message(2, "/start"))
        api = Mock()
        api.call.side_effect = TelegramError("sendMessage", 429, 10)
        flush_outbox(self.db, api)
        flush_outbox(self.db, api)
        self.assertEqual(api.call.call_count, 1)
        api.reset_mock()
        api.call.side_effect = None
        with self.db:
            self.db.execute("UPDATE outbox SET due_at = 0")
        flush_outbox(self.db, api)
        self.assertEqual([call.kwargs["chat_id"] for call in api.call.call_args_list], [1, 1, 2])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 0)

    def test_pending_updates_and_outbox_survive_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "data" / "pluribus.db")
            with closing(open_database(path)) as db:
                update = {"update_id": 42, **message(7, "/start")}
                Bot(db, "PluribusTestBot").process_update(update)
            with closing(open_database(path)) as db:
                self.assertEqual(last_update(db), 42)
                Bot(db, "PluribusTestBot").process_update(update)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 1)
