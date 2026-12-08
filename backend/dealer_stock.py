"""Direct parsers for BMW Stock Locator and Porsche Finder."""

import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

import httpx
from bs4 import BeautifulSoup

from akcenta import price_in_eur


BMW_URL = re.compile(
    r"https?://(?:www\.)?bmw\.(?:(?:sk/sk-sk|cz/cs-cz|hu/hu-hu)/sl/stocklocator|de/de-de/sl/neuwagensuche)/"
    r"details?/(?P<id>[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(?=$|[/?#\s<>\])])",
    re.I,
)
PORSCHE_URL = re.compile(
    r"https?://finder\.porsche\.com/(?:sk/sk-sk|cz/cs-cz|hu/hu-hu|de/de-de)/(?:dealer/)?details/"
    r"[a-z0-9]+(?:-[a-z0-9]+)*-(?P<id>[a-z0-9]{6})(?=$|[/?#\s<>\])])",
    re.I,
)
MARKETS = {"cz": ("CZK", "Чехии"), "sk": ("EUR", "Словакии"), "hu": ("HUF", "Венгрии"),
           "de": ("EUR", "Германии")}
BMW_SEARCH_MARKETS = {"cz": ("stocklocator", "cs_CZ"), "de": ("neuwagensuche", "de_DE")}
BMW_SEARCH_BASE = "https://vehicle-selection.prod.stolo.eu-central-1.aws.bmw.cloud"
_FUEL = {
    "DIESEL": "Дизель", "GASOLINE": "Бензин", "PETROL": "Бензин",
    "ELECTRIC": "Электро", "BEV": "Электро", "HYBRID": "Гибрид", "PHEV": "Гибрид",
}


def _unique(items) -> list[str]:
    return list(dict.fromkeys(item.strip() for item in items if isinstance(item, str) and item.strip()))


def _text_price(raw) -> Decimal:
    try:
        value = Decimal(str(raw))
    except InvalidOperation as exc:
        raise ValueError("В объявлении не нашлась цена") from exc
    if not value.is_finite() or value <= 0:
        raise ValueError("В объявлении не нашлась цена")
    return value


def _year(value) -> str:
    match = re.search(r"\b(?:19|20)\d{2}\b", str(value or ""))
    return match[0] if match else ""


def _schema(soup: BeautifulSoup):
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.get_text())
        except ValueError:
            continue
        if isinstance(data, dict):
            data = data.get("@graph", [data])
        for node in data if isinstance(data, list) else []:
            if isinstance(node, dict):
                yield node


def _photos(urls) -> list[str]:
    return _unique(url for url in urls if isinstance(url, str) and url.startswith("https://"))


def _drive(value: str) -> str:
    value = value.lower()
    if "xdrive" in value:
        return "xDrive"
    if value == "all" or any(word in value for word in ("all_wheel", "allwheel", "4wd", "všetkých", "všech", "összker", "4x4")):
        return "полный"
    if value == "rear" or any(word in value for word in ("rear_wheel", "rearwheel", "zadních", "zadných", "hátsó")):
        return "задний"
    if value == "front":
        return "передний"
    return ""


def _result(make: str, title: str, amount, currency: str, *, features=(), photos=(), **specs) -> dict:
    if not title or title.casefold() == make.casefold():
        raise ValueError("Карточка автомобиля не найдена или снята с продажи")
    equipment = _unique(features)
    gallery = _photos(photos)
    return {
        "make": make, "model": re.sub(rf"^{make}\s+", "", title, flags=re.I), "title": title,
        "price_original": float(_text_price(amount)), "price_currency": currency,
        "features": equipment, "description": "\n".join(equipment),
        "photos": gallery, "all_photos": gallery, **specs,
    }


def _next_payload(soup: BeautifulSoup) -> str:
    prefix = "self.__next_f.push("
    fragments = []
    for script in soup.find_all("script"):
        raw = script.string or ""
        if raw.startswith(prefix + "[1,") and raw.endswith(")"):
            try:
                fragments.append(json.loads(raw[len(prefix):-1])[1])
            except (ValueError, IndexError):
                continue
    return "".join(fragments)


def _next_objects(payload: str, pattern: str):
    decoder = json.JSONDecoder()
    for match in re.finditer(pattern, payload):
        try:
            obj, _ = decoder.raw_decode(payload, match.end())
        except ValueError:
            continue
        yield obj


