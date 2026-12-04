"""
Google Sheets integration via gspread service account.
Writes a new car row (A–W) to the configured sheet tab.
"""
import os
import time
import logging
from datetime import datetime
from pathlib import Path

import gspread
from dotenv import load_dotenv

from calc import CITY_DESTINATIONS, RF_COLUMNS, customs_eur_for_row, default_logistics, tariffs_for, util_fee
from storage import get_tariffs

log = logging.getLogger(__name__)


# ── Формулы, зависящие от тарифов ────────────────────────────────────────────

def _ru_num(v: float) -> str:
    """Число для формулы: у таблицы локаль ru_RU, разделитель — запятая."""
    return f"{v:g}".replace(".", ",")


def _rate_cell(data: dict):
    """
    Курс USDT→₽. Если менеджер взял утренний курс с наценкой, пишем формулой
    «=84,1*(1+2%)»: по ячейке сразу видно, сколько накинули. Курс, введённый
    руками, остаётся обычным числом — накидывать там нечего.
    """
    rate = data.get("rate_usdt_rub", 79.7)
    base = data.get("rate_usdt_base")
    markup = float(data.get("rate_markup") or 1)
    if not base or abs(markup - 1) < 1e-9:
        return rate
    return f"={_ru_num(float(base))}*(1+{_ru_num(round((markup - 1) * 100, 4))}%)"


def _buyback_cell(data: dict, netto_ref: str):
    """
    Выкуп: формула от процента (обычный случай) либо фиксированная сумма,
    если менеджер выбрал минималку или ввёл сумму руками.
    """
    if data.get("buyback_fixed"):
        return data.get("buyback_val", 0) or 0
    pct = _ru_num(float(data.get("buyback_pct", 6)))
    return f"=ROUND({netto_ref}*{pct}%;2)"


def _invoice_cell(netto_ref: str, t: dict) -> str:
    """Инвойс: НЕТТО * (1 + %) + фикс − НЕТТО."""
    return f"={netto_ref}*{_ru_num(t['invoice_pct'])}%+{_ru_num(t['invoice_fix'])}"

_RETRY_EXCEPTIONS = (
    gspread.exceptions.APIError,
    OSError,           # includes SSLError, ConnectionResetError
)
_RETRY_ATTEMPTS = 3
_RETRY_PAUSE    = 5   # seconds between retries


def _with_retry(fn, *args, **kwargs):
    """Call fn(*args, **kwargs) up to _RETRY_ATTEMPTS times on transient errors."""
    last_exc: Exception | None = None
    for attempt in range(_RETRY_ATTEMPTS):
        try:
            return fn(*args, **kwargs)
        except _RETRY_EXCEPTIONS as e:
            last_exc = e
            log.warning("Sheets API error (attempt %d/%d): %s", attempt + 1, _RETRY_ATTEMPTS, e)
            if attempt < _RETRY_ATTEMPTS - 1:
                time.sleep(_RETRY_PAUSE)
    raise last_exc

load_dotenv(Path(__file__).parent.parent / ".env")

SHEET_ID   = os.getenv("GOOGLE_SHEET_ID",       "")
SHEET_TAB  = os.getenv("GOOGLE_SHEET_TAB",      "B2B (ЕС/Минск)")
KULT40_TAB = os.getenv("GOOGLE_SHEET_KULT40",   "B2B (ЕС/Культ40)")
MSK_TAB    = os.getenv("GOOGLE_SHEET_MSK",       "B2B (ЕС-МСК)")
BISHKEK_TAB = os.getenv("GOOGLE_SHEET_BISHKEK",  "B2B (ЕС/Бишкек)")
BISHKEK_RF_TAB = os.getenv("GOOGLE_SHEET_BISHKEK_RF", "Бишкек-РФ")
CREDS_FILE = Path(__file__).parent / os.getenv("GOOGLE_CREDENTIALS", "credentials.json")

_client: gspread.Client | None = None


