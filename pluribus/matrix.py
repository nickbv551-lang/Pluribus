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


def navigation_row(parent="menu"):
    return [button("Назад", parent), button("В главное меню", "menu")]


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


def response_buttons(ping_id, preview=False):
    return [[
        button("Посмотреть", f"view:{ping_id}") if preview else button("Принять", f"accept:{ping_id}"),
        button("Отказаться", f"decline:{ping_id}"),
    ]]


def ping_heading(ping_id, sender, cell, is_close, title="Пинг"):
    return f"{title} №{ping_id} от {marked_label(sender, is_close)}\n{cell} · {CELLS[cell]}"


def complementary_cell(cell):
    return cell[0] + {"1": "2", "2": "1", "3": "3"}[cell[1]]
