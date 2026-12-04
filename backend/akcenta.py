"""Indicative Akcenta rates for buying local currency with euros."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import httpx

from storage import get_optional, set_setting


RATES_URL = "https://www.akcenta.cz/market/api/v2/markets/SK/currency-pairs"
LOCAL_CURRENCIES = {"CZK", "HUF"}
_CACHE_KEY = "akcenta_rates"
_lock = asyncio.Lock()


def parse_quotes(rows: list[dict]) -> dict:
    quotes = {}
    for row in rows:
        currency = row.get("sideCurrency")
        if row.get("mainCurrency") != "EUR" or currency not in LOCAL_CURRENCIES:
            continue
        try:
            bid = Decimal(str(row["bid"]).replace(",", ".")) / Decimal(str(row["amount"]))
            quoted = datetime.fromisoformat(row["dateTime"])
            if not bid.is_finite() or bid <= 0:
                continue
        except (InvalidOperation, ArithmeticError, KeyError, ValueError, TypeError):
            continue
        if currency not in quotes or quoted.isoformat() > quotes[currency]["quoted_at"]:
            quotes[currency] = {"rate": str(bid), "quoted_at": quoted.isoformat()}
    if set(quotes) != LOCAL_CURRENCIES:
        raise ValueError("Akcenta не вернула обе котировки EUR/CZK и EUR/HUF")
    return quotes


async def daily_quotes() -> dict:
    today = datetime.now(timezone(timedelta(hours=3))).date().isoformat()
    async with _lock:
        cached = json.loads(get_optional(_CACHE_KEY) or "{}")
        if cached.get("day") == today:
            return cached["quotes"]
        try:
            async with httpx.AsyncClient(timeout=8) as client:
                response = await client.get(RATES_URL)
                response.raise_for_status()
                quotes = parse_quotes(response.json())
        except (httpx.HTTPError, ValueError) as exc:
            raise ValueError("Не удалось получить курс Akcenta на сегодня. Попробуйте позже.") from exc
        set_setting(_CACHE_KEY, json.dumps({"day": today, "quotes": quotes}))
        return quotes


async def price_in_eur(amount: Decimal, currency: str) -> tuple[float, dict | None]:
    if currency == "EUR":
        return float(amount), None
    if currency not in LOCAL_CURRENCIES:
        raise ValueError(f"Не поддерживается валюта объявления {currency}")
    quote = (await daily_quotes())[currency]
    amount_eur = (amount / Decimal(quote["rate"])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return float(amount_eur), quote
