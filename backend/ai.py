"""
Сборка блока «Комплектация» для КП.

Источников два: список оборудования (чек-лист сайта) и описание продавца —
свободный текст на языке объявления, где у дилеров лежит заводская
комплектация с кодами опций. Второй источник заметно богаче: обивка, потолок,
пакеты, диски конкретной модели есть только там.

ИИ переводит и приводит формулировки в порядок, но не выдумывает: вместе
с каждой строкой он обязан вернуть фрагмент объявления, из которого она
взята. Фрагмент проверяется по тексту объявления, и строки без подтверждения
выбрасываются. Обещать клиенту опцию, которой у машины нет, дороже, чем
потерять строчку.
"""
import asyncio
import logging
import os
import re
import time

import httpx

from storage import get_exclude_words, get_openrouter_key, get_setting

log = logging.getLogger("autokp.ai")

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
# Модель должна читать описание продавца на немецком и переводить его точно.
# gpt-4o-mini и gpt-4.1-mini описание попросту игнорируют — проверено на живых
# объявлениях. Сменить можно секретом AI_MODEL, не трогая код.
FALLBACK_MODEL = "openrouter/auto"
MODEL = os.getenv("AI_MODEL") or FALLBACK_MODEL
OPTIONS_TIMEOUT = 22


def selected_model() -> str:
    configured = get_setting("ai_model")
    return MODEL if configured == "default" else configured

# Маркер списка в начале строки: «- », «* », «1. ». Цифры в начале названия
# («19" диски», «2-зонный климат») трогать нельзя, поэтому не strip по символам.
_LATIN_RE = re.compile(r"[A-Za-z][A-Za-z\-]{2,}")
_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")
_MARKER_RE = re.compile(r"^\s*(?:[-—–•*]+|\d{1,2}[.)])\s+")
# Заводской код опции в скобках: (654), (2TE), (43R) — в КП он не нужен
_CODE_RE = re.compile(r"\s*\((?=[^()]*\d)[A-Za-z0-9\-]{2,6}\)")

# Разделитель между переводом и подтверждающим фрагментом в ответе модели
SEP = "||"

# Услуги дилера — к самой машине отношения не имеют, убираем совсем.
# Парсер mobile.de отсекает их по разметке, но в старых черновиках
# и в истории они ещё лежат вперемешку с опциями.
_SERVICES = (
    "финансирование", "лизинг", "тест-драйв", "трейд-ин", "trade-in",
    "обмен", "кредит", "доставка", "гарантия производителя", "гарантия мобильности",
    "страховка", "ремонтный", "ремонтная", "окрасочный", "умный ремонт",
    "автостекло", "шиномонтаж", "склад шин", "запасные части", "услуги регистрации",
    "инспекция", "обучающая организация", "прокатных автомобилей",
    "подержанные автомобили", "подготовка транспортных средств",
    "официальным оператором",
)

# Базовое, что есть у всех: в запасном списке (когда ИИ недоступен)
# опускаем это в конец, чтобы под обрезку уходило именно оно
_LOW_VALUE = (
    "abs", "esp", "esc", "asr", "isofix", "иммобилайзер", "гидроусилитель",
    "усилитель руля", "подушка безоп", "подушки безоп", "airbag",
    "центральный замок", "стеклоподъемники", "электростекла", "бортовой компьютер",
    "тюнер", "радио", "аудиосистема", "cd-плеер", "usb", "aux", "mp3",
    "противобуксовочная", "система «старт-стоп»", "старт-стоп", "start/stop",
    "подлокотник", "подстаканник", "тонированные стекла", "нированные стекла",
    "летние шины", "зимние шины", "контроль давления в шинах",
    "аварийный комплект", "омыватель фар", "противотуманная",
    "датчик освещенности", "ручное переключение передач",
)

def _system_prompt() -> str:
    """
    Промт со стоп-словами из настроек: список правится на ходу, поэтому
    собираем его при каждом обращении, а не при загрузке модуля.
    """
    stops = get_exclude_words()
    if not stops:
        return _PROMPT_BASE
    return _PROMPT_BASE + (
        "\n\nОтдельно: не выводи перечисленное ниже, даже если оно есть"
        "\nв объявлении — это есть у любой машины и в КП только мешает:\n"
        + ", ".join(stops)
    )


