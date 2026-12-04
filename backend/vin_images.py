"""Retrieve factory renders for a Mercedes VIN from Vehicle Images v2."""

import asyncio
import logging
import os
import re

import httpx
from PIL import Image

from quote_media import save_photo


API_URL = "https://api.mercedes-benz.com/vehicle_images/v2"
VIN_PATTERN = re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b")
MERCEDES_PREFIXES = ("W1K", "W1N", "W1V", "WDB", "WDC", "WDD", "WDF", "WMX",
                     "4JG", "55S", "8AB", "9BM")
PERSPECTIVES = ("EXT330", "INT1", "EXT150", "EXT000")
MAX_IMAGE_BYTES = 8 * 1024 * 1024
log = logging.getLogger(__name__)


def extract_vin(text: str) -> str:
    labelled = re.search(
        r"(?im)^[ \t]*(?:VIN(?:/FIN)?(?:[ -](?:код|number))?|FIN|Fahrgestellnummer|"
        r"Fahrzeug-Identifizierungsnummer|Номер шасси|Номер кузова)[ \t]*[:#]?[ \t]*\n?[ \t]*"
        r"([A-HJ-NPR-Z0-9]{17})\b",
        text,
    )
    if labelled:
        return labelled[1].upper()
    candidates = set(VIN_PATTERN.findall(text.upper()))
    return next(iter(candidates)) if len(candidates) == 1 else ""


async def _download(client: httpx.AsyncClient, image_id: str) -> str:
    body = bytearray()
    async with client.stream("GET", f"{API_URL}/images/{image_id}") as response:
        response.raise_for_status()
        if not response.headers.get("content-type", "").startswith("image/"):
            raise ValueError("Vehicle Images вернул ответ без изображения")
        async for chunk in response.aiter_bytes():
            body.extend(chunk)
            if len(body) > MAX_IMAGE_BYTES:
                raise ValueError("Изображение Vehicle Images превышает лимит")
    return await asyncio.to_thread(save_photo, bytes(body))


async def add_pdf_vin_images(data: dict) -> None:
    """Fill an empty PDF gallery while keeping the quote usable on provider failure."""
    vin = data.get("vin", "")
    if data.get("photos") or not VIN_PATTERN.fullmatch(vin) or not vin.startswith(MERCEDES_PREFIXES):
        return

    key = os.getenv("MERCEDES_VEHICLE_IMAGES_KEY", "").strip()
    if not key:
        data["vin_images_status"] = "unconfigured"
        return

    photos = []
    try:
        async with asyncio.timeout(30), httpx.AsyncClient(
            headers={"x-api-key": key}, timeout=10,
        ) as client:
            response = await client.get(f"{API_URL}/vehicles/{vin}", headers={"Accept": "application/json"})
            response.raise_for_status()
            perspectives = response.json()
            if not isinstance(perspectives, dict):
                raise ValueError("Неизвестный формат Vehicle Images")
            ids = dict.fromkeys(perspectives.get(view) for view in PERSPECTIVES)
            for image_id in ids:
                if not isinstance(image_id, str) or not re.fullmatch(r"[a-fA-F0-9-]{36}", image_id):
                    continue
                try:
                    photos.append(await _download(client, image_id))
                except (httpx.HTTPError, OSError, ValueError, Image.DecompressionBombError) as exc:
                    log.warning("Не удалось загрузить рендер Mercedes (%s)", type(exc).__name__)
    except (httpx.HTTPError, ValueError, TimeoutError) as exc:
        log.warning("Не удалось получить рендеры Mercedes (%s)", type(exc).__name__)

    data["vin_images_status"] = "loaded" if photos else "unavailable"
    if photos:
        data.update(photos=photos, all_photos=photos, vin_render_photos=photos)
