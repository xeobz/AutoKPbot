"""
Веб-API мини-аппа AutoKP.

Тот же функционал, что и в боте, но для веб-интерфейса: разбор ссылки,
расчёт, выбор фото, запись в Google Sheets и отправка КП в телеграм.
Расчёты и сборка КП берутся из общих модулей (calc.py / kpsend.py),
чтобы цифры и текст были ровно такими же, как в боте.

Авторизация — по подписи Telegram WebApp initData (заголовок X-Init-Data).
"""
import asyncio
import hashlib
import hmac
import html as html_lib
import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl

from dotenv import load_dotenv
from fastapi import APIRouter, Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel
from telegram import Bot

load_dotenv(Path(__file__).parent.parent / ".env")

from ai import build_options, build_title, selected_model
from calc import (
    DIRECTION_FIELDS,
    DIRECTION_LABELS,
    DIRECTIONS,
    apply_buyback,
    buyback_options,
    card_rows,
    default_logistics,
    netto,
    total_rub,
    total_label,
    calculate_bishkek_rf,
    util_is_reduced,
)
from kp import CAPTION_LIMIT, build_kp_parts, tg_len
from kpsend import CONTACT, build_captions, delivery_for, pick_photos, send_kp
from manual_quote import manual_price, normalise_manual_quote, split_manual_input
from quote_media import MAX_PHOTOS, photo_path, save_photo
from quote_pdf import MAX_PDF_BYTES, parse_quote_pdf
from vin_images import VIN_PATTERN, add_vin_images, extract_vin
from scraper import find_listing_url, scrape
from sheets import append_quote_row, update_car_row
from storage import (
    EDITABLE_SETTINGS,
    SETTING_CHOICES,
    delete_openrouter_key,
    get_openrouter_key,
    openrouter_key_info,
    set_openrouter_key,
    SECTION_TITLES,
    cleanup_drafts,
    claim_draft,
    close_draft,
    release_draft,
    get_admin_ids,
    get_draft,
    get_float,
    get_history_by_id,
    get_history_for_user,
    get_rates,
    get_setting,
    setting_kind,
    get_tariffs,
    init_db,
    save_draft,
    save_history,
    set_rates,
    set_setting,
    update_history_data,
)

log = logging.getLogger("autokp.web")

TOKEN       = os.getenv("TELEGRAM_BOT_TOKEN", "")
DEV_MODE    = os.getenv("WEB_DEV_MODE", "") == "1"
DEV_USER_ID = int(os.getenv("WEB_DEV_USER_ID", "0") or 0)
MSK         = timezone(timedelta(hours=3))
INIT_DATA_TTL = 24 * 3600      # сколько живёт подпись Telegram

_ENV_ADMIN_IDS = {
    int(x.strip()) for x in os.getenv("ADMIN_TELEGRAM_ID", "").split(",")
    if x.strip().isdigit()
}

FRONTEND_DIR = Path(__file__).parent.parent / "frontend"


def _today() -> str:
    return datetime.now(MSK).strftime("%d.%m.%Y")


def _is_admin(user_id: int) -> bool:
    return user_id in _ENV_ADMIN_IDS or user_id in get_admin_ids()


# ── Авторизация Telegram WebApp ──────────────────────────────────────────────

def check_init_data(init_data: str, token: str = TOKEN) -> dict | None:
    """
    Проверяет подпись initData по алгоритму Telegram:
      secret = HMAC_SHA256("WebAppData", <токен бота>)
      hash   = HMAC_SHA256(secret, <пары ключ=значение, отсортированные, через \\n>)
    Возвращает объект пользователя или None, если подпись не сошлась.
    """
    if not init_data or not token:
        return None
    try:
        pairs = dict(parse_qsl(init_data, strict_parsing=True))
    except ValueError:
        return None

    received = pairs.pop("hash", "")
    if not received:
        return None

    check_string = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        return None

    # Просроченную подпись не принимаем
    try:
        if time.time() - int(pairs.get("auth_date", "0")) > INIT_DATA_TTL:
            return None
    except ValueError:
        return None

    try:
        user = json.loads(pairs.get("user", "{}"))
    except json.JSONDecodeError:
        return None
    return user if user.get("id") else None


async def current_user(x_init_data: str = Header(default="", alias="X-Init-Data")) -> dict:
    """Пользователь запроса. В dev-режиме подпись не требуется."""
    if x_init_data:
        # Подпись прислали — она обязана быть верной, даже в dev-режиме
        user = check_init_data(x_init_data)
        if not user:
            raise HTTPException(401, "Подпись Telegram не сошлась")
    elif DEV_MODE and DEV_USER_ID:
        user = {"id": DEV_USER_ID, "first_name": "Разработчик"}
    else:
        raise HTTPException(401, "Откройте приложение через Telegram")

    uid = int(user["id"])
    return {
        "id": uid,
        "name": user.get("first_name") or user.get("username") or str(uid),
        "is_admin": _is_admin(uid),
    }