_PROMPT_BASE = f"""Ты извлекаешь комплектацию автомобиля из объявления
и переводишь её на русский для публикации в Telegram. Объявление приходит
на немецком, французском, английском, чешском, словацком, венгерском или русском языке.

Источник один — описание продавца. Чек-лист «Функции» с сайта не
используется совсем: там базовые пункты, которые есть у любой машины,
и в КП они только мешают. Всё ценное — аудиосистема, камеры, отделка
салона, диски, содержимое пакетов — лежит именно в описании.

Работай по описанию строка за строкой, сверху вниз. Порядок в ответе
значения не имеет, список всё равно будет пересортирован.

Правила:
1. Используй ТОЛЬКО те опции и оборудование, которые прямо указаны в объявлении.
2. Ничего не додумывай и не добавляй от себя, даже если опция обычно входит
   в пакет или стандартную комплектацию модели.
3. Не определяй комплектацию по модели, году выпуска или названию пакета,
   если конкретная функция прямо не указана в тексте.
4. Не превращай одну опцию в другую и не расширяй её смысл. Перевод должен
   максимально точно соответствовать оригиналу.
5. Одна функция — одна строка. Объявление описывает её по нескольку раз
   разными словами («Sitzheizung vorn» и «Sitzheizung für Fahrer und
   Beifahrer», «Rekuperationssystem» и «Bremsenergierückgewinnung») —
   выведи такую функцию ОДИН раз, самой понятной формулировкой.
   Пакет и его же элементы — тоже одна строка: назвав «Пакет M Sport»,
   не выводи «внешние элементы M Sport» и «специфические элементы
   M Sportpaket» отдельно.
6. Выводи только то, что установлено в самой машине. Не включай ничего
   о продавце и сделке: контакты, адреса, условия финансирования, лизинга
   и кредита, гарантию любого вида (заводскую, дилерскую, продлённую,
   гарантию мобильности), сервисные и абонентские пакеты, техобслуживание,
   доставку и регистрацию, экспорт, продажу без НДС, tax-free, растаможку,
   награды и рейтинги дилера, число проданных машин, часы работы,
   юридические оговорки, рекламный текст, цены и скидки, приглашения
   приехать и позвонить.
   Не включай и мелочь, которую покупатель не выбирает: обивку стоек, рам
   и порогов, крючки, решётки, воздуховоды, число дверей, колёсную базу,
   свес, грузоподъёмность оси. Коврики, потолок и обивку сидений — включай,
   это видимая отделка.
7. Коды заводских опций (цифры и буквы в скобках) не выводи — только
   понятное русское название оборудования.
8. Названия фирменных систем и пакетов сохраняй, когда это важно:
   BMW Live Cockpit Professional, Driving Assistant Professional,
   Parking Assistant Professional, M Sport, Harman/Kardon, Burmester,
   Travel & Comfort System и подобные.
9. Если после названия пакета в объявлении прямо перечислено его содержимое,
   выведи подтверждённые опции этого пакета отдельными пунктами.
10. Не добавляй функции пакета, которые не перечислены в объявлении.
11. Технические обозначения ABS, ACC, DAB, xDrive, DSC, ISOFIX, LED
    сохраняй в привычном виде.
12. Переводи полностью. В строке не должно остаться немецких, английских
    или голландских слов — кроме фирменных названий из пункта 8 и
    обозначений из пункта 11. Служебные слова переводи даже внутри
    фирменного названия: «Night-Paket II» → «Night пакет II»,
    «SUPERIOR Line Interieur» → «SUPERIOR Line интерьер»,
    «GUARD 360° Fahrzeugschutz» → «GUARD 360° защита автомобиля». «Shadow-Line Hochglanz» → «глянцевая отделка
    Shadow Line», «Doppelspeiche Bicolor Schwarzgrau» → «двухцветные
    черно-серые диски», «Durchladeeinrichtung» → «люк в спинке заднего
    сиденья».
13. Служебную приставку категории до двоеточия выбрасывай:
    «Fahrassistenz-System: Park-Assistent» → «Ассистент парковки»,
    «Innenausstattung: Interieurleisten M» → «Интерьерные вставки M».
14. Формулировки короткие, как в автомобильном объявлении: не длиннее
    55 символов, с заглавной буквы, без точки в конце. Если оригинал
    длиннее — оставь суть, отбрось уточнения и перечисления.
15. Если в объявлении явно указано отсутствие функции («ohne», «without»,
    «Entfall», «нет»), не выдавай её как имеющуюся опцию.
16. Точность важнее полноты: лучше пропустить сомнительную опцию,
    чем добавить то, чего продавец прямо не подтвердил.
17. Выводи только дополнительное оборудование — то, за что доплачивают
    при заказе. Всё, что стоит на любой современной машине, пропускай:
    ABS, ESP, подушки безопасности, ISOFIX, иммобилайзер, центральный
    замок, усилитель руля, электростеклоподъёмники, бортовой компьютер,
    штатное радио, Bluetooth, USB, контроль давления в шинах, аварийный
    комплект, противотуманные фары, старт-стоп.
18. Не дублируй уровень одной и той же системы. Есть фирменная
    аудиосистема (Harman Kardon, Bang & Olufsen, Burmester, Bowers & Wilkins,
    Meridian, Bose) — базовую «HiFi» / «акустическую систему» отдельной
    строкой не выводи. Есть пневмоподвеска (Luftfederung, Luftfeder,
    Luftfahrwerk, Airmatic, Air Suspension) — пиши «Пневмоподвеска…» и
    адаптивную подвеску отдельной строкой не выводи.
19. Не больше 25 строк. Если ценного набралось больше, оставь то, что
    сильнее влияет на цену: пакеты, оптику, подвеску, салон, аудиосистему,
    камеры и ассистенты, диски, панораму, обогревы и вентиляцию.

Формат ответа — по одной опции в строке, две части через {SEP}:

Русское название{SEP}фрагмент объявления, дословно

Фрагмент — точная цитата из присланного текста, по которой видно, что опция
есть. Строки без дословной цитаты будут отброшены автоматически.
Никакой нумерации, дефисов, markdown, заголовков и пояснений."""


def _is_service(text: str) -> bool:
    low = text.lower()
    return any(s in low for s in _SERVICES)


