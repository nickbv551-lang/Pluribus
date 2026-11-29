import logging
import os
import time
from contextlib import closing

from .bot import Bot, COMMANDS
from .storage import last_update, open_database
from .telegram import Telegram, TelegramError, flush_outbox


def run(db, api, username):
    bot = Bot(db, username)
    while True:
        flush_outbox(db, api)
        pending = db.execute("SELECT 1 FROM outbox LIMIT 1").fetchone()
        previous_id = last_update(db)
        try:
            updates = api.call(
                "getUpdates",
                offset=previous_id + 1 if previous_id is not None else 0,
                timeout=5 if pending else 20,
                allowed_updates=["message", "callback_query"],
            )
        except TelegramError as error:
            if error.code in {401, 404, 409}:
                raise
            logging.warning("%s. Повторяем запрос.", error)
            time.sleep(max(2, error.retry_after))
            continue

        for update in sorted(updates, key=lambda item: item["update_id"]):
            bot.process_update(update)
            callback = update.get("callback_query")
            if callback:
                try:
                    api.call("answerCallbackQuery", callback_query_id=callback["id"])
                except TelegramError as error:
                    logging.warning("%s", error)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise SystemExit("Задайте TELEGRAM_BOT_TOKEN в окружении процесса.")

    try:
        api = Telegram(token)
        me = api.call("getMe")
        api.call("setMyCommands", commands=COMMANDS)
        logging.info("Запущен @%s", me["username"])
        with closing(open_database(os.environ.get("PLURIBUS_DB", "data/pluribus.sqlite3"))) as db:
            run(db, api, me["username"])
    except ValueError as error:
        raise SystemExit(str(error)) from None
    except TelegramError as error:
        hint = ""
        if error.code == 409:
            hint = " Остановите второй экземпляр бота или отключите настроенный webhook."
        raise SystemExit(f"{error}.{hint}") from None
    except KeyboardInterrupt:
        logging.info("Бот остановлен.")


if __name__ == "__main__":
    main()