async def admin_user(user: dict = Depends(current_user)) -> dict:
    if not user["is_admin"]:
        raise HTTPException(403, "Доступно только администратору")
    return user


# ── Схемы запросов ───────────────────────────────────────────────────────────

class ParseReq(BaseModel):
    url: str


class Buyback(BaseModel):
    mode: str = "pct"        # pct | fixed
    value: float = 10


class CalcReq(BaseModel):
    draft_id: str
    direction: str = "minsk"
    vat: float = 1.19
    buyback: Buyback = Buyback()
    customs_eur: float = 0
    util_rub: float = 0
    rate_markup: float = 1.0     # наценка к утреннему курсу USDT→₽
    customs_tks_rub: float = 0
    evacuator_rub: float = 0
    bishkek_rf: dict[str, str | float] = {}


class PreviewReq(CalcReq):
    photos: list[str] = []


class SubmitReq(PreviewReq):
    counterparty: str = ""
    with_kp: bool = True      # False — только запись в таблицу, без текста и фото


class PhotosReq(BaseModel):
    photos: list[str] = []


class KeyReq(BaseModel):
    key: str


class SettingReq(BaseModel):
    key: str
    value: str | float      # число у тарифов, текст у стоп-слов


class RatesReq(BaseModel):
    rate_eur_usdt: float
    rate_usdt_rub: float


class HistoryEditReq(BaseModel):
    field: str
    # число (поля направления), строка (контрагент) или {mode, value} для выкупа
    value: str | float | dict


# ── Вспомогательное ──────────────────────────────────────────────────────────

def _photo_signature(reference: str) -> str:
    return hmac.new(TOKEN.encode(), reference.encode(), hashlib.sha256).hexdigest()


def _web_photo(reference: str) -> str:
    if photo_path(reference):
        photo_id = reference.split(":", 1)[1]
        return f"/api/quote-photo/{photo_id}/{_photo_signature(reference)}"
    return reference


def _car_payload(d: dict) -> dict:
    """Данные авто для фронта."""
    return {
        "title":     d.get("title") or d.get("car_name", ""),
        "make":      d.get("make", ""),
        "model":     d.get("model", ""),
        "year":      d.get("year", ""),
        "mileage":   d.get("mileage"),
        "color":     d.get("color", ""),
        "price_eur": d.get("price_eur"),
        "price_original": d.get("price_original"),
        "price_currency": d.get("price_currency"),
        "fx_quote": d.get("fx_quote"),
        "power_hp":  d.get("power_hp"),
        "engine_l":  d.get("engine_l"),
        "fuel":      d.get("fuel", ""),
        "gearbox":   d.get("gearbox", ""),
        "photos":    [_web_photo(ref) for ref in d.get("photos", [])],
        "vin_render_photos": [_web_photo(ref) for ref in d.get("vin_render_photos", [])],
        "vin_images_status": d.get("vin_images_status", ""),
        "features":  d.get("features", []),
        "source":    d.get("source", ""),
        "url":       d.get("url", ""),
    }


def _apply_request(base: dict, req: CalcReq) -> dict:
    """Черновик + выбор менеджера → данные для расчёта."""
    if base.get("source") == "pdf" and base.get("price_eur") is None:
        raise HTTPException(422, "Введите цену автомобиля в евро")
    if req.direction not in DIRECTIONS:
        raise HTTPException(400, f"Неизвестное направление: {req.direction}")
    if not (1.0 <= req.rate_markup <= 1.2):
        raise HTTPException(400, "Наценка к курсу должна быть от 0% до 20%")
    if req.direction == "bishkek_rf":
        try:
            rate = round(get_rates()["rate_usdt_rub"] * req.rate_markup, 4)
            fields = calculate_bishkek_rf(req.bishkek_rf, rate)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {**base, "direction": req.direction, "bishkek_rf": fields}
    # 1.0 — без НДС, 2.0 — заведомо больше любой реальной ставки
    if not (1.0 <= req.vat <= 2.0):
        raise HTTPException(400, "НДС должен быть от 0% до 100%")

    tf = get_tariffs()
    r  = get_rates()
    markup = req.rate_markup
    d  = dict(base)
    d.update({
        "direction":       req.direction,
        "vat":             req.vat,
        "logistics":       default_logistics(req.direction, tf),
        "epts_rub":        tf["epts_rub"],
        # Снимок тарифов: старые записи не должны пересчитываться после их правки
        "tariffs":         tf,
        "rate_eur_usdt":   r["rate_eur_usdt"],
        # Курс дня один, а продают по нему с разной наценкой
        "rate_usdt_base":  r["rate_usdt_rub"],
        "rate_markup":     markup,
        "rate_usdt_rub":   round(r["rate_usdt_rub"] * markup, 4),
        "customs_eur":     req.customs_eur,
        "util_rub":        req.util_rub,
        "customs_tks_rub": req.customs_tks_rub,
        "evacuator_rub":   req.evacuator_rub,
    })
    if req.buyback.mode not in ("pct", "fixed"):
        raise HTTPException(400, "Неверный режим выкупа")
    apply_buyback(d, req.buyback.mode, req.buyback.value)
    return d