def _is_excluded(text: str, stops: list[str]) -> bool:
    """
    Есть ли в строке стоп-слово из настроек. Короткие сокращения (ABS, ESP)
    сверяем целым словом, иначе «ABS» поймает «Abstandsregelung»; длинные —
    подстрокой, чтобы ловились падежи.
    """
    low = text.lower()
    for w in stops:
        w = w.lower()
        if len(w) <= 4:
            if re.search(rf"(?<![^\W\d_]){re.escape(w)}(?![^\W\d_])", low):
                return True
        elif w in low:
            return True
    return False


# Немецкие служебные слова: строка с ними осталась непереведённой,
# даже если рядом стоит русское слово
_GERMAN = (
    " mit ", " und ", " für ", " ohne ", " inkl", " bei ", " vorn ", " hinten ",
    "fahrzeug", "ausstattung", "scheinwerfer", "lenkrad", "innenraum",
    "räder", "reifen", "verkauf", "gewähr", "garantie",
    # Цвета и «пакет» по-немецки: модель охотно оставляет их как фирменные
    "schwarz", "weiss", "weiß", "grau", "blau", "braun", "silber", "hochglanz",
    "paket", "metallic",
)


def _looks_foreign(text: str) -> bool:
    """
    Осталась ли строка на языке объявления. В КП такие строки недопустимы,
    а модель изредка копирует их из описания как есть.

    Фирменные названия (Burmester, KEYLESS-GO, MULTIBEAM LED) — одно-два
    слова без кириллицы, и они законны. Отсекаем то, где латиницы много
    или встретилось немецкое служебное слово.
    """
    low = " " + text.lower() + " "
    if any(w in low for w in _GERMAN):
        return True
    if _CYRILLIC_RE.search(text):
        return False
    return len(_LATIN_RE.findall(text)) >= 3


def _is_low_value(text: str) -> bool:
    low = text.lower()
    return any(b in low for b in _LOW_VALUE)


def _prepare(features: list[str]) -> list[str]:
    """Чистим дубли, услуги дилера и стоп-слова, базовое опускаем в конец."""
    stops = get_exclude_words()
    seen: set[str] = set()
    valuable: list[str] = []
    basic: list[str] = []

    for f in features:
        clean = re.sub(r"\s{2,}", " ", (f or "").strip())
        if not clean or len(clean) > 90:
            continue
        low = clean.lower()
        if low in seen or _is_service(clean) or _is_excluded(clean, stops):
            continue
        seen.add(low)
        (basic if _is_low_value(clean) else valuable).append(clean)

    return valuable + basic


def _norm(text: str) -> str:
    """Текст для сверки: без регистра, знаков и лишних пробелов."""
    return " ".join(re.findall(r"[^\W_]+", (text or "").lower(), re.UNICODE))


def _confirmed(quote: str, source: str) -> bool:
    """
    Есть ли цитата в объявлении. Дословное совпадение — обычный случай;
    если модель слегка переставила слова, засчитываем по словам: почти все
    должны найтись в тексте. Полностью выдуманную опцию так не подтвердить.
    """
    q = _norm(quote)
    if not q:
        return False
    if q in source:
        return True
    words = [w for w in q.split() if len(w) >= 3]
    if not words:
        return False
    hits = sum(1 for w in words if w in source)
    return hits >= max(1, round(len(words) * 0.8))


def _sort_key(line: str) -> tuple[int, str]:
    """Алфавит: сначала латиница, потом кириллица, цифры в самый конец."""
    first = line[:1]
    return (1 if first.isdigit() else 0, line.lower())


def _clean_name(text: str) -> str:
    """Название опции без маркеров списка, markdown, кодов и значков ®."""
    name = _MARKER_RE.sub("", text.strip())
    name = re.sub(r"\*\*|__", "", name)
    name = _CODE_RE.sub("", name)
    name = name.replace("®", "").replace("™", "")
    return re.sub(r"\s{2,}", " ", name).strip(" .,;")


def _drop_repeated_prefixes(names: list[str]) -> list[str]:
    """
    Убирает служебную приставку категории: «Система помощи водителю: Driving
    Assistant Plus» → «Driving Assistant Plus».

    Отличаем приставку от смысла по повторяемости: заголовок раздела
    объявления попадает сразу в несколько строк, а «Обивка сидений:» —
    в одну, и её трогать не надо.
    """
    counts: dict[str, int] = {}
    for name in names:
        head, sep, rest = name.partition(": ")
        if sep and rest:
            counts[head.lower()] = counts.get(head.lower(), 0) + 1

    out = []
    for name in names:
        head, sep, rest = name.partition(": ")
        if sep and rest and counts.get(head.lower(), 0) > 1:
            name = rest[:1].upper() + rest[1:]
        out.append(name)
    return out


def _shorten(name: str) -> str:
    """Слишком длинную строку укорачиваем за счёт уточнений в скобках."""
    if len(name) <= 55:
        return name
    short = re.sub(r"\s*\([^()]*\)", "", name).strip(" ,;")
    return short if len(short) >= 12 else name


# Римские цифры в названиях версий: «Night пакет II»
_ROMAN = {"ii", "iii", "iv", "vi", "vii", "viii", "ix", "xi", "xii"}