def parse_bmw_html(html: str, listing_id: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    car = next((node for node in _schema(soup) if str(node.get("sku", "")).lower() == listing_id.lower()
                and isinstance(node.get("offers"), dict)), None)
    if car is None:
        raise ValueError("BMW не вернуло карточку этого автомобиля")
    offer = car["offers"]
    vehicle = next((obj for obj in _next_objects(_next_payload(soup), r'"vehicle":(?=\{"identification":)')
                    if str(obj["identification"].get("vssId", "")).lower() == listing_id.lower()), {})
    tech = vehicle.get("technicalData", {})
    media = vehicle.get("media", {})
    images = media.get("gallery", {}).get("desktop", {}).get("images", [])
    equipment = [item.get("name") for item in vehicle.get("equipments", [])]
    if not equipment:
        equipment = [tag.get_text(" ", strip=True) for tag in soup.select(".bmw-equipment-row__label")]
    kw = car.get("vehicleEngine", {}).get("enginePower", {}).get("value")
    facts = tech.get("detailsProperties", [])
    power = next((v["value"] for f in facts if f.get("key") == "performanceCombined"
                  for v in f.get("values", []) if v.get("unit") == "PS"), None)
    drive = next((p["value"] for p in car.get("additionalProperty", [])
                  if p.get("name") in ("Typ pohonu", "Hajtástípus")), "")
    displacement = next((entry["value"].get("targetValue") for entry in vehicle.get("dimensions", [])
                         if entry.get("key") == "C_HUBRAUM"), None)
    return _result(
        "BMW", car["name"], offer.get("price"), offer.get("priceCurrency"),
        features=equipment, photos=[entry.get("viewImage") for entry in images] or [car.get("image")],
        year=_year(car.get("productionDate")),
        mileage=vehicle.get("usedCar", {}).get("mileage"),
        color=car.get("color"), interior_color=car.get("vehicleInteriorColor"),
        fuel=_FUEL.get(tech.get("baseFuelType") or car.get("fuelType"), car.get("fuelType", "")),
        gearbox="Автомат" if tech.get("transmission") == "AUTOMATIC" else car.get("vehicleTransmission", ""),
        power_hp=power or (round(float(kw) * 1.35962) if kw else None),
        engine_l=round(float(displacement) / 1000, 1) if displacement else None,
        drive=_drive(f"{car['name']} {drive}"),
    )


def parse_bmw_search(payload: dict, listing_id: str, language: str) -> dict:
    car = next((hit["vehicle"] for hit in payload.get("hits", [])
                if str(hit.get("vehicle", {}).get("vssId", "")).lower() == listing_id.lower()), None)
    if car is None:
        raise ValueError("BMW не вернуло карточку этого автомобиля")
    spec = car["vehicleSpecification"]
    model = spec["modelAndOption"]
    tech = spec["technicalAndEmission"]["technicalData"]
    equipment = model["equipments"]
    price = car["price"]
    offers = {entry["offerGrossPrice"] for entry in car.get("offering", {}).get("offerPrices", {}).values()
              if entry.get("offerGrossPrice")}
    if len(offers) > 1:
        raise ValueError("BMW вернуло разные цены дилеров. Нужна однозначная цена предложения.")
    if language == "de_DE" and not offers:
        raise ValueError("BMW не вернуло действующую цену предложения")
    images = car.get("media", {}).get("cosyImages", {})
    image_keys = (
        "exteriorImage-null", "exterior360ViewImage-50", "exterior360ViewImage-130",
        "exterior360ViewImage-210", "exterior360ViewImage-310", "interiorImage-null",
    )
    production = car["ordering"].get("productionData", {})
    return _result(
        "BMW", "BMW " + model["model"]["modelName"], next(iter(offers), price.get("grossSalesPrice")),
        price.get("listPriceCurrency"),
        photos=[images.get(key) for key in image_keys],
        features=[entry.get("name", {}).get(language) for entry in equipment.values()
                  if entry.get("displayType") == "IN_MARKET_VISIBLE" and entry.get("type") == "OPTION"],
        color=next((entry.get("name", {}).get(language) for entry in equipment.values()
                    if entry.get("type") == "COLOR"), ""),
        interior_color=next((entry.get("name", {}).get(language) for entry in equipment.values()
                             if entry.get("ucpType") == "fabric"), ""),
        year=_year(production.get("productionDate")),
        fuel=_FUEL.get(model.get("baseFuelType"), ""),
        gearbox="Автомат" if model.get("transmission") == "AUTOMATIC" else "",
        engine_l=round(tech["cylinderCapacity"]["l"], 1) if tech.get("cylinderCapacity", {}).get("l") else None,
        power_hp=(tech.get("powerCombined") or tech.get("power") or {}).get("PS"),
        drive=_drive(model.get("marketingDriveType") or "") or _drive(model.get("driveType") or ""),
    )


def parse_porsche_html(html: str, currency: str, listing_id: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    if soup.title and soup.title.get_text(strip=True) == "Vercel Security Checkpoint":
        raise ValueError("Porsche Finder заблокировал загрузку с этого сервера")
    main = soup.find("main") or soup
    car = next((node for node in _schema(soup) if isinstance(node.get("offers"), dict)
                and (node.get("brand") or {}).get("name") == "Porsche"), {})
    offer = car.get("offers", {})
    heading = main.find("h1")
    title = heading.get_text(" ", strip=True) if heading else ""
    if not title.lower().startswith("porsche "):
        raise ValueError("Porsche Finder не вернул карточку автомобиля")
    canonical = soup.select_one('link[rel="canonical"]')
    if canonical and not canonical.get("href", "").rstrip("/").lower().endswith("-" + listing_id.lower()):
        raise ValueError("Porsche Finder вернул карточку другого автомобиля")
    payload = _next_payload(soup)
    meta = next((obj for obj in _next_objects(payload, r'"meta":(?=\{"title":)')
                 if str(obj.get("detailsUrl", "")).rstrip("/").lower().endswith("-" + listing_id.lower())), {})
    text = main.get_text(" ", strip=True)
    symbol = {"CZK": r"Kč|CZK", "HUF": r"Ft|HUF", "EUR": r"€|EUR"}[currency]
    # Use the first retail price, before financing and equipment sections.
    price_match = re.search(rf"(\d(?:[\d .\u00a0\u202f]*\d)?(?:,\d{{1,2}})?)\s*(?:{symbol})(?!\w)", text)
    amount = offer.get("price") or meta.get("priceValue")
    if not amount and price_match:
        amount = re.sub(r"[.\s]", "", price_match[1]).replace(",", ".")
    facts = {dt.get_text(" ", strip=True).casefold(): dd.get_text(" ", strip=True)
             for dt in main.find_all("dt") if (dd := dt.find_next_sibling("dd"))}

    def fact(*labels: str) -> str:
        return next((facts[key] for key in labels if key in facts), "")

    mileage = car.get("mileageFromOdometer", {}).get("value")
    if mileage is None and isinstance(meta.get("mileage"), dict):
        mileage = meta["mileage"].get("value")
    if mileage is None:
        digits = re.sub(r"\D", "", fact("počet ujetých kilometrů", "počet najazdených kilometrov", "futásteljesítmény"))
        mileage = int(digits) if digits else None
    engine = car.get("vehicleEngine", {})
    raw_fuel = engine.get("fuelType") or meta.get("engineType") or fact("motor", "palivo", "üzemanyag")
    fuel = next((ru for roots, ru in (
        (("elektr", "electric"), "Электро"), (("benz", "petrol", "gasoline"), "Бензин"),
        (("diesel", "nafta", "dízel"), "Дизель"), (("hybrid", "hibrid"), "Гибрид"),
    ) if any(root in raw_fuel.lower() for root in roots)), raw_fuel)
    power = re.search(r"(\d{2,4})\s*kW\s*/\s*(\d{2,4})\s*(?:PS|HP|LE|koní|koni|k)\b", text, re.I)
    kw = engine.get("enginePower", {}).get("value") or meta.get("enginePower")
    equipment = next(_next_objects(payload, r'"equipment":(?=\{"importantEquipmentOptions":)'), {})
    features = [item.get("name") for group in equipment.get("specialEquipment", [])
                for item in group.get("items", [])]
    if not features:
        features = [item.get("label") for item in equipment.get("importantEquipmentOptions", [])]
    gallery = next(_next_objects(payload, r'"gallery":(?=\{"imagesType":)'), {})
    groups = next(_next_objects(payload, r'"images":(?=\{"exterior":)'), {})
    gallery_items = [
        item for key in ("exterior", "interior", "highlights", "other")
        for item in groups.get(key, {}).get("images", [])
    ] or gallery.get("images", [])
    images = []
    for item in gallery_items:
        image_id = item.get("id", "")
        if not re.fullmatch(r"[0-9a-f-]{36}", image_id, re.I):
            continue
        if gallery.get("imagesType") == "rendered":
            images.append(f"https://s.images.finder.porsche.com/{image_id}?width=1280&format=jpg")
        else:
            images.append(f"https://images.finder.porsche.com/{image_id}/1280")
    og_image = soup.select_one('meta[property="og:image"]')
    if not images:
        images = [car.get("image") or (og_image.get("content") if og_image else None)]
    gearbox = car.get("vehicleTransmission") or meta.get("transmission") or fact("převodovka", "prevodovka", "sebességváltó")
    cylinder_capacity = meta.get("engineDisplacement")
    return _result(
        "Porsche", title, amount, offer.get("priceCurrency") or meta.get("priceCurrency") or currency,
        photos=images, features=features, mileage=mileage,
        year=(_year(car.get("productionDate")) or _year(meta.get("productionDate"))
              or _year(car.get("vehicleModelDate")) or _year(meta.get("modelYear"))
              or _year(car.get("dateVehicleFirstRegistered") or fact(
                  "datum první registrace", "dátum prvej registrácie", "első forgalomba helyezés"
              ))),
        fuel=fuel, color=car.get("color") or fact("barva exteriéru", "farba exteriéru", "külső szín"),
        interior_color=car.get("vehicleInteriorColor") or fact("barva interiéru", "farba interiéru", "belső tér szín"),
        power_hp=int(power[2]) if power else (round(float(kw) * 1.35962) if kw else None),
        drive=_drive(str(car.get("driveWheelConfiguration") or meta.get("drivetrain")
                         or fact("pohon", "hajtáslánc", "hajtás"))),
        gearbox="Автомат" if gearbox.lower().startswith("automat") else gearbox,
        engine_l=round(cylinder_capacity / 1000, 1) if isinstance(cylinder_capacity, (int, float)) else None,
    )


def _porsche_browser_html(url: str) -> str:
    chrome = (os.getenv("CHROME_BIN") or shutil.which("google-chrome") or shutil.which("chromium")
              or r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    args = [chrome, "--headless", "--disable-gpu", "--no-first-run"]
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        args.append("--no-sandbox")
    with tempfile.TemporaryDirectory(prefix="autokp_porsche_", ignore_cleanup_errors=True) as profile:
        try:
            result = subprocess.run(
                [*args, f"--user-data-dir={profile}", "--dump-dom", url],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=25, check=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("Не удалось открыть Porsche Finder в Chrome") from exc
    return result.stdout.decode("utf-8", errors="replace")


async def scrape_stock(url: str, source: str) -> dict:
    pattern = BMW_URL if source == "bmw_stock" else PORSCHE_URL
    match = pattern.match(url)
    if not match:
        raise ValueError("Нужна прямая ссылка на карточку автомобиля")
    address = match[0]
    locale = urlsplit(address).path.split("/")[1]
    country = locale.rsplit("-", 1)[-1].lower()
    currency, origin = MARKETS[country]
    async with httpx.AsyncClient(timeout=12, follow_redirects=True) as client:
        if source == "bmw_stock" and country in BMW_SEARCH_MARKETS:
            catalogue, language = BMW_SEARCH_MARKETS[country]
            site = f"https://www.bmw.{country}"
            config = await client.get(f"{site}/{locale}/sl/{catalogue}/_jcr_content/stocklocator.config.json")
            config.raise_for_status()
            public_key = config.json()["config"]["general"]["dataService"]["apiKey"]
            response = await client.post(
                f"{BMW_SEARCH_BASE}/vehiclesearch/search/{locale}/{catalogue}", params={"maxResults": 1},
                headers={"x-api-key": public_key, "Origin": site},
                json={"searchContext": [{"vssIds": {"value": [match["id"]]}}]},
            )
            response.raise_for_status()
            data = parse_bmw_search(response.json(), match["id"], language)
        else:
            response = await client.get(address)
            if source == "porsche_finder" and (
                response.status_code in (403, 429) or "Vercel Security Checkpoint" in response.text[:1000]
            ):
                html = await asyncio.to_thread(_porsche_browser_html, address)
            else:
                response.raise_for_status()
                html = response.text
            data = (parse_bmw_html(html, match["id"]) if source == "bmw_stock"
                    else parse_porsche_html(html, currency, match["id"]))
    data["price_eur"], data["fx_quote"] = await price_in_eur(
        Decimal(str(data["price_original"])), data["price_currency"]
    )
    return {**data, "source": source, "kp_country": origin}
