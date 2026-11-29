import json
import unittest
from unittest.mock import patch

from pluribus.storage import open_database
from worker.admin_auth import AUTH_SCHEMA, LOGIN_TTL, SESSION_TTL, AdminAuth


def telegram_update(owner, text, *, callback=False):
    person = {"id": owner}
    message = {"chat": {"type": "private", "id": owner}, "from": person}
    if callback:
        return {"callback_query": {"from": person, "message": message, "data": text}}
    return {"message": {**message, "text": text}}


class AdminAuthTest(unittest.TestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(AUTH_SCHEMA)
        self.auth = AdminAuth(self.db, 42)

    def test_authorized_account_confirms_browser_session(self):
        browser, telegram, code = self.auth.start()
        self.assertEqual(self.auth.finish(browser), ("pending", ""))
        self.assertTrue(self.auth.telegram_update(telegram_update(42, f"/start admin_{telegram}")))
        payload = json.loads(self.db.execute("SELECT payload FROM outbox").fetchone()[0])
        self.assertIn(code, payload["text"])
        confirm = payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.assertTrue(self.auth.telegram_update(telegram_update(7, confirm, callback=True)))
        self.assertEqual(self.auth.finish(browser), ("pending", ""))
        self.assertTrue(self.auth.telegram_update(telegram_update(42, confirm, callback=True)))
        self.assertEqual(self.auth.finish(telegram), ("expired", ""))
        state, session = self.auth.finish(browser)
        self.assertEqual(state, "authenticated")
        self.assertTrue(self.auth.valid(session))
        self.assertFalse(AdminAuth(self.db, 7).valid(session))
        self.assertEqual(self.auth.finish(browser), ("expired", ""))
        self.auth.logout(session)
        self.assertFalse(self.auth.valid(session))

    def test_challenge_and_session_expire(self):
        with patch("worker.admin_auth.time.time", return_value=100):
            expired_browser, expired_telegram, _ = self.auth.start()
            browser, telegram, _ = self.auth.start()
            self.auth.telegram_update(telegram_update(42, f"admin_login:{telegram}", callback=True))
            _, session = self.auth.finish(browser)
        with patch("worker.admin_auth.time.time", return_value=100 + LOGIN_TTL):
            self.auth.telegram_update(telegram_update(42, f"admin_login:{expired_telegram}", callback=True))
            self.assertEqual(self.auth.finish(expired_browser), ("expired", ""))
            self.assertTrue(self.auth.valid(session))
        with patch("worker.admin_auth.time.time", return_value=100 + SESSION_TTL):
            self.assertFalse(self.auth.valid(session))