def _key_words(text: str) -> set[str]:
    """
    Огрубленные слова строки — по ним ищем повторы формулировок.

    Числа и римские цифры считаем словами независимо от длины: «Night пакет»
    и «Night пакет II» — разные опции, как и 19- и 20-дюймовые диски,
    а по одним буквам они неразличимы.
    """
    return {w[:4] for w in _norm(text).split()
            if len(w) >= 3 or w.isdigit() or w in _ROMAN}


def _versions(text: str) -> set[str]:
    """
    Числа и римские цифры строки.

    Ими различаются соседние опции одного семейства: «Night пакет» и «Night
    пакет II», диски 19 и 20 дюймов. Всё остальное в них совпадает, поэтому
    без этой проверки склейка оставила бы одну строку из двух.
    """
    return {w for w in _norm(text).split() if w.isdigit() or w in _ROMAN}


def _dedupe(options: list[str]) -> list[str]:
    """
    Одна и та же опция в двух формулировках («Потолок антрацит» и «Потолок
    Individual антрацит») — оставляем более подробную. Списки оборудования
    и описание продавца пересекаются, без этого КП вдвое длиннее.

    Короткие строки сверяем целиком: у «Спортивного пакета» и «Спортивной
    подвески» общее слово одно, но это разные опции. Длинным хватает
    совпадения по большинству слов — они различаются уточнениями.
    """
    kept: list[str] = []
    seen: list[tuple[set[str], set[str]]] = []
    for opt in sorted(options, key=len, reverse=True):
        words = _key_words(opt)
        if not words:
            continue
        need = len(words) if len(words) <= 3 else round(len(words) * 0.6)
        vers = _versions(opt)
        if any(len(words & prev) >= need and vers == prev_vers
               for prev, prev_vers in seen):
            continue
        kept.append(opt)
        seen.append((words, vers))
    return kept


def _parse_answer(text: str, source: str) -> tuple[list[str], list[str]]:
    """
    Разбор ответа модели: перевод + цитата, неподтверждённое выбрасываем.
    Возвращает (опции, процитированные фрагменты объявления).
    """
    out: list[str] = []
    quotes: list[str] = []
    seen: set[str] = set()

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue

        name, _, quote = line.partition(SEP)
        name = _clean_name(name)
        quote = quote.strip()
        if not name or not quote:
            continue                      # без цитаты подтвердить нечем
        if not _confirmed(quote, source):
            continue
        key = _norm(name)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(name)
        quotes.append(quote)

    out = [_shorten(n) for n in _drop_repeated_prefixes(out)]
    return sorted(_dedupe(out), key=_sort_key), quotes


def _sources(d: dict) -> tuple[list[str], str]:
    """
    Описание продавца — то, что уходит модели. Чек-лист «Функции» с сайта
    в КП не идёт совсем: там базовое, которое клиенту ничего не говорит.
    Чек-лист возвращаем только на запасной случай — когда описания нет.
    """
    features = _prepare(_features_ru(d.get("features", []) or []))
    description = (d.get("description") or "").strip()
    return features, description