def _get_client() -> gspread.Client:
    global _client
    if _client is None:
        _client = gspread.service_account(filename=str(CREDS_FILE))
    return _client


def _get_worksheet() -> gspread.Worksheet:
    gc = _get_client()
    sh = gc.open_by_key(SHEET_ID)
    return sh.worksheet(SHEET_TAB)


def _get_kult40_worksheet() -> gspread.Worksheet:
    gc = _get_client()
    sh = gc.open_by_key(SHEET_ID)
    return sh.worksheet(KULT40_TAB)


def _get_msk_worksheet() -> gspread.Worksheet:
    gc = _get_client()
    sh = gc.open_by_key(SHEET_ID)
    return sh.worksheet(MSK_TAB)


def _get_minsk_layout_worksheet(data: dict) -> gspread.Worksheet:
    if data.get("direction") in ("bishkek", "bishkek_city"):
        return _get_client().open_by_key(SHEET_ID).worksheet(BISHKEK_TAB)
    return _get_worksheet()


def get_next_row_number(ws: gspread.Worksheet, price_col: int = 7) -> tuple[int, int]:
    """
    Returns (car_number, sheet_row_index).
    car_number = last integer in column A + 1
    sheet_row  = first row where BOTH column A AND column G are empty
                 (handles cases where A has a bad date value instead of a number)
    """
    col_a = _with_retry(ws.col_values, 1)   # column A (№)
    col_g = _with_retry(ws.col_values, price_col)

    # Find the last row that has an integer car number in A
    last_num      = 0
    last_num_row  = 1
    for i, v in enumerate(col_a):
        try:
            n = int(v)
            last_num     = n
            last_num_row = i + 1   # 0-based → 1-based
        except (ValueError, TypeError):
            continue

    # Find first row (after header) where G is empty — this is truly free
    first_empty_g = len(col_g) + 1   # default: row after last G value
    for i, v in enumerate(col_g):
        if i == 0:            # skip header row
            continue
        if not str(v).strip():
            first_empty_g = i + 1   # 0-based → 1-based
            break

    # Use the greater of the two to avoid overwriting existing data
    next_row = max(last_num_row + 1, first_empty_g)
    return last_num + 1, next_row


