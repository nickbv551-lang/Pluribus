MATRIX = (
    ("A", "ресурс"),
    ("B", "информацию"),
    ("C", "состояние"),
)
ACTIONS = ("Взять", "Отдать", "Создать")
CELLS = {
    f"{row}{column}": f"{action} {subject}"
    for row, subject in MATRIX
    for column, action in enumerate(ACTIONS, 1)
}
MATRIX_LABELS = ("Ресурс", "Информация", "Состояние")


def button(text, data):
    return {"text": text, "callback_data": data}


def label(person):
    suffix = f' (@{person["username"]})' if person["username"] else ""
    return f'{person["name"]}{suffix}'


def marked_label(person, is_close):
    return ("⭐ " if is_close else "") + label(person)


def chat_button(person):
    url = (
        f'https://t.me/{person["username"]}'
        if person["username"]
        else f'tg://user?id={person["id"]}'
    )
    return {"text": "Открыть чат в Telegram", "url": url}