def _load_draft(draft_id: str, user: dict) -> dict:
    rec = get_draft(draft_id)
    if not rec:
        raise HTTPException(404, "Черновик не найден — начните расчёт заново")
    if rec["user_id"] != user["id"] and not user["is_admin"]:
        raise HTTPException(403, "Это чужой расчёт")
    return rec


def _rates_payload() -> dict:
    r = get_rates()
    return {**r, "is_today": r["rates_date"] == _today()}


async def _write_row(d: dict) -> tuple[int, int]:
    """Запись строки в нужный лист (gspread блокирующий — уводим в поток)."""
    try:
        return await asyncio.to_thread(append_quote_row, d)
    except Exception as e:
        raise HTTPException(502, f"Не удалось записать в таблицу: {e}")


# ── Роуты ────────────────────────────────────────────────────────────────────

api = APIRouter()


@api.get("/quote-photo/{photo_id}/{signature}")
async def quote_photo(photo_id: str, signature: str):
    reference = f"quote-photo:{photo_id}"
    path = photo_path(reference)
    if (not TOKEN or not path or not re.fullmatch(r"[a-f0-9]{64}", signature)
            or not hmac.compare_digest(signature, _photo_signature(reference)) or not path.is_file()):
        raise HTTPException(404, "Фото не найдено")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


def _new_draft(data: dict, user: dict) -> dict:
    draft_id = uuid.uuid4().hex[:12]
    save_draft(draft_id, user["id"], user["id"], data)
    return {"draft_id": draft_id, "car": _car_payload(data)}


MAX_UPLOAD_PHOTO_BYTES = 8 * 1024 * 1024


async def _upload_photos(files: list[UploadFile]) -> list[str]:
    if len(files) > MAX_PHOTOS:
        raise ValueError(f"Загрузите до {MAX_PHOTOS} фотографий")
    if sum(file.size or 0 for file in files) > 30 * 1024 * 1024:
        raise ValueError("Общий размер фотографий должен быть до 30 МБ")
    saved = []
    try:
        for file in files:
            data = await file.read(MAX_UPLOAD_PHOTO_BYTES + 1)
            if len(data) > MAX_UPLOAD_PHOTO_BYTES:
                raise ValueError("Размер одной фотографии должен быть до 8 МБ")
            try:
                saved.append(await asyncio.to_thread(save_photo, data))
            except (OSError, Image.DecompressionBombError) as exc:
                raise ValueError("Не удалось открыть фото. Попробуйте загрузить JPEG или PNG") from exc
    except Exception:
        for ref in saved:
            photo_path(ref).unlink(missing_ok=True)
        raise
    return saved


@api.post("/parse/manual")
async def parse_manual(
    description: str = Form(..., max_length=12000),
    price: str = Form("", max_length=80),
    vin: str = Form("", max_length=32),
    photos: list[UploadFile] = File(default=[]),
    user: dict = Depends(current_user),
):
    try:
        notes, price_from_text = split_manual_input(description.strip())
        amount = manual_price(price.strip()) if price.strip() else price_from_text
        if not notes or amount is None:
            raise ValueError("Укажите описание автомобиля и цену в евро")
        vin = vin.strip().upper()
        if vin and not VIN_PATTERN.fullmatch(vin):
            raise ValueError("Введите VIN из 17 символов или оставьте поле пустым")
        data = await normalise_manual_quote(notes, amount, [])
        data["vin"] = vin or extract_vin(notes)
        data["photos"] = data["all_photos"] = await _upload_photos(photos)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    await add_vin_images(data)
    return _new_draft(data, user)


@api.post("/parse/pdf")
async def parse_pdf(file: UploadFile = File(...), user: dict = Depends(current_user)):
    try:
        data = await asyncio.to_thread(parse_quote_pdf, await file.read(MAX_PDF_BYTES + 1))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    await add_vin_images(data)
    return _new_draft(data, user)