def append_car_row(data: dict) -> tuple[int, int]:
    """
    Writes data columns to the sheet row, leaving formula columns (H, L, M, O, Q, T, V) untouched.
    data keys: counterparty, url, car_name, price_eur, vat, buyback_pct,
               rate_eur_usdt, rate_usdt_rub, epts_rub, customs_eur, util_rub
    Returns the assigned car number (column A).
    """
    ws = _get_minsk_layout_worksheet(data)
    car_num, r = get_next_row_number(ws)

    # Force column A cell to Number format — template rows may have Date format
    # which would turn e.g. 1060 → "25.11.1902" (date serial)
    _with_retry(ws.format, f"A{r}", {"numberFormat": {"type": "NUMBER", "pattern": "0"}})

    t = tariffs_for(data)
    direction = data.get("direction", "minsk")
    updates = [
            # A–G: №, контрагент, дата, авто, ссылка, VIN (пусто), БРУТТО EUR
            {"range": f"A{r}:G{r}", "values": [[
                car_num,
                data.get("counterparty", ""),
                datetime.today().strftime("%d.%m.%Y"),
                data.get("car_name", ""),
                data.get("url", ""),
                data.get("vin", ""),
                data.get("price_eur", 0),
            ]]},
            # H: НЕТТО — делим на НДС этой же строки. Ссылка на $I$2 брала
            # общий НДС листа (1.19) и портила строки с другой ставкой
            {"range": f"H{r}", "values": [[f"=G{r}/I{r}"]]},
            # I: НДС строки — им и делим
            {"range": f"I{r}", "values": [[data.get("vat", 1.19)]]},
            # J: логистика (тариф из настроек)
            {"range": f"J{r}", "values": [[data.get("logistics", default_logistics(direction, t))]]},
            # K: выкуп — формула от % либо фиксированная сумма
            {"range": f"K{r}", "values": [[_buyback_cell(data, f"H{r}")]]},
            # L: инвойс
            {"range": f"L{r}", "values": [[_invoice_cell(f"H{r}", t)]]},
            # M: итого EUR
            {"range": f"M{r}", "values": [[f"=H{r}+J{r}+K{r}+L{r}+{_ru_num(t['extra_fix'])}"]]},
            # N: курс EUR/USDT
            {"range": f"N{r}", "values": [[data.get("rate_eur_usdt", 1.1621)]]},
            # O: итого USDT
            {"range": f"O{r}", "values": [[f"=M{r}*N{r}"]]},
            # P: курс USDT/₽
            {"range": f"P{r}", "values": [[_rate_cell(data)]]},
            # Q: итого ₽
            {"range": f"Q{r}", "values": [[f"=O{r}*P{r}"]]},
            # R: ЭПТС/СБКТС, S: таможня EUR
            {"range": f"R{r}:S{r}", "values": [[
                data.get("epts_rub", t["epts_rub"]),
                customs_eur_for_row(data),
            ]]},
            # T: таможня ₽
            {"range": f"T{r}", "values": [[f"=S{r}*N{r}*P{r}"]]},
            # U: утиль ₽
            {"range": f"U{r}", "values": [[data.get("util_rub", "") or ""]]},
            # V: итого с утильсбором
            {"range": f"V{r}", "values": [[f"=Q{r}+R{r}+T{r}+U{r}"]]},
        ]
    if direction in CITY_DESTINATIONS:
        updates = [item for item in updates if item["range"][0] in "AHIJKLM"]
        updates.append({"range": f"N{r}:V{r}", "values": [[""] * 9]})
        updates.append({"range": f"W{r}", "values": [[f"Цена {CITY_DESTINATIONS[direction]} в EUR"]]})
    _with_retry(ws.batch_update, updates, value_input_option="USER_ENTERED")
    return car_num, r          # (car_num, sheet_row)


def _update_minsk_row(sheet_row: int, data: dict) -> None:
    """Re-write editable cells in a Минск row (after history edit)."""
    ws = _get_minsk_layout_worksheet(data)
    r = sheet_row
    if data.get("direction") in CITY_DESTINATIONS:
        _with_retry(ws.batch_update, [
            {"range": f"B{r}", "values": [[data.get("counterparty", "")]]},
            {"range": f"I{r}", "values": [[data.get("vat", 1.19)]]},
            {"range": f"K{r}", "values": [[_buyback_cell(data, f"H{r}")]]},
        ], value_input_option="USER_ENTERED")
        return
    _with_retry(ws.batch_update,  # type: ignore[arg-type]
        [
            {"range": f"B{r}",   "values": [[data.get("counterparty", "")]]},
            # Старые строки писались с =G/$I$2 — переписываем формулу заодно
            {"range": f"H{r}",   "values": [[f"=G{r}/I{r}"]]},
            {"range": f"I{r}",   "values": [[data.get("vat", 1.19)]]},
            {"range": f"K{r}",   "values": [[_buyback_cell(data, f"H{r}")]]},
            {"range": f"N{r}",   "values": [[data.get("rate_eur_usdt", 1.1621)]]},
            {"range": f"P{r}",   "values": [[_rate_cell(data)]]},
            {"range": f"S{r}",   "values": [[customs_eur_for_row(data)]]},
            {"range": f"U{r}",   "values": [[data.get("util_rub", "") or ""]]},
        ],
        value_input_option="USER_ENTERED",
    )


