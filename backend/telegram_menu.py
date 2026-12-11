"""Main reply keyboard shared by the Telegram bot and mini-app."""

from telegram import ReplyKeyboardMarkup


HISTORY = "📋 История"
PENDING = "⏸ Незавершённые"
SETTINGS = "⚙️ Настройки"
MANUAL = "✍️ КП вручную"


def main_keyboard(is_admin: bool = False) -> ReplyKeyboardMarkup:
    row = [HISTORY, PENDING]
    if is_admin:
        row.append(SETTINGS)
    return ReplyKeyboardMarkup(
        [row, [MANUAL]],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Ссылка, PDF или КП вручную",
    )