@api.post("/parse/pdf/{draft_id}/photos")
async def pdf_photos(draft_id: str, photos: list[UploadFile] = File(...), user: dict = Depends(current_user)):
    rec = _load_draft(draft_id, user)
    data = rec["data"]
    if data.get("source") != "pdf":
        raise HTTPException(400, "Этот черновик создан без PDF")
    try:
        photos_from_upload = await _upload_photos(photos)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    data["photos"] = data["all_photos"] = photos_from_upload
    data.pop("vin_render_photos", None)
    data.pop("vin_images_status", None)
    return _new_draft(data, user)


@api.post("/parse/pdf/{draft_id}/price")
async def pdf_price(
    draft_id: str, price: str = Form(..., max_length=80), user: dict = Depends(current_user),
):
    rec = _load_draft(draft_id, user)
    data = rec["data"]
    if data.get("source") != "pdf" or rec["status"] != "open":
        raise HTTPException(400, "Открытый черновик PDF не найден")
    try:
        amount = manual_price(price)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if data.get("price_eur") not in (None, amount):
        raise HTTPException(409, "В черновике уже указана цена")
    data["price_eur"] = amount
    save_draft(draft_id, rec["user_id"], rec["chat_id"], data)
    return {"draft_id": draft_id, "car": _car_payload(data)}


@api.get("/me")
async def me(user: dict = Depends(current_user)):
    return {
        "user_id":  user["id"],
        "name":     user["name"],
        "is_admin": user["is_admin"],
        "rates":    _rates_payload(),
        "directions": [{"key": k, "label": DIRECTION_LABELS[k]} for k in DIRECTIONS],
    }


@api.post("/parse")
async def parse(req: ParseReq, user: dict = Depends(current_user)):
    found = find_listing_url(req.url or "")
    if not found:
        raise HTTPException(400, "Нужна ссылка с mobile.de, AutoScout24, BMW Stock Locator, Porsche Finder или Mercedes-Benz Store")
    url, source = found

    try:
        scraped = await scrape(url)
    except Exception as e:
        log.exception("Не удалось разобрать объявление: %s", url)
        raise HTTPException(502, f"Не удалось загрузить объявление: {e}")

    if not scraped.get("price_eur"):
        raise HTTPException(422, "В объявлении не нашлась цена — проверьте ссылку")

    title = scraped.get("title") or f"{scraped.get('make','')} {scraped.get('model','')}".strip()
    data = dict(scraped)
    data.update({"url": url, "source": source, "car_name": title, "title": title})

    return _new_draft(data, user)


@api.post("/calc")
async def calc_endpoint(req: CalcReq, user: dict = Depends(current_user)):
    rec = _load_draft(req.draft_id, user)
    d   = _apply_request(rec["data"], req)
    return {
        "total_rub":        total_rub(d),
        "total_label":      total_label(d),
        "rows":             card_rows(d),
        "buyback_options":  [] if req.direction == "bishkek_rf" else buyback_options(netto(d)),
        "buyback_min_eur":  get_float("buyback_min_eur", 2500),
        # Льготный утиль — подпись на кнопке выбора у Культ40 и МСК
        "util_reduced_rub": get_float("util_fixed_rub", 5200),
        # Наценки к курсу дня — подписи кнопок в мини-аппе
        "rate_markups":     [1.02, 1.025, 1.03],
        "fields":           DIRECTION_FIELDS[req.direction],
        "rates":            _rates_payload(),
    }


@api.post("/preview")
async def preview(req: PreviewReq, user: dict = Depends(current_user)):
    rec = _load_draft(req.draft_id, user)
    d   = _apply_request(rec["data"], req)

    model = selected_model()
    options, d["kp_title"] = await asyncio.gather(build_options(d, model), build_title(d, model))
    # Разбор описания моделью — самое долгое место. Кладём результат в черновик:
    # отправка не считает то же самое второй раз, а клиент получает ровно тот
    # текст, который менеджер видел в предпросмотре.
    # Запасной список (ИИ не ответил) не запоминаем: иначе одна осечка залипнет
    # в черновике, и повторная отправка выдаст тот же голый чек-лист.
    # Короткое название тоже считаем один раз — и показываем то же, что уйдёт клиенту
    if options and d.get("kp_options_source") == "ai":
        rec["data"]["kp_options"] = options
        rec["data"]["kp_options_model"] = model
    if d.get("kp_title"):
        rec["data"]["kp_title"] = d["kp_title"]
        rec["data"]["kp_title_model"] = model
    if (options and d.get("kp_options_source") == "ai") or d.get("kp_title"):
        save_draft(req.draft_id, rec["user_id"], rec["chat_id"], rec["data"])

    # Номер лота присваивается при записи в таблицу — в предпросмотре его ещё нет
    d["kp_has_vin_renders"] = any(_web_photo(ref) in req.photos for ref in d.get("vin_render_photos", []))
    parts = build_kp_parts(d, total_rub(d), options, "—", CONTACT,
                           util_reduced=util_is_reduced(d),
                           country=d.get("kp_country") or get_setting("kp_country") or "",
                           delivery=delivery_for(d))
    # В предпросмотре показываем текст как его увидит клиент — без HTML-разметки
    plain = [html_lib.unescape(re.sub(r"<[^>]+>", "", p)) for p in parts]
    return {
        "parts":  plain,
        "text":   "\n".join(plain),          # для совместимости со старым фронтом
        "length": tg_len(parts[0]),
        "limit":  CAPTION_LIMIT,
    }


