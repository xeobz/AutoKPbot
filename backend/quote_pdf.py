"""Read vehicle configuration PDFs into the normal quote data format."""

import logging
import re
from decimal import Decimal

import fitz

from quote_media import MAX_PHOTOS, save_photo
from vin_images import extract_vin


MAX_PDF_BYTES = 15 * 1024 * 1024
MAX_PAGES = 40
_PRICE_LABEL = r"(?:Fahrzeugpreis\s*\(inkl\.\s*(?:USt|MwSt)\.\)|Gesamtpreis|Total (?:vehicle )?price|Итоговая цена)"
_EURO_AMOUNT = r"(?<!\d)(\d{1,3}(?:[. \u00a0\u202f]\d{3})+|\d+)(?:,(\d{2}))?\s*(?:€|EUR)"
_OPTION_CODE = re.compile(r"\s*\(((?:SA|SC|PC|PS|LU|AU)-[\w#]+)\)")
_EQUIPMENT_HEADINGS = {
    "ohne Aufpreis", "Exterieur", "Interieur", "Multimedia", "Varianten",
    "Assistenzsysteme & Sicherheit", "Antrieb & Fahrwerk", "Gewählte Ausstattungen",
}
log = logging.getLogger(__name__)


def _amount(match: re.Match) -> Decimal:
    digits = re.sub(r"\D", "", match[1])
    return Decimal(f"{digits}.{match[2] or '00'}")


def _price(pages: list[str]) -> float | None:
    for page in pages:
        for label in re.finditer(_PRICE_LABEL, page, flags=re.I):
            tail = page[label.end():]
            immediate = re.match(r"\s*(?:\[\d+\])?\s*:?\s*" + _EURO_AMOUNT, tail, flags=re.I)
            if immediate and _amount(immediate) > 0:
                return float(_amount(immediate))
            # Mercedes places the cover price after the online-code instructions.
            if page == pages[0] and re.search(r"OnlineCode", tail, re.I):
                amounts = list(re.finditer(_EURO_AMOUNT, tail, flags=re.I))
                if len(amounts) == 1 and _amount(amounts[0]) > 0:
                    return float(_amount(amounts[0]))
    return None


def _equipment(text: str) -> tuple[list[str], str, str]:
    equipment_start = re.search(r"(?m)^\s*(?:Serienausstattung|Gewählte Ausstattungen)\s*$", text)
    if not equipment_start:
        return [], "", ""
    section = re.split(_PRICE_LABEL, text[equipment_start.end():], maxsplit=1, flags=re.I)[0]
    features = []
    selected = []
    colors = {}
    previous = 0
    for option in _OPTION_CODE.finditer(section):
        lines = section[previous:option.start()].strip().splitlines()
        previous = option.end()
        # Skip invoice amounts, section headings and recurring page headers.
        name = " ".join(line.strip() for line in lines[-2:] if line.strip()
                        and "€" not in line and line.strip() not in _EQUIPMENT_HEADINGS)
        if not name or len(name) > 155:
            continue
        if "Gewählte Ausstattungen" in section[:option.start()]:
            selected.append(name)
        else:
            features.append(name)
        code = option[1][:2]
        if code in ("LU", "AU"):
            colors[code] = name
    return list(dict.fromkeys(selected + features)), colors.get("LU", ""), colors.get("AU", "")


def _bmw_equipment(text: str) -> tuple[list[str], str, str]:
    options = {}
    section = re.split(r"(?mi)^Technische Daten[ \t]*$", text, maxsplit=1)[0]
    for match in re.finditer(r"(?m)^([^\n]+?)[ \t]*(?:\n[ \t]*)?\(((?:S|P|F)[A-Z0-9]{4})\)[ \t]*$", section):
        name, code = match.groups()
        name = name.strip()
        if name and not name.startswith("BMW Service Inclusive"):
            options.setdefault(code, name)
    color = next((name for code, name in options.items() if code.startswith("P")), "")
    interior = next((name for code, name in options.items() if code.startswith("F")), "")
    return list(options.values()), color, interior


def _photos(document: fitz.Document) -> list[str]:
    seen = set()
    photos = []
    for page in document:
        masks = {row[0]: row[1] for row in page.get_images()}
        for image in page.get_image_info(hashes=True, xrefs=True):
            xref, width, height = image["xref"], image["width"], image["height"]
            if (not xref or min(width, height) < 90 or width * height > 24_000_000
                    or width == height and width <= 500 or image["digest"] in seen):
                continue
            seen.add(image["digest"])
            try:
                mask = masks.get(xref)
                if mask:
                    pix = fitz.Pixmap(document, xref)
                    pixels = fitz.Pixmap(pix, fitz.Pixmap(document, mask)).tobytes("png")
                else:
                    pixels = document.extract_image(xref)["image"]
                photos.append(save_photo(pixels))
            except (ValueError, RuntimeError, OSError, KeyError):
                log.warning("Пропущено изображение PDF на странице %s", page.number + 1)
            if len(photos) == MAX_PHOTOS:
                return photos
    return photos


