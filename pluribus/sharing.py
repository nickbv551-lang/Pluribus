from urllib.parse import urlencode

from .storage import message_payload


POST = (
    "Попался свежий проект про то, как мы общаемся. Всё начинается с простого вопроса: "
    "чего мне сейчас хочется от другого человека? Рассказать что-то, попросить о помощи, "
    "разделить радость? В ролике хорошо показано, как из такого желания получается встреча. "
    "Кому любопытно — бот уже можно попробовать."
)
INVITE = (
    "Привет! Собираю здесь свой круг и хочу тебя пригласить. Мне нравится сама идея: "
    "можно сразу сказать «хочу поговорить» или «сегодня готов послушать». Посмотри ролик, "
    "а если тебе тоже близко — присоединяйся. Увидимся там!"
)


def cached_video(file_id, caption, markup, personal):
    return {
        "type": "video", "id": "circle" if personal else "post", "video_file_id": file_id,
        "title": "Приглашение в мой круг" if personal else "Поделиться ботом",
        "caption": caption, "reply_markup": markup,
    }


def share_controls(chat_id, rows, page="", prepared=None):
    keyboard = list(rows)
    if prepared:
        query = urlencode({"id": prepared["id"], "until": prepared["expiration_date"]})
        keyboard.insert(0, [{"text": "Выбрать чат или канал", "web_app": {"url": f"{page}?{query}"}}])
    text = ("Выбери чат или канал, чтобы отправить сообщение выше. "
            "Его также можно переслать обычной стрелкой Telegram." if prepared else
            "Перешли сообщение выше обычной стрелкой Telegram. Можно выбрать друзей, группу или свой канал.")
    return message_payload(chat_id, text, keyboard)