@api.post("/submit")
async def submit(req: SubmitReq, user: dict = Depends(current_user)):
    rec = _load_draft(req.draft_id, user)
    d   = _apply_request(rec["data"], req)

    counterparty = (req.counterparty or "").strip()
    if not counterparty:
        raise HTTPException(400, "Укажите контрагента")
    d["counterparty"] = f"{counterparty}({user['name']})"
    d["with_kp"] = req.with_kp

    car_num, sheet_row = await _write_row(d)

    save_history(
        user_id=user["id"], chat_id=rec["chat_id"], car_num=car_num, sheet_row=sheet_row,
        car_name=d.get("car_name", ""), counterparty=d.get("counterparty", ""),
        url=d.get("url", ""), data=d,
    )
    close_draft(req.draft_id)

    # Режим «без КП»: строка в таблице нужна, текст и фото — нет
    photos = req.photos if d.get("source") in ("pdf", "manual") else req.photos or None
    sent = await _send(rec["chat_id"], car_num, d, photos) if req.with_kp else False
    return {"car_num": car_num, "sheet_row": sheet_row, "sent": sent, "with_kp": req.with_kp}


async def _send(chat_id: int, car_num, d: dict, photos: list[str] | None) -> bool:
    """Отправка КП в телеграм. Ошибку отправки не считаем провалом записи."""
    bot = _bot()
    if bot is None:
        log.error("КП #%s не отправлено: бот не инициализирован", car_num)
        return False
    try:
        aliases = {_web_photo(ref): ref for ref in d.get("photos", [])}
        chosen = [aliases.get(ref, ref) for ref in photos] if photos is not None else None
        await send_kp(bot, chat_id, car_num, d, photos=chosen, menu_admin=_is_admin(chat_id))
        return True
    except Exception:
        log.exception("КП #%s не отправлено в чат %s", car_num, chat_id)
        return False


@api.get("/history")
async def history(limit: int = 20, user: dict = Depends(current_user)):
    items = get_history_for_user(user["id"], limit=limit)
    out = []
    for it in items:
        rec = get_history_by_id(it["id"])
        data = json.loads(rec["data_json"]) if rec else {}
        out.append({**it, "direction": data.get("direction", "minsk")})
    return out


@api.get("/history/{item_id}")
async def history_item(item_id: int, user: dict = Depends(current_user)):
    rec = get_history_by_id(item_id)
    if not rec:
        raise HTTPException(404, "Запись не найдена")
    if rec["user_id"] != user["id"] and not user["is_admin"]:
        raise HTTPException(403, "Это чужая запись")
    data = json.loads(rec["data_json"])
    direction = data.get("direction", "minsk")
    fields = DIRECTION_FIELDS.get(direction, [])

    # Фронту удобнее плоская карточка: служебное убираем, выкуп отдаём объектом
    payload = {k: v for k, v in data.items() if k not in ("features", "all_photos")}
    payload.update({
        "car_name":   rec["car_name"],
        "car_num":    rec["car_num"],
        "created_at": rec["created_at"],
        "direction":  direction,
        "fields":     fields,
        "buyback": {
            "mode":  "fixed" if data.get("buyback_fixed") else "pct",
            "value": data.get("buyback_val") if data.get("buyback_fixed") else data.get("buyback_pct"),
        },
    })

    return {
        "id":        rec["id"],
        "car_num":   rec["car_num"],
        "car_name":  rec["car_name"],
        "created_at": rec["created_at"],
        "direction": direction,
        "data":      payload,
        "rows":      card_rows(data),
        "total_rub": total_rub(data),
        "total_label": total_label(data),
        "fields":    fields,
        "car":       _car_payload(data),
    }


