"""
Сборка и отправка КП в Telegram — общее для бота и веб-API.
"""
import io
import asyncio
import logging
import os
import re

import httpx
from telegram import InputFile, InputMediaPhoto
from telegram.error import TelegramError
from telegram_menu import main_keyboard
from quote_media import PREFIX as LOCAL_PHOTO_PREFIX, photo_path

from ai import build_options, build_title, selected_model
from calc import CITY_DESTINATIONS, calc_minsk, total_rub, util_is_reduced
from kp import brand_candidates, build_kp_parts
from storage import (get_brand_emoji, get_float, get_optional, get_setting,
                     new_snapshot_token, save_snapshot)

CONTACT = "@Aleksandr_Montaro"

# Опции берём все, что есть у машины: сколько поместится — решит лимит подписи

log = logging.getLogger("autokp.kp")


def delivery_for(d: dict) -> str:
    """Срок доставки: у ЕС-МСК свой, остальные направления идут по общему."""
    key = {
        "msk": "kp_delivery_msk", "bishkek": "kp_delivery_bishkek",
        "bishkek_city": "kp_delivery_bishkek",
    }.get(d.get("direction"), "kp_delivery")
    return get_setting(key) or ""


def _telegram_photo(url: str) -> str:
    """
    Ссылка на фото для Telegram: покрупнее и обязательно jpeg.

    В мини-аппе галерею листают с телефона, поэтому в выборе фото остаются
    лёгкие превью, а клиенту уходит крупный кадр: mobile.de отдаёт до
    1600x1200 вместо 640x480, autoscout24 — до 1600 вместо 1280. Telegram
    всё равно ужмёт до 1280 по длинной стороне, но из 640 он крупнее не
    сделает — оттуда и мыло.

    webp Telegram фотографией не принимает — подменяем на jpeg. Старые
    записи в истории тоже проходят через эту функцию и чинятся на лету.
    """
    if url.endswith(".webp") and "autoscout24" in url:
        url = url[: -len(".webp")] + ".jpg"
    if "classistatic.de" in url:
        url = re.sub(r"rule=mo-\d+\.jpg", "rule=mo-1600.jpg", url)
    elif "pictures.autoscout24" in url:
        url = re.sub(r"/\d{3,4}x\d{3,4}\.jpg", "/1600x1200.jpg", url)
    return url


def pick_photos(all_photos: list[str]) -> list[str]:
    """
    Фото для КП с шагом: подряд идущие кадры — это почти всегда экстерьер,
    поэтому берём каждое N-е, чтобы в подборку попал и салон.
    Если фото в объявлении мало — добираем оставшиеся подряд.
    """
    if not all_photos:
        return []
    offset = int(get_float("img_offset", 0))
    count  = int(get_float("img_count", 6)) or 6
    step   = max(1, int(get_float("img_step", 2)))

    # Первое фото объявления — главное, оно же обложка альбома: даже если
    # выборка идёт со смещением, начинаем с него
    idxs = list(range(offset, len(all_photos), step))[:count]
    if idxs and idxs[0] != 0:
        idxs = [0] + idxs[: count - 1]
    if len(idxs) < count:
        for i in range(offset, len(all_photos)):
            if i not in idxs:
                idxs.append(i)
            if len(idxs) >= count:
                break
        idxs.sort()
    return [all_photos[i] for i in idxs]


def snapshot_url(token: str) -> str:
    base = (os.getenv("WEB_APP_URL") or "https://montaro.site").rstrip("/")
    return f"{base}/k/{token}"


