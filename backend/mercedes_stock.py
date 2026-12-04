"""Direct parser for Mercedes-Benz Germany new-car stock listings."""

import asyncio
import json
import re
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qs, urlsplit

import httpx
from bs4 import BeautifulSoup

from scraper import normalise_fuel, normalise_gearbox, parse_engine_litres


MERCEDES_URL = re.compile(
    r"https?://(?:www\.)?mercedes-benz\.de/passengercars/buy/new-car/product\.html/"
    r"(?P<id>[a-z0-9]{6,20})(?=$|[/?#\s<>\])])", re.I,
)
PAGE = "https://www.mercedes-benz.de/passengercars/buy/new-car/product.html/"
PRICE = "https://eu.api.oneweb.mercedes-benz.com/commerce/pls/public/v6/ncos/markets/DE/prices/"
PRICE_HEADERS = {"consumer-id": "PRODUCT_DETAIL", "ppdwc-version": "4.23.0"}
_DRIVE = {"FWD": "передний", "RWD": "задний", "AWD": "полный", "4WD": "полный"}
_COLORS = {"Weiß": "белый", "Schwarz": "чёрный", "Grau": "серый", "Silber": "серебристый",
           "Blau": "синий", "Rot": "красный", "Grün": "зелёный", "Braun": "коричневый"}


def _product_data(html: str, listing_id: str) -> dict:
    decoder = json.JSONDecoder()
    for script in BeautifulSoup(html, "html.parser").find_all("script"):
        text = script.string or ""
        if '"preloadedData"' not in text or '"productDetail"' not in text or " = " not in text:
            continue
        try:
            component, _ = decoder.raw_decode(text.split(" = ", 1)[1].lstrip())
        except ValueError:
            continue
        product = component.get("preloadedData", {}).get("productDetail")
        if product and product.get("identification", {}).get("code") == listing_id:
            return product
    raise ValueError("Mercedes-Benz не вернул карточку автомобиля. Проверьте, доступно ли объявление.")


def parse_purchase_price(payload: dict, listing_id: str) -> float:
    if payload.get("id") != listing_id or payload.get("currency") != "EUR" or payload.get("taxProfile") != "GROSS":
        raise ValueError("Mercedes-Benz не вернул полную цену автомобиля в евро.")
    try:
        amount = Decimal((payload.get("purchasePrice") or {}).get("amount", ""))
        if not amount.is_finite() or amount <= 0:
            raise ValueError
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("Mercedes-Benz не вернул полную цену автомобиля в евро.") from exc
    return float(amount)


def _gallery(product: dict) -> list[str]:
    images = product.get("images", {})
    # The exterior array is usually a 36-frame turntable. Keep one frame per 45°.
    exterior = images.get("exterior") or []
    if len(exterior) > 12:
        exterior = [exterior[i * len(exterior) // 8] for i in range(8)]
    gallery = {}
    for photo in [images.get("default") or {}, *exterior, *(images.get("interior") or [])]:
        url = photo.get("url", "")
        parsed = urlsplit(url)
        if parsed.scheme == "https" and parsed.hostname == "media.oneweb.mercedes-benz.com":
            query = parse_qs(parsed.query)
            key = (parsed.path, tuple(query.get("q", [])), tuple(query.get("POV", [])))
            gallery.setdefault(key, url)
    return list(gallery.values())


def parse_mercedes_html(html: str, listing_id: str) -> dict:
    product = _product_data(html, listing_id)
    model = product.get("vehicleModel", {})
    name = model.get("name")
    if not name:
        raise ValueError("В карточке Mercedes-Benz не нашлось названия автомобиля.")
    make = (model.get("brand") or {}).get("value") or "Mercedes-Benz"
    title = name if name.casefold().startswith(make.casefold() + " ") else f"{make} {name}"
    technical = product.get("technicalInformation", {})
    engine = technical.get("engine", {})
    power = engine.get("power", {})
    capacity = (engine.get("capacity") or {}).get("value")
    fuel = (engine.get("fuelType") or {}).get("formattedValue") or product.get("engineType", "")
    drive = (engine.get("typeOfPropulsion") or {}).get("value")
    transmission = (technical.get("transmission") or {}).get("transmissionCategory") or {}
    stock = product.get("stock") or {}
    year = re.match(r"(\d{4})-\d{2}-\d{2}", stock.get("productionDate") or "")
    color = product.get("color") or {}
    features = list(dict.fromkeys(filter(None, [
        *(item.get("label") for item in (product.get("characteristics") or {}).get("highlights", [])),
        *(item.get("name") for item in product.get("carEquipments", [])),
    ])))
    photos = _gallery(product)
    return {
        "source": "mercedes_stock", "make": make, "model": name, "title": title,
        "year": year[1] if year else "", "mileage": None,
        "fuel": normalise_fuel(fuel), "drive": _DRIVE.get(drive, ""),
        "gearbox": normalise_gearbox(transmission.get("formattedValue") or ""),
        "power_hp": (power.get("combinedHp") or power.get("combustionHp") or {}).get("value"),
        "engine_l": parse_engine_litres(f"{capacity} ccm") if capacity else None,
        "color": _COLORS.get(color.get("group"), color.get("text", "")),
        "interior_color": (product.get("upholstery") or {}).get("text", ""),
        "features": features, "description": "\n".join(features),
        "photos": photos, "all_photos": photos, "kp_country": "Германии",
    }


async def scrape_mercedes(url: str) -> dict:
    match = MERCEDES_URL.match(url)
    if not match:
        raise ValueError("Нужна ссылка на новый автомобиль в Mercedes-Benz Store.")
    listing_id = match["id"].upper()
    async with httpx.AsyncClient(timeout=12, follow_redirects=True) as client:
        page, price = await asyncio.gather(
            client.get(PAGE + listing_id),
            client.get(PRICE + listing_id, params={"customerType": "B2C", "language": "de"}, headers=PRICE_HEADERS),
        )
    if page.status_code in (403, 429):
        raise ValueError("Mercedes-Benz ограничил загрузку карточки с этого сервера.")
    page.raise_for_status()
    data = parse_mercedes_html(page.text, listing_id)
    if not price.is_success:
        raise ValueError("Mercedes-Benz не вернул актуальную цену автомобиля.")
    try:
        amount = parse_purchase_price(price.json(), listing_id)
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("Mercedes-Benz не вернул актуальную цену автомобиля.") from exc
    return {**data, "price_eur": amount, "price_original": amount, "price_currency": "EUR"}