@api.post("/history/{item_id}")
async def history_edit(item_id: int, req: HistoryEditReq, user: dict = Depends(current_user)):
    rec = get_history_by_id(item_id)
    if not rec:
        raise HTTPException(404, "Запись не найдена")
    if rec["user_id"] != user["id"] and not user["is_admin"]:
        raise HTTPException(403, "Это чужая запись")

    data = json.loads(rec["data_json"])
    field = req.field

    if field in ("customs_eur", "util_rub", "customs_tks_rub", "evacuator_rub",
                 "rate_usdt_rub", "rate_eur_usdt"):
        data[field] = float(req.value)
        # Курс правится целиком: наценка уже в нём
        if field == "rate_usdt_rub":
            data.pop("rate_markup", None)

    elif field == "counterparty":
        data["counterparty"] = str(req.value)

    elif field == "buyback":
        # {"mode": "pct"|"fixed", "value": 12}
        if not isinstance(req.value, dict):
            raise HTTPException(400, "Выкуп передаётся объектом {mode, value}")
        mode = req.value.get("mode", "pct")
        try:
            val = float(req.value.get("value", 0))
        except (TypeError, ValueError):
            raise HTTPException(400, "Некорректная сумма выкупа")
        if mode not in ("pct", "fixed") or val <= 0:
            raise HTTPException(400, "Некорректный выкуп")
        apply_buyback(data, mode, val)

    elif field == "buyback_pct":
        # старый скалярный формат: ≤30 — процент, ≥100 — сумма в евро
        val = float(req.value)
        if val <= 30:
            apply_buyback(data, "pct", val)
        elif val >= 100:
            apply_buyback(data, "fixed", val)
        else:
            raise HTTPException(400, "Введите процент (1–30) или сумму в EUR (от 100)")

    else:
        raise HTTPException(400, f"Это поле править нельзя: {field}")

    update_history_data(item_id, data)

    sheet_error = ""
    if rec.get("sheet_row"):
        try:
            await asyncio.to_thread(update_car_row, rec["sheet_row"], data)
        except Exception as e:
            sheet_error = str(e)

    return {
        "rows":      card_rows(data),
        "total_rub": total_rub(data),
        "total_label": total_label(data),
        "sheet_error": sheet_error,
    }


@api.post("/history/{item_id}/kp")
async def history_send_kp(item_id: int, req: PhotosReq, user: dict = Depends(current_user)):
    rec = get_history_by_id(item_id)
    if not rec:
        raise HTTPException(404, "Запись не найдена")
    if rec["user_id"] != user["id"] and not user["is_admin"]:
        raise HTTPException(403, "Это чужая запись")
    data = json.loads(rec["data_json"])
    sent = await _send(user["id"], rec["car_num"], data, req.photos or None)
    if not sent:
        raise HTTPException(502, "Не удалось отправить КП в телеграм")
    return {"sent": True}


# ── Черновик выбора фото (переход из бота) ───────────────────────────────────

@api.get("/draft/{draft_id}")
async def draft_get(draft_id: str, user: dict = Depends(current_user)):
    rec = _load_draft(draft_id, user)
    d   = rec["data"]
    preselected = d.get("_pdf_selected", d.get("chosen_photos") or pick_photos(d.get("photos", [])))
    return {
        "stage":       "photos",
        "car":         _car_payload(d),
        "photos":      [_web_photo(ref) for ref in d.get("photos", [])],
        "preselected": [_web_photo(ref) for ref in preselected],
        "car_num":     d.get("car_num"),
        "total_rub":   total_rub(d) if d.get("direction") else None,
    }


@api.post("/draft/{draft_id}/photos")
async def draft_photos(draft_id: str, req: PhotosReq, user: dict = Depends(current_user)):
    rec = _load_draft(draft_id, user)
    d   = rec["data"]
    if not req.photos:
        raise HTTPException(400, "Выберите хотя бы одно фото")
    available = {_web_photo(ref) for ref in d.get("photos", [])}
    if len(req.photos) > 10 or len(set(req.photos)) != len(req.photos) or not set(req.photos) <= available:
        raise HTTPException(400, "Выберите до 10 разных фото из этого черновика")
    if not claim_draft(draft_id):
        raise HTTPException(409, "КП уже отправляется или черновик закрыт")
    try:
        sent = await _send(rec["chat_id"], d.get("car_num", "000"), d, req.photos)
        if not sent:
            raise HTTPException(502, "Не удалось отправить КП в телеграм")
        close_draft(draft_id)
        return {"sent": True}
    finally:
        release_draft(draft_id)