async def build_captions(
    d: dict, car_num: int | str, contact: str = CONTACT, lot_url: str | None = None,
) -> tuple[list[str], list[str]]:
    """
    Текст КП частями: одна — если всё влезло в подпись к фото, иначе две.
    Возвращает (с премиум-эмодзи, без них) — второй набор нужен как запасной,
    если Telegram откажется принять custom emoji.
    """
    model = selected_model()
    options, d["kp_title"] = await asyncio.gather(build_options(d, model), build_title(d, model))
    d["kp_options"] = options
    total   = total_rub(d)

    # Сначала пробуем составную марку («Alfa Romeo»), потом одно слово
    title_for_brand = d.get("title") or f"{d.get('make', '')} {d.get('model', '')}"
    rec = None
    for cand in brand_candidates(title_for_brand):
        rec = get_brand_emoji(cand)
        if rec:
            break
    fallback = (rec or {}).get("emoji") or "🚗"
    price_emoji_id  = get_optional("price_emoji_id")
    lot_emoji_id    = get_optional("lot_emoji_id")
    lot_fallback    = get_optional("lot_emoji") or "🏷"
    order_emoji_id  = get_optional("order_emoji_id")
    order_fallback  = get_optional("order_emoji") or "✈️"
    header_emoji_id = get_optional("header_emoji_id")
    header_fallback = get_optional("header_emoji") or "🇪🇺"

    # Льготный утиль положен не всякой машине — от этого зависит подпись под ценой
    reduced = util_is_reduced(d)
    # Страна и срок доставки — из настроек: от объявления они не зависят
    country  = d.get("kp_country") or get_setting("kp_country") or ""
    delivery = delivery_for(d)

    with_emoji = build_kp_parts(
        d, total, options, car_num, contact,
        brand_emoji_id=(rec or {}).get("custom_emoji_id"),
        brand_emoji_fallback=fallback,
        price_emoji_id=price_emoji_id,
        header_emoji_id=header_emoji_id,
        header_emoji_fallback=header_fallback,
        util_reduced=reduced,
        country=country,
        delivery=delivery,
        lot_emoji_id=lot_emoji_id,
        lot_emoji_fallback=lot_fallback,
        order_emoji_id=order_emoji_id,
        order_emoji_fallback=order_fallback,
        lot_url=lot_url,
    )
    plain = build_kp_parts(
        d, total, options, car_num, contact,
        brand_emoji_fallback=fallback,
        header_emoji_fallback=header_fallback,
        util_reduced=reduced,
        country=country,
        delivery=delivery,
        lot_emoji_fallback=lot_fallback,
        order_emoji_fallback=order_fallback,
        lot_url=lot_url,
    )
    return with_emoji, plain