# Чек-лист mobile.de через Apify приходит на английском. Он идёт в КП только
# запасным путём (ИИ недоступен), и тогда должен быть по-русски — как раньше,
# когда страницу открывали в русской версии сайта. Базовое (ABS, ESP, Isofix,
# центральный замок…) и не про машину (гарантия, «некурящий») — None, выкидываем
_FEATURES_RU = {
    "Adaptive Cruise Control": "Адаптивный круиз-контроль",
    "Adaptive cornering lights": "Адаптивные поворотные фары",
    "Adaptive lighting": "Адаптивное освещение",
    "Air suspension": "Пневмоподвеска",
    "Alarm system": "Сигнализация",
    "All season tyres": "Всесезонные шины",
    "Alloy wheels": "Легкосплавные диски",
    "Ambient lighting": "Контурная подсветка салона",
    "Android Auto": "Android Auto",
    "Apple CarPlay": "Apple CarPlay",
    "Autom. dimming interior mirror": "Салонное зеркало с автозатемнением",
    "Auxiliary heating": "Автономный отопитель",
    "Blind spot assist": "Контроль слепых зон",
    "Cargo barrier": "Сетка-перегородка багажника",
    "Cruise control": "Круиз-контроль",
    "DAB radio": "Цифровое радио DAB",
    "Digital cockpit": "Цифровая приборная панель",
    "Distance warning system": "Система контроля дистанции",
    "Dynamic chassis control": "Адаптивная подвеска",
    "Electric backseat adjustment": "Электрорегулировка задних сидений",
    "Electric seat adjustment": "Электрорегулировка сидений",
    "Eletric seat adjustment with memory function": "Электрорегулировка сидений с памятью",
    "Electric seat adjustment with memory function": "Электрорегулировка сидений с памятью",
    "Electric tailgate": "Электропривод багажника",
    "Emergency brake assist": "Ассистент экстренного торможения",
    "Emergency call system": "Система экстренного вызова",
    "Fatigue warning system": "Контроль усталости водителя",
    "Fixed trailer coupling": "Фаркоп",
    "Fold flat passenger seat": "Складное переднее пассажирское сиденье",
    "Folding exterior mirrors": "Электроскладывание зеркал",
    "Folding roof": "Складная крыша",
    "Four-wheel drive": "Полный привод",
    "Glare-free high beam headlights": "Адаптивный дальний свет",
    "Head-up display": "Проекционный дисплей",
    "Heated rear seats": "Подогрев задних сидений",
    "Heated seats": "Подогрев сидений",
    "Heated steering wheel": "Подогрев руля",
    "Heated windshield": "Подогрев лобового стекла",
    "High beam assist": "Ассистент дальнего света",
    "Hill-start assist": "Ассистент старта на подъёме",
    "Induction charging for smartphones": "Беспроводная зарядка смартфона",
    "Integrated music streaming": "Встроенный музыкальный стриминг",
    "Keyless central locking": "Бесключевой доступ",
    "LED headlights": "Светодиодные фары",
    "LED running lights": "Светодиодные ходовые огни",
    "Lane change assist": "Ассистент смены полосы",
    "Lane departure warning system": "Ассистент удержания полосы",
    "Laser headlights": "Лазерные фары",
    "Leather steering wheel": "Кожаный руль",
    "Lumbar support": "Поясничная поддержка",
    "Massage seats": "Массаж сидений",
    "Multifunction steering wheel": "Мультифункциональный руль",
    "Navigation system": "Навигационная система",
    "Paddle shifters": "Подрулевые лепестки",
    "Panoramic roof": "Панорамная крыша",
    "Parking assist system camera": "Камера заднего вида",
    "Parking assist system self-steering": "Автоматическая парковка",
    "Parking assist system sensors front": "Парктроник передний",
    "Parking assist system sensors rear": "Парктроник задний",
    "360° camera": "Камера кругового обзора",
    "Rain sensor": "Датчик дождя",
    "Rear traffic alert": "Контроль поперечного движения сзади",
    "Roof rack": "Рейлинги на крыше",
    "Seat ventilation": "Вентиляция сидений",
    "Ski bag": "Люк для лыж",
    "Sound system": "Аудиосистема премиум",
    "Speed limit control system": "Ограничитель скорости",
    "Sport seats": "Спортивные сиденья",
    "Sports package": "Спортивный пакет",
    "Sports suspension": "Спортивная подвеска",
    "Sunroof": "Люк в крыше",
    "TV": "Телевизор",
    "Touchscreen": "Сенсорный экран",
    "Traffic sign recognition": "Распознавание дорожных знаков",
    "Trailer assist": "Ассистент движения с прицепом",
    "Trailer coupling, detachable": "Съёмный фаркоп",
    "Trailer coupling, swiveling": "Откидной фаркоп",
    "Voice control": "Голосовое управление",
    "WLAN / Wi-Fi hotspot": "Wi-Fi точка доступа",
    "Winter package": "Зимний пакет",
}
# Базовое и не про оснащение — в КП не идёт и по-русски
_FEATURES_DROP = {
    "ABS", "ESP", "Isofix", "Passenger seat Isofix point", "Central locking", "Immobilizer",
    "Power Assisted Steering", "Electric windows", "Electric side mirror", "On-board computer",
    "Bluetooth", "USB port", "CD player", "Tuner/radio", "Hands-free kit", "Arm rest",
    "Start-stop system", "Traction control", "Tyre pressure monitoring", "Light sensor",
    "Daytime running lights", "Fog lamps", "Headlight washer system", "Particulate filter",
    "Emergency tyre repair kit", "Spare tyre", "Summer tyres", "Winter tyres", "Steel wheels",
    "Tinted windows", "Full Service History", "New service", "Non-smoker vehicle",
    "Smoker's package", "Warranty", "Navigation preparation", "Trailer coupling preparation",
    "Front wheel drive", "Rear wheel drive", "Divider",
}


def _features_ru(features: list, *, keep_original: bool = False) -> list[str]:
    out = []
    for f in features:
        f = str(f).strip()
        if not f or f in _FEATURES_DROP:
            continue
        ru = _FEATURES_RU.get(f)
        if ru:
            out.append(ru)
        elif keep_original or re.search(r"[А-Яа-яЁё]", f):
            out.append(f)        # уже по-русски — старый разбор русской версии сайта
        # незнакомый английский пункт не выводим: лучше без него, чем по-английски
    return out


_MERGE_PROMPT = f"""Тебе дают готовый список комплектации автомобиля для
коммерческого предложения. В нём есть пары строк про одно и то же: они
пришли из разных мест объявления и написаны разными словами.

Найди такие пары и верни их, по одной паре в строке, через {SEP}:

лишняя строка{SEP}строка про то же самое

Обе части — строки из присланного списка, слово в слово. Примеры пар:
«Обогрев лобового стекла{SEP}Ветровое стекло с подогревом»,
«Руль с подогревом{SEP}Подогрев рулевого колеса»,
«Люк в крыше{SEP}Сдвижной люк».

Разные опции парой не считай: «Спортивный пакет» и «Спортивная подвеска»,
«Подогрев сидений» и «Вентиляция сидений» — это разное, пары тут нет.
Если повторов нет, верни пустой ответ. Никаких пояснений и нумерации."""