# ── Настройки ────────────────────────────────────────────────────────────────

@api.get("/settings")
async def settings_get(user: dict = Depends(admin_user)):
    sections: dict[str, list] = {}
    for key, item in EDITABLE_SETTINGS.items():
        label, unit, section = item[0], item[1], item[2]
        sections.setdefault(section, []).append({
            "key": key, "label": label, "unit": unit,
            "kind": setting_kind(key), "value": get_setting(key),
            "options": [{"value": v, "label": l} for v, l in SETTING_CHOICES.get(key, [])],
        })
    return {
        "sections": [
            {"key": s, "title": SECTION_TITLES.get(s, s), "items": items}
            for s, items in sections.items()
        ],
        "rates": _rates_payload(),
    }


@api.post("/settings")
async def settings_set(req: SettingReq, user: dict = Depends(admin_user)):
    if req.key not in EDITABLE_SETTINGS:
        raise HTTPException(400, "Неизвестная настройка")

    value = req.value
    if setting_kind(req.key) == "choice":
        allowed = [v for v, _ in SETTING_CHOICES.get(req.key, [])]
        if str(value) not in allowed:
            raise HTTPException(400, "Такого варианта нет")
        set_setting(req.key, str(value))
        log.info("Настройка %s = %s (%s)", req.key, value, user["name"])
        return {"key": req.key, "value": str(value)}
    if setting_kind(req.key) == "text":
        # Стоп-слова: текст как есть, число тут не при чём
        set_setting(req.key, str(value).strip())
        return {"key": req.key, "value": str(value).strip()}

    try:
        value = float(value)
    except (TypeError, ValueError):
        raise HTTPException(400, "Значение должно быть числом")
    if req.key in ("img_count", "img_step", "img_offset"):
        value = max(0, int(value))
        if req.key in ("img_count", "img_step"):
            value = max(1, value)

    set_setting(req.key, str(value))

    # Правка курса руками = курс на сегодня
    if EDITABLE_SETTINGS[req.key][2] == "rates":
        set_setting("rates_date", _today())
        set_setting("rates_set_by", user["name"])

    return {"key": req.key, "value": str(value)}


# ── Ключ OpenRouter ──────────────────────────────────────────────────────────

async def _check_openrouter_key(key: str) -> str | None:
    """
    Спрашиваем у OpenRouter, живой ли ключ. Опечатка при вставке иначе
    всплыла бы только на следующем КП — голым чек-листом вместо комплектации.
    Возвращает текст ошибки или None.
    """
    import httpx

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(
                "https://openrouter.ai/api/v1/key",
                headers={"Authorization": f"Bearer {key}"},
            )
    except Exception:
        return "OpenRouter не ответил — проверьте ключ ещё раз через минуту"
    if resp.status_code in (401, 403):
        return "OpenRouter не принял ключ — проверьте, что скопировали его целиком"
    if resp.status_code != 200:
        return f"OpenRouter ответил ошибкой {resp.status_code}"
    return None


# Остаток денег на платных сервисах — для плашки в шапке мини-аппа.
# Сервисы спрашиваем не чаще раза в 5 минут: мини-апп открывают часто
_BALANCE_CACHE: dict = {"at": 0.0, "data": None}


async def _openrouter_left(client, key: str) -> float | None:
    if not key:
        return None
    auth = {"Authorization": f"Bearer {key}"}
    r = await client.get("https://openrouter.ai/api/v1/key", headers=auth)
    if r.status_code != 200:
        return None
    left = (r.json().get("data") or {}).get("limit_remaining")
    if left is not None:
        return float(left)          # у ключа свой лимит — он и ограничивает
    r = await client.get("https://openrouter.ai/api/v1/credits", headers=auth)
    if r.status_code != 200:
        return None
    d = r.json().get("data") or {}
    return float(d.get("total_credits") or 0) - float(d.get("total_usage") or 0)


async def _apify_left(client) -> float | None:
    from apify_mobile import token as apify_token
    tok = apify_token()
    if not tok:
        return None
    r = await client.get("https://api.apify.com/v2/users/me/limits",
                         headers={"Authorization": f"Bearer {tok}"})
    if r.status_code != 200:
        return None
    d = r.json().get("data") or {}
    limit = (d.get("limits") or {}).get("maxMonthlyUsageUsd")
    used = (d.get("current") or {}).get("monthlyUsageUsd") or 0
    return None if limit is None else float(limit) - float(used)