def append_kult40_row(data: dict) -> tuple[int, int]:
    """Write a new row to B2B (ЕС/Культ40). Returns (car_num, sheet_row)."""
    ws = _get_kult40_worksheet()
    car_num, r = get_next_row_number(ws)

    _with_retry(ws.format, f"A{r}", {"numberFormat": {"type": "NUMBER", "pattern": "0"}})

    t = get_tariffs()

    _with_retry(ws.batch_update,
        [
            # A–E: №, контрагент, дата, авто, ссылка
            {"range": f"A{r}:E{r}", "values": [[
                car_num,
                data.get("counterparty", ""),
                datetime.today().strftime("%d.%m.%Y"),
                data.get("car_name", ""),
                data.get("url", ""),
            ]]},
            {"range": f"F{r}", "values": [[data.get("price_eur", 0)]]},          # БРУТТО
            {"range": f"G{r}", "values": [[f"=F{r}/H{r}"]]},                     # НЕТТО
            {"range": f"H{r}", "values": [[data.get("vat", 1.19)]]},              # НДС
            {"range": f"I{r}", "values": [[data.get("logistics", t["logistics_kult40"])]]},
            {"range": f"J{r}", "values": [[_buyback_cell(data, f"G{r}")]]},      # Выкуп
            {"range": f"K{r}", "values": [[_invoice_cell(f"G{r}", t)]]},         # Инвойс
            {"range": f"L{r}", "values": [[f"=G{r}+I{r}+J{r}+K{r}+{int(t['extra_fix'])}"]]},
            {"range": f"M{r}", "values": [[data.get("rate_eur_usdt", 1.1621)]]}, # Курс EUR/USDT
            {"range": f"N{r}", "values": [[f"=L{r}*M{r}"]]},                     # USDT
            {"range": f"O{r}", "values": [[_rate_cell(data)]]},                  # Курс USDT/₽
            {"range": f"P{r}", "values": [[f"=N{r}*O{r}"]]},                     # RUB
            {"range": f"Q{r}", "values": [[t["broker_rub"]]]},                   # Брокер
            {"range": f"R{r}", "values": [[data.get("evacuator_rub", 0) or 0]]}, # Эвакуатор
            {"range": f"S{r}", "values": [[data.get("customs_tks_rub", 0) or 0]]}, # Таможня ТКС
            {"range": f"T{r}", "values": [[util_fee(data, t)]]},                 # Утиль
            {"range": f"U{r}", "values": [[f"=P{r}+Q{r}+R{r}+S{r}+T{r}"]]},    # Итого
        ],
        value_input_option="USER_ENTERED",
    )
    return car_num, r


def append_msk_row(data: dict) -> tuple[int, int]:
    """Write a new row to B2B (ЕС-МСК). Returns (car_num, sheet_row)."""
    ws = _get_msk_worksheet()
    car_num, r = get_next_row_number(ws)

    _with_retry(ws.format, f"A{r}", {"numberFormat": {"type": "NUMBER", "pattern": "0"}})

    t = get_tariffs()

    _with_retry(ws.batch_update,
        [
            {"range": f"A{r}:E{r}", "values": [[
                car_num,
                data.get("counterparty", ""),
                datetime.today().strftime("%d.%m.%Y"),
                data.get("car_name", ""),
                data.get("url", ""),
            ]]},
            {"range": f"F{r}", "values": [[data.get("price_eur", 0)]]},
            {"range": f"G{r}", "values": [[f"=F{r}/H{r}"]]},
            {"range": f"H{r}", "values": [[data.get("vat", 1.19)]]},
            {"range": f"I{r}", "values": [[data.get("logistics", t["logistics_msk"])]]},
            {"range": f"J{r}", "values": [[_buyback_cell(data, f"G{r}")]]},
            {"range": f"K{r}", "values": [[_invoice_cell(f"G{r}", t)]]},
            {"range": f"L{r}", "values": [[f"=G{r}+I{r}+J{r}+K{r}+{int(t['extra_fix'])}"]]},
            {"range": f"M{r}", "values": [[data.get("rate_eur_usdt", 1.1621)]]},
            {"range": f"N{r}", "values": [[f"=L{r}*M{r}"]]},
            {"range": f"O{r}", "values": [[_rate_cell(data)]]},
            {"range": f"P{r}", "values": [[f"=N{r}*O{r}"]]},
            {"range": f"Q{r}", "values": [[t["broker_rub"]]]},                     # Брокер
            {"range": f"R{r}", "values": [[data.get("customs_tks_rub", 0) or 0]]}, # Таможня ТКС
            {"range": f"S{r}", "values": [[util_fee(data, t)]]},                   # Утиль
            {"range": f"T{r}", "values": [[f"=P{r}+Q{r}+R{r}+S{r}"]]},           # Итого
        ],
        value_input_option="USER_ENTERED",
    )
    return car_num, r