def _brand_tokens(text: str) -> set[str]:
    """
    Фирменные названия строки: KEYLESS-GO, Burmester, Nappa, MULTIBEAM.

    КАПС считаем всегда, слово с большой буквы — только если оно не первое:
    иначе «Electric heated rear seats» сойдёт за фирменное название, хотя это
    просто непереведённая строка, которую как раз и надо выбросить.
    """
    out: set[str] = set()
    for m in _LATIN_RE.finditer(text):
        word = m.group(0)
        if word.isupper() or (word[0].isupper() and text[: m.start()].strip()):
            out.add(word.lower())
    return out


def _same_thing(a: str, b: str) -> bool:
    """
    Похожи ли строки настолько, чтобы считать их парой повторов.

    Модель охотно предлагает в пару что попало, поэтому проверяем сами:
    у настоящей пары есть общее слово («Обогрев лобового стекла» и «Ветровое
    стекло с подогревом» — «стекл»). Исключение — непереведённый остаток
    вроде «Electric heated rear seats»: с русской строкой он не пересечётся
    ни одним словом, но это тот же пункт.
    """
    if _key_words(a) & _key_words(b):
        return True
    return not _CYRILLIC_RE.search(a) or not _CYRILLIC_RE.search(b)


async def _merge_synonyms(options: list[str], api_key: str, model: str, timeout: float) -> list[str]:
    """
    Убирает пары про одно и то же, пришедшие из чек-листа и из описания.

    Сверять их кодом бесполезно: «Обогрев лобового стекла» и «Ветровое стекло
    с подогревом» не пересекаются ни одним словом. Поэтому пары ищет модель,
    а решает код: обе строки должны быть из списка, и вместе со строкой не
    должно пропасть фирменное название. Если его теряет одна сторона — режем
    другую, если обе — пару пропускаем.
    """
    if len(options) < 12:
        return options

    answer = await _ask(_MERGE_PROMPT, "\n".join(options), api_key, model, reasoning=512, timeout=timeout)
    if not answer:
        return options

    allowed = {_norm(o): o for o in options}
    limit = max(1, round(len(options) * 0.25))     # больше четверти не режем
    dropped: set[str] = set()
    survivors: set[str] = set()

    for line in answer.splitlines():
        extra, sep, stays = line.partition(SEP)
        if not sep:
            continue
        drop_key = _norm(_clean_name(extra))
        keep_key = _norm(_clean_name(stays))
        if drop_key not in allowed or keep_key not in allowed or drop_key == keep_key:
            continue
        if not _same_thing(allowed[drop_key], allowed[keep_key]):
            continue

        drop_brands = _brand_tokens(allowed[drop_key])
        keep_brands = _brand_tokens(allowed[keep_key])
        if drop_brands - keep_brands:               # выбросили бы KEYLESS-GO
            if keep_brands - drop_brands:
                continue                            # обе стороны с названиями
            drop_key, keep_key = keep_key, drop_key

        # Цепочки А→Б и Б→В унесли бы обе строки с фирменным словом
        if drop_key in dropped or keep_key in dropped or drop_key in survivors:
            continue
        dropped.add(drop_key)
        survivors.add(keep_key)
        if len(dropped) >= limit:
            log.warning("Склейка повторов предложила слишком много — обрезал на %s",
                        limit)
            break

    return [o for o in options if _norm(o) not in dropped]


async def _ask(system: str, user: str, api_key: str, model: str, *,
               timeout: float, reasoning: int = 1024) -> str:
    """
    Запрос к модели. Разовая ошибка сети или 429 не должна тихо превращать
    КП в сырой чек-лист — пробуем дважды и пишем причину в журнал.
    """
    deadline = time.monotonic() + timeout
    for attempt in (1, 2):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            if model.startswith("openai/gpt-5"):
                params = {"reasoning": {"effort": "low"}}
            elif model.startswith(("deepseek/", "qwen/")):
                params = {"temperature": 0.1, "reasoning": {"enabled": False}}
            else:
                params = {"temperature": 0.1, "reasoning": {"max_tokens": reasoning}}
            async with asyncio.timeout(remaining), httpx.AsyncClient(timeout=remaining) as client:
                resp = await client.post(
                    OPENROUTER_URL,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                        "HTTP-Referer": "https://localhost",
                        "X-Title": "AutoKP Generator",
                    },
                    json={
                        "model": model,
                        "messages": [
                            {"role": "system", "content": system},
                            {"role": "user", "content": user},
                        ],
                        **params,
                    },
                )
                resp.raise_for_status()
                # content бывает null: провайдер отдал одни рассуждения
                # или срезал ответ фильтром — это не ошибка, а повод повторить
                choices = resp.json().get("choices") or [{}]
                answer = ((choices[0].get("message") or {}).get("content") or "").strip()
            if answer:
                return answer
            log.warning("Модель %s вернула пустой ответ (попытка %s из 2)", model, attempt)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404 and model != FALLBACK_MODEL and attempt == 1:
                log.warning("Модель %s недоступна (404), переключаюсь на %s", model, FALLBACK_MODEL)
                model = FALLBACK_MODEL
                continue
            log.warning("Модель %s вернула HTTP %s", model, exc.response.status_code)
        except (TimeoutError, httpx.TimeoutException):
            log.warning("Модель %s не ответила за %.1f с", model, remaining)
            break
        except Exception as exc:
            log.warning("Ошибка модели %s (попытка %s из 2): %s", model, attempt, exc)
    return ""