@api.get("/balance")
async def balance(user: dict = Depends(admin_user)):
    if _BALANCE_CACHE["data"] and time.monotonic() - _BALANCE_CACHE["at"] < 300:
        return _BALANCE_CACHE["data"]
    import httpx
    data = {"openrouter": None, "apify": None}
    async with httpx.AsyncClient(timeout=10) as client:
        for name, coro in (("openrouter", _openrouter_left(client, get_openrouter_key())),
                           ("apify", _apify_left(client))):
            try:
                value = await coro
                data[name] = None if value is None else round(value, 2)
            except Exception as e:
                log.warning("Баланс %s не получен: %s", name, e)
    _BALANCE_CACHE.update(at=time.monotonic(), data=data)
    return data


@api.get("/openrouter-key")
async def openrouter_key_get(user: dict = Depends(admin_user)):
    return openrouter_key_info()


@api.post("/openrouter-key")
async def openrouter_key_set(req: KeyReq, user: dict = Depends(admin_user)):
    key = (req.key or "").strip()
    if not key.startswith("sk-or-") or len(key) < 30 or any(c.isspace() for c in key):
        raise HTTPException(400, "Это не похоже на ключ OpenRouter — он начинается с sk-or-")
    error = await _check_openrouter_key(key)
    if error:
        raise HTTPException(400, error)
    set_openrouter_key(key)
    log.info("Ключ OpenRouter заменён из мини-аппа (%s)", user["name"])
    _BALANCE_CACHE["at"] = 0.0
    return openrouter_key_info()


@api.delete("/openrouter-key")
async def openrouter_key_delete(user: dict = Depends(admin_user)):
    delete_openrouter_key()
    log.info("Ключ OpenRouter удалён из настроек (%s)", user["name"])
    return openrouter_key_info()


@api.post("/rates")
async def rates_set(req: RatesReq, user: dict = Depends(admin_user)):
    r = get_rates()
    if r["rates_date"] == _today():
        who = f" ({r['rates_set_by']})" if r["rates_set_by"] else ""
        raise HTTPException(
            409,
            f"Курс на сегодня уже выставлен{who}: "
            f"EUR→USDT {r['rate_eur_usdt']}, USDT→₽ {r['rate_usdt_rub']}. Уточните позже.",
        )
    if req.rate_eur_usdt <= 0 or req.rate_usdt_rub <= 0:
        raise HTTPException(400, "Курс должен быть больше нуля")

    set_rates(req.rate_eur_usdt, req.rate_usdt_rub, _today(), user["name"])
    return _rates_payload()


# ── Приложение ───────────────────────────────────────────────────────────────

_bot_instance: Bot | None = None


def _bot() -> Bot | None:
    return _bot_instance


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _bot_instance
    init_db()
    cleanup_drafts()
    if TOKEN:
        try:
            _bot_instance = Bot(TOKEN)
            await _bot_instance.initialize()
        except Exception as e:
            # Телеграм временно недоступен — API всё равно должен подняться
            _bot_instance = None
            print(f"WARNING: бот не инициализирован ({e}) — КП отправляться не будет")
    else:
        print("WARNING: TELEGRAM_BOT_TOKEN не задан — КП отправляться не будет")
    if DEV_MODE:
        print(f"DEV-режим: запросы без подписи проходят как пользователь {DEV_USER_ID}")
    yield
    if _bot_instance:
        await _bot_instance.shutdown()


class AppShellStatic(StaticFiles):
    """
    Статика мини-аппа с обязательной перепроверкой.

    Без заголовка Cache-Control браузер (и особенно WebView телеграма)
    решает срок жизни файла сам и может неделями отдавать старый calc.js —
    пользователь после деплоя видит прежний интерфейс. no-cache не запрещает
    кеш, а требует спросить сервер: если файл не менялся, ответ 304 и трафика
    почти нет.
    """

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response


def create_app() -> FastAPI:
    app = FastAPI(title="AutoKP Mini App", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(api, prefix="/api")
    from webapi_client import router as client_router
    app.include_router(client_router, prefix="/api/client")

    @app.get("/k/{token}", include_in_schema=False)
    async def kp_link(token: str):
        # Ссылка номера лота в КП. Данных наружу не отдаём: она нужна
        # клиентскому боту как метка подлинности, а не человеку
        from fastapi.responses import HTMLResponse
        return HTMLResponse(
            "<!doctype html><meta charset=utf-8><title>Коммерческое предложение</title>"
            "<body style='font:16px system-ui;background:#04122e;color:#eaf2ff;"
            "display:grid;place-items:center;height:100vh;margin:0'>"
            "Коммерческое предложение по автомобилю</body>")

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    if FRONTEND_DIR.exists():
        app.mount("/", AppShellStatic(directory=str(FRONTEND_DIR), html=True), name="frontend")
    return app