def update_kult40_row(sheet_row: int, data: dict) -> None:
    """Re-write editable cells in a Культ40 row after history edit."""
    ws = _get_kult40_worksheet()
    r  = sheet_row
    _with_retry(ws.batch_update,
        [
            {"range": f"B{r}", "values": [[data.get("counterparty", "")]]},
            {"range": f"H{r}", "values": [[data.get("vat", 1.19)]]},
            {"range": f"J{r}", "values": [[_buyback_cell(data, f"G{r}")]]},
            {"range": f"M{r}", "values": [[data.get("rate_eur_usdt", 1.1621)]]},
            {"range": f"O{r}", "values": [[_rate_cell(data)]]},
            {"range": f"R{r}", "values": [[data.get("evacuator_rub", 0) or 0]]},
            {"range": f"S{r}", "values": [[data.get("customs_tks_rub", 0) or 0]]},
            {"range": f"T{r}", "values": [[util_fee(data)]]},
        ],
        value_input_option="USER_ENTERED",
    )


def update_msk_row(sheet_row: int, data: dict) -> None:
    """Re-write editable cells in an МСК row after history edit."""
    ws = _get_msk_worksheet()
    r  = sheet_row
    _with_retry(ws.batch_update,
        [
            {"range": f"B{r}", "values": [[data.get("counterparty", "")]]},
            {"range": f"H{r}", "values": [[data.get("vat", 1.19)]]},
            {"range": f"J{r}", "values": [[_buyback_cell(data, f"G{r}")]]},
            {"range": f"M{r}", "values": [[data.get("rate_eur_usdt", 1.1621)]]},
            {"range": f"O{r}", "values": [[_rate_cell(data)]]},
            {"range": f"R{r}", "values": [[data.get("customs_tks_rub", 0) or 0]]},
            {"range": f"S{r}", "values": [[util_fee(data)]]},
        ],
        value_input_option="USER_ENTERED",
    )


def update_car_row(sheet_row: int, data: dict) -> None:
    """Direction-aware update: routes to the correct sheet."""
    direction = data.get("direction", "minsk")
    if direction == "bishkek_rf":
        ws = _get_client().open_by_key(SHEET_ID).worksheet(BISHKEK_RF_TAB)
        _with_retry(ws.update, [[data.get("counterparty", "")]], f"B{sheet_row}", raw=True)
    elif direction == "kult40":
        update_kult40_row(sheet_row, data)
    elif direction == "msk":
        update_msk_row(sheet_row, data)
    else:
        _update_minsk_row(sheet_row, data)


def append_quote_row(data: dict) -> tuple[int, int]:
    writer = {"kult40": append_kult40_row, "msk": append_msk_row, "bishkek_rf": append_bishkek_rf_row}.get(
        data.get("direction"), append_car_row
    )
    return writer(data)


def append_bishkek_rf_row(data: dict) -> tuple[int, int]:
    ws = _get_client().open_by_key(SHEET_ID).worksheet(BISHKEK_RF_TAB)
    car_num, row = get_next_row_number(ws, price_col=6)
    fields = data["bishkek_rf"]
    values = [
        car_num, data.get("counterparty", ""), datetime.today().strftime("%d.%m.%Y"), data["car_name"],
        *(fields[key] for key, _ in RF_COLUMNS),
    ]
    _with_retry(ws.update, [values], f"A{row}:N{row}", raw=True)
    return car_num, row


def test_connection() -> str:
    """Quick connectivity test — returns sheet title."""
    ws = _get_worksheet()
    return ws.title