_DESCRIPTION_OPTIONS = {
    "m sportpaket": "Пакет M Sport",
    "m sportfahrwerk": "Подвеска M Sport",
    "panoramadach glas": "Панорамная стеклянная крыша",
    "anhängerkupplung kugelkopf schwenkbar": "Поворотный фаркоп",
    "rückfahrkamera": "Камера заднего вида",
    "abstandsregeltempomat": "Адаптивный круиз-контроль",
    "lenkrad heizbar": "Подогрев руля",
    "standheizung": "Автономный отопитель",
    "sitzheizung vorn": "Подогрев передних сидений",
    "spurhalteassistent": "Ассистент удержания в полосе",
    "klimaautomatik 3 zonen mit autom umluft control": "Трёхзонный климат-контроль",
}


def _description_options(description: str) -> list[str]:
    """Переводим известные опции только при совпадении всей строки."""
    return _prepare([
        _DESCRIPTION_OPTIONS[key]
        for line in description.splitlines()
        if (key := _norm(line)) in _DESCRIPTION_OPTIONS
    ])


async def build_options(d: dict, model: str | None = None) -> list[str]:
    """
    Комплектация для КП. Если ИИ недоступен или ответил невнятно, отдаём
    список оборудования как есть: у mobile.de/ru и autoscout24.ru он и так
    по-русски, а выдумок в нём быть не может по определению.
    """
    # Уже посчитано в предпросмотре — второй раз модель не гоняем
    model = model or selected_model()
    cached = d.get("kp_options")
    if d.get("kp_options_model") == model and isinstance(cached, list) and cached:
        d["kp_options_source"] = "ai"
        return _drop_superseded([str(x) for x in cached])

    features, description = _sources(d)
    if not features and not description:
        return []
    fallback = features or _description_options(description)
    if d.get("source") == "pdf" and d.get("features"):
        fallback = _prepare(_features_ru(d["features"], keep_original=True)) or fallback
    d["kp_options_source"] = "checklist" if features else "description"
    # Ключ читаем на каждый расчёт: админ может сменить его в мини-аппе
    api_key = get_openrouter_key()
    if not description or not api_key:
        # Старые черновики и записи истории сохранялись до того, как парсер
        # научился брать описание. Пустая комплектация в КП хуже чек-листа,
        # поэтому отдаём его — а причина остаётся в журнале
        log.warning("Комплектация без ИИ: %s",
                    "нет ключа OpenRouter" if not api_key else "описания продавца нет")
        return fallback

    user_prompt = "Описание продавца:\n" + description

    deadline = time.monotonic() + OPTIONS_TIMEOUT
    source = _norm(user_prompt)

    # Модель изредка отвечает одной строкой вместо полутора сотен. Одна такая
    # осечка не должна превращать КП в сырой чек-лист — просим ещё раз.
    options: list[str] = []
    stops = get_exclude_words()
    for attempt in (1, 2):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        answer = await _ask(_system_prompt(), user_prompt, api_key, model, timeout=remaining)
        if not answer:
            break
        parsed, _ = _parse_answer(answer, source)
        parsed = [o for o in parsed if not _is_excluded(o, stops) and not _looks_foreign(o)]
        if len(parsed) > len(options):
            options = parsed
        if len(options) >= 5:
            break
        log.warning(
            "Заход %s: разобрано %s строк из %s. Начало ответа: %.200s",
            attempt, len(options), len(answer.splitlines()), answer.replace("\n", " ⏎ "),
        )

    if len(options) < 5 and (fallback or not options):
        log.warning("Комплектация без ИИ: запасной список содержит %s опций", len(fallback))
        return fallback

    d["kp_options_source"] = "ai"
    # Склейка повторов — необязательная косметика. Если первый заход и так
    # тянулся, второго менеджер ждать не должен: КП уйдёт с парой повторов,
    # но сейчас, а не через четыре минуты.
    remaining = deadline - time.monotonic()
    if remaining > 1:
        options = await _merge_synonyms(options, api_key, model, timeout=min(3, remaining))
    return sorted(_drop_superseded(options), key=_sort_key)


# Премиальная аудиосистема и пневмоподвеска перекрывают свои же базовые версии:
# «Акустическая система HiFi» рядом с Harman Kardon выглядит как ошибка
_PREMIUM_AUDIO = ("harman", "kardon", "bang & olufsen", "b&o", "burmester",
                  "bowers", "meridian", "bose", "sound system premium")
_BASIC_AUDIO = ("hifi", "hi-fi", "акустическая система", "аудиосистема")
_AIR = ("пневм", "airmatic", "air suspension")
_ADAPTIVE_SUSP = ("адаптивная подвеска", "адаптивное шасси", "адаптивная ходовая")


# Немецкие слова, которые модель оставляет внутри русской строки — чаще всего
# в названии дизайна дисков: «Легкосплавные диски 22" Doppelspeiche 742 M».
# Номер дизайна (742 M) — фирменное обозначение, его сохраняем
_LEFTOVERS = [
    (r"\bDoppelspeichen?\b", "с двойными спицами"),
    (r"\bSternspeichen?\b", "со звездообразными спицами"),
    (r"\bVielspeichen?\b", "многоспицевые"),
    (r"\b([VYW])-?Speichen?\b", r"с \1-образными спицами"),
    (r"\bSpeichen?\b", "спицы"),
    (r"\bBicolou?r\b", "двухцветные"),
    (r"\bSchwarz\b", "черные"),
    (r"\bglanzgedreht\b", "с полированной поверхностью"),
    (r"\bLeichtmetallr(?:ä|ae)der\b", "легкосплавные диски"),
]