async def send_kp(
    bot,
    chat_id: int,
    car_num: int | str,
    d: dict,
    photos: list[str] | None = None,
    contact: str = CONTACT,
    *,
    menu_admin: bool | None = None,
) -> dict | None:
    """
    Отправляет КП: текст подписью к первому фото + альбом.
    photos=None — выбрать автоматически (с шагом); иначе берём переданный список
    (так приходит выбор из мини-аппа).

    Комплектация может не влезть в подпись — тогда её хвост вместе с ценой
    и контактами уходит следующим сообщением.
    Возвращает данные для последующей замены фото или None, если фото не было.
    """
    token = new_snapshot_token()
    all_photos = d.get("photos", []) or []
    chosen = [_telegram_photo(u) for u in (pick_photos(all_photos) if photos is None else photos)]
    local = {ref: path for ref in chosen if ref in all_photos and (path := photo_path(ref)) and path.is_file()}
    chosen = [ref for ref in chosen if not ref.startswith(LOCAL_PHOTO_PREFIX) or ref in local]
    d["kp_has_vin_renders"] = bool(set(chosen).intersection(d.get("vin_render_photos", [])))
    parts, parts_plain = await build_captions(d, car_num, contact, lot_url=snapshot_url(token))
    caption, caption_plain = parts[0], parts_plain[0]
    rest, rest_plain = parts[1:], parts_plain[1:]

    # Снимок пишем до отправки: если Telegram упадёт на альбоме, КП всё равно
    # уйдёт текстом со ссылкой, и ссылка должна вести на существующий снимок
    try:
        total = total_rub(d)
        if d.get("direction") in CITY_DESTINATIONS:
            c = calc_minsk(d)
            d.update(kp_price_eur=c["m"], kp_rub_per_eur=c["n"] * c["p"])
        save_snapshot(
            token, car_num, d.get("direction", ""), round((total or 0) / 1000) * 1000,
            data=d, options=d["kp_options"],
            photos={"chosen": chosen, "all": [_telegram_photo(u) for u in all_photos]},
        )
    except Exception as exc:
        log.error("Снимок КП #%s не сохранён: %s", car_num, exc)

    async def _send_rest(texts: list[str]) -> None:
        """Продолжение КП отдельными сообщениями — с тем же запасным вариантом."""
        for i, text in enumerate(texts):
            try:
                await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
            except Exception as exc:
                log.warning("Продолжение КП не ушло (%s), пробую без премиум-эмодзи", exc)
                await bot.send_message(
                    chat_id=chat_id, text=rest_plain[i], parse_mode="HTML"
                )

    async def _restore_menu() -> None:
        if menu_admin is None or chat_id <= 0:
            return
        try:
            await bot.send_message(chat_id=chat_id, text="Можно начать новый расчёт.",
                                   reply_markup=main_keyboard(menu_admin))
        except TelegramError:
            log.warning("Не удалось вернуть клавиатуру после КП #%s", car_num, exc_info=True)

    async def _download_photos(urls: list[str]) -> list[bytes]:
        """Скачивает фотографии локально на сервер, если Telegram не может их забрать сам."""
        downloaded = []
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
            for u in urls:
                try:
                    if u in local:
                        downloaded.append(local[u].read_bytes())
                        continue
                    resp = await client.get(u)
                    if resp.status_code == 200 and resp.content:
                        downloaded.append(resp.content)
                    else:
                        log.warning("Не удалось скачать фото %s: статус %s", u, resp.status_code)
                except Exception as exc:
                    log.warning("Ошибка при скачивании фото %s: %s", u, exc)
        return downloaded

    async def _send(text: str) -> list[int]:
        media = [InputFile(local[ref].read_bytes(), filename="car.jpg", attach=len(chosen) > 1) if ref in local else ref
                 for ref in chosen]
        if len(chosen) == 1:
            msg = await bot.send_photo(
                chat_id=chat_id, photo=media[0], caption=text, parse_mode="HTML"
            )
            return [msg.message_id]
        media = [InputMediaPhoto(media=item) for item in media]
        media[0] = InputMediaPhoto(media=media[0].media, caption=text, parse_mode="HTML")
        msgs = await bot.send_media_group(chat_id=chat_id, media=media)
        return [m.message_id for m in msgs]

    async def _send_bytes(text: str) -> list[int]:
        """Отправка скачанных байтов напрямую в Telegram, если ссылки не открываются сервером TG."""
        buffers = await _download_photos(chosen)
        if not buffers:
            raise RuntimeError("Не удалось скачать ни одну фотографию для отправки")
        if len(buffers) == 1:
            bio = io.BytesIO(buffers[0])
            bio.name = "car.jpg"
            msg = await bot.send_photo(
                chat_id=chat_id, photo=bio, caption=text, parse_mode="HTML"
            )
            return [msg.message_id]
        media = []
        for i, b in enumerate(buffers):
            bio = io.BytesIO(b)
            bio.name = f"car_{i}.jpg"
            if i == 0:
                media.append(InputMediaPhoto(media=bio, caption=text, parse_mode="HTML"))
            else:
                media.append(InputMediaPhoto(media=bio))
        msgs = await bot.send_media_group(chat_id=chat_id, media=media)
        return [m.message_id for m in msgs]

    if not chosen:
        try:
            await bot.send_message(chat_id=chat_id, text=caption, parse_mode="HTML")
        except Exception:
            await bot.send_message(chat_id=chat_id, text=caption_plain, parse_mode="HTML")
        await _send_rest(rest)
        await _restore_menu()
        return None

    try:
        photo_msg_ids = await _send(caption)
    except Exception as first:
        err_str = str(first)
        log.warning("КП не ушло по URL ссылке (%s), проверяем причину", first)

        is_download_err = any(k in err_str.lower() for k in ("webpage_curl_failed", "failed to get http url content"))

        if is_download_err:
            # Telegram не смог скачать фото по ссылке — скачиваем локально и шлём байтами
            log.info("Telegram не смог забрать фото по URL (%s), скачиваем и шлём файлами напрямую", first)
            try:
                photo_msg_ids = await _send_bytes(caption)
            except Exception as e_bytes:
                log.warning("Отправка байтами с эмодзи не удалась (%s), пробуем обычным текстом", e_bytes)
                try:
                    photo_msg_ids = await _send_bytes(caption_plain)
                except Exception as e_final:
                    log.error("Отправка байтами не удалась (%s), шлём текстом без фото", e_final)
                    await bot.send_message(chat_id=chat_id, text=caption_plain, parse_mode="HTML")
                    photo_msg_ids = []
        else:
            # Возможно дело в премиум-эмодзи или альбоме
            try:
                caption = caption_plain
                photo_msg_ids = await _send(caption)
            except Exception as second:
                log.warning("Альбом по ссылке не ушёл (%s), пробуем скачать и отправить байтами", second)
                try:
                    photo_msg_ids = await _send_bytes(caption)
                except Exception as third:
                    log.warning("Отправка альбома байтами не удалась (%s), пробуем одним фото", third)
                    try:
                        msg = await bot.send_photo(
                            chat_id=chat_id, photo=chosen[0], caption=caption, parse_mode="HTML"
                        )
                        photo_msg_ids = [msg.message_id]
                    except Exception as fourth:
                        log.error("Все попытки отправить с фото исчерпаны (%s), шлём текстом", fourth)
                        await bot.send_message(chat_id=chat_id, text=caption, parse_mode="HTML")
                        photo_msg_ids = []

    await _send_rest(rest)
    await _restore_menu()

    return {
        "chat_id":       chat_id,
        "photo_msg_ids": photo_msg_ids,
        "used_photos":   list(chosen),      # показаны сейчас (меняется при замене)
        "shown_photos":  set(chosen),       # все, что вообще показывались
        "all_photos":    all_photos,        # вся галерея
        "caption":       caption,           # сохраняем при замене первого фото
        "caption_idx":   0,                 # какое фото несёт подпись
    }