def parse_quote_pdf(data: bytes) -> dict:
    if not data or len(data) > MAX_PDF_BYTES:
        raise ValueError("Поддерживаются PDF размером до 15 МБ")
    try:
        document = fitz.open(stream=data, filetype="pdf")
    except (RuntimeError, ValueError) as exc:
        raise ValueError("Не удалось открыть PDF") from exc
    with document:
        if document.needs_pass:
            raise ValueError("Пришлите PDF без пароля")
        if not 0 < len(document) <= MAX_PAGES:
            raise ValueError("Поддерживаются PDF длиной до 40 страниц")
        pages = [page.get_text().replace("\xad", "") for page in document]
        text = "\n".join(pages)
        if not text.strip():
            raise ValueError("В PDF нет текстового слоя. Пришлите экспорт конфигурации автомобиля.")
        bmw_configuration = bool(re.search(r"https://configure\.bmw\.de/[^\s]+", text))
        if bmw_configuration:
            price_summary = text.partition("Preisübersicht")[2].partition("BMW FINANCIAL SERVICES")[0]
            price = _price([price_summary])
        else:
            price = _price(pages)
        datacard_model = re.search(r"(?mi)^Торговое наименование[ \t]*:?\s*([^\n]+)", text)
        model_match = re.search(r"(?mi)^Handelsbezeichnung:\s*([^\n]+)", text) or datacard_model
        model = model_match[1].strip() if model_match else next(
            (line.strip() for line in pages[0].splitlines() if line.strip()), ""
        )
        make_match = re.search(r"(?mi)^Marke:\s*([^\n]+)", text)
        make = make_match[1].strip() if make_match else ""
        title = f"{make} {model}".strip() if not model.lower().startswith(make.lower() + " ") else model
        if not model or not title[0].isalnum() or len(title) > 100:
            raise ValueError("Не нашёл название автомобиля в PDF")
        options, color, interior = _equipment(text)
        if bmw_configuration:
            make = "BMW"
            model = re.sub(r"^BMW\s+", "", title, flags=re.I)
            options, color, interior = _bmw_equipment(text)
        if datacard_model and re.search(r"(?mi)^Код типа\s*$", text):
            make, title = "Mercedes-Benz", f"Mercedes-Benz {model}"
            equipment = re.findall(
                r"(?m)^[A-Z0-9]{3,4}[ \t]*\n((?:(?![A-Z0-9]{3,4}[ \t]*$|sales[ \t]*$)[^\n]+\n)+)sales[ \t]*$",
                text,
            )
            options = list(dict.fromkeys(" ".join(item.split()) for item in equipment))
            color_match = re.search(r"(?mi)^Номер краски[ \t]*\n\d+ \(([^\n]+)\)", text)
            color = color_match[1] if color_match else color
        fuel_match = re.search(r"(?mi)^(?:Kraftstoffart|Kraftstoff:|Antriebstyp)\s*(Diesel|Benzin|Elektro)", text)
        power = re.search(r"(?mi)^(?:Max\.[ \t]+)?Leistung[^\S\n]*\n(?:\[\d+\]\s*)?\d[^\n]*?\((\d+)\s*PS", text)
        engine = re.search(r"(?mi)^Hubraum\s*([\d. \u00a0]+)\s*(?:ccm|cm³)", text)
        year = re.search(r"(?mi)^(?:Baujahr|Modelljahr)\s*:?\s*((?:19|20)\d{2})", text)
        photos = _photos(document)
        fuel = {"diesel": "Дизель", "benzin": "Бензин", "elektro": "Электро"}
        return dict(
            source="pdf", title=title, car_name=title, make=make, model=model, price_eur=price,
            vin=extract_vin(text),
            year=year[1] if year else "", mileage=None,
            fuel=fuel.get(fuel_match[1].lower(), "") if fuel_match else "",
            engine_l=round(int(re.sub(r"\D", "", engine[1])) / 1000, 1) if engine else None,
            power_hp=int(power[1]) if power else None,
            gearbox="Автомат" if re.search(r"(?mi)^(?:Automatik\s*$|Automatic Getriebe\b)", text) else "",
            color=color, interior_color=interior, features=options, description="\n".join(options),
            photos=photos, all_photos=photos,
        )