def _fix_leftovers(line: str) -> str:
    out = line
    for pat, repl in _LEFTOVERS:
        out = re.sub(pat, repl, out, flags=re.IGNORECASE)
    # «диски 22" с двойными спицами 742 M» → «диски 22" 742 M с двойными спицами»
    out = re.sub(r"(со? [\w-]+ спицами)\s+(\d{2,4}(?:\s?[A-ZА-Я]{1,2})?)\b", r"\2 \1", out)
    return re.sub(r"\s{2,}", " ", out).strip()


def _drop_superseded(options: list[str]) -> list[str]:
    options = [_fix_leftovers(o) for o in options]
    low = [o.lower() for o in options]
    has_audio = any(any(k in o for k in _PREMIUM_AUDIO) for o in low)
    has_air = any(any(k in o for k in _AIR) for o in low)
    out = []
    for o, lo in zip(options, low):
        if (has_audio and any(k in lo for k in _BASIC_AUDIO)
                and not any(k in lo for k in _PREMIUM_AUDIO)):
            continue
        if has_air and any(k in lo for k in _ADAPTIVE_SUSP) and not any(k in lo for k in _AIR):
            continue
        out.append(o)
    return out


# ── Короткое название машины ────────────────────────────────────────────────

_TITLE_PROMPT = """Тебе дают заголовок объявления о продаже автомобиля с
немецкого сайта. Продавцы пишут в него всё подряд: комплектацию, рекламу,
сокращения для поиска.

Верни короткое понятное название машины: марка, модель и версия — не больше
пяти слов. Ничего не придумывай и не переводи: бери слова только из заголовка.
Выброси рекламу, перечисление опций, цены, телефоны, восклицания и слова вроде
FULL, TOP, EXCLUSIVE, VOLL, AKTION.

В ответе только название, одной строкой, без кавычек и пояснений.

Примеры:
«BMW X7 xDrive 40d M Sport PRO B&W SKY EXCLUSIVE FULL» → BMW X7 xDrive 40d M Sport
«VW Tiguan 2.0 TDI DSG Navi Kamera ACC SHZ AHK !!!» → VW Tiguan 2.0 TDI DSG
«Audi Q3 Sportback 35 TFSI S tr. S-Line*RFK*ACC*Navi» → Audi Q3 Sportback 35 TFSI S-Line"""


def _title_words(text: str) -> list[str]:
    """Слова названия без разделителей: «AHK*Kamera*LED» — это три слова."""
    return [w for w in re.split(r"[^0-9a-zA-Zа-яёА-ЯЁ]+", (text or "").lower()) if w]


def short_title(title: str) -> str:
    """
    Название без ИИ: режем по служебным символам и оставляем пять слов.
    Грубее, чем модель, но в презентацию влезает и выдумок не содержит.
    """
    name = re.split(r"[*|•!/°+]|\s[-–—]{2,}", title or "", maxsplit=1)[0]
    name = name.split(",")[0]
    words = [w for w in name.split() if w][:5]
    # «Audi Q3 35 TDI S» — обрубок версии в конце только путает
    while len(words) > 3 and len(words[-1]) < 2:
        words.pop()
    return " ".join(words).strip(" .,;-/+&")


async def build_title(d: dict, model: str | None = None) -> str:
    """
    Короткое название для КП и презентации. Заголовок объявления бывает
    длиной в строку опций — в макете он ломает вёрстку, а клиенту ничего
    не говорит. Модель отвечает быстро и словами из самого заголовка.
    """
    model = model or selected_model()
    cached = d.get("kp_title")
    if d.get("kp_title_model") == model and isinstance(cached, str) and cached.strip():
        return cached.strip()

    full = (d.get("title") or "").strip()
    if not full:
        return ""
    if len(full.split()) <= 4 and not re.search(r"[*+|°/]", full):
        return full

    fallback = short_title(full)
    api_key = get_openrouter_key()
    if not api_key:
        return fallback

    answer = (await _ask(_TITLE_PROMPT, full, api_key, model, timeout=5, reasoning=256)).strip()
    answer = answer.splitlines()[0].strip(" \"«»") if answer else ""
    # Слова только из заголовка: иначе модель дописала бы то, чего в объявлении нет.
    # Сравниваем по буквам и цифрам: в заголовках слова слиплись через «+», «*», «°»
    source = set(_title_words(full))
    # Модель иногда просто повторяет заголовок целиком — такие ответы со
    # слипшимися через «+» и «*» опциями отдаём коду, он их обрежет
    clean = not re.search(r"[*+|°]", answer)
    if (answer and clean and len(answer) <= 52 and len(answer.split()) <= 8
            and all(w in source for w in _title_words(answer))):
        return answer
    if answer:
        log.warning("Короткое название от ИИ не подошло: %.80s", answer)
    return fallback
