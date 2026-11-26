"""Editorial rules for the evening civil-information digest."""

import re
from datetime import date, timedelta

MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
HEADING = re.compile(
    r"^[^\w]*прогноз\s+обстановки\s+на\s+ночь\s+с\s+(\d{1,2})"
    r"(?:\s+([а-я]+))?\s+на\s+(\d{1,2})\s+([а-я]+)\b",
    re.IGNORECASE,
)
FOLLOWUP_HEADING = re.compile(
    r"^[^\w]*(?:доп(?:олнительный|\.)?\s*прогноз|"
    r"дополнение\s+к\s+(?:вечернему\s+|ночному\s+)?прогнозу|"
    r"(?:обновление|уточнение)\s+(?:вечернего\s+|ночного\s+)?прогноза)\b",
    re.IGNORECASE,
)
REGIONS = {
    "Санкт-Петербург": r"санкт[-‑ ]петербург\w*|\bспб\b",
    "Ленинградская область": r"ленинградск\w*\s+обл\w*|ленобласт\w*",
    "Псковская область": r"псковск\w*\s+обл\w*",
    "Новгородская область": r"(?<!нижне)новгородск\w*\s+обл\w*",
    "Тверская область": r"тверск\w*\s+обл\w*",
    "Смоленская область": r"смоленск\w*\s+обл\w*",
}
REGION_PATTERNS = {name: re.compile(pattern, re.I) for name, pattern in REGIONS.items()}
WARNING = re.compile(
    r"\b(?:объявлен\w*|введ[её]н\w*|режим)\b.{0,65}\b(?:опасност\w*|угроз\w*)|"
    r"\bопасность\s+(?:атаки\s+|по\s+)?бпла\b",
    re.I,
)
CLEAR = re.compile(r"\bотбой\b|\bопасность\b.{0,40}\b(?:отменен\w*|снят\w*)", re.I)
NEGATIVE = re.compile(
    r"\b(?:не\s+(?:объявл\w*|отменен\w*|снят\w*|подтвержден\w*)|"
    r"без\s+отбоя|отбой\s+не\b|отбой\s+ожидается)\b", re.I,
)
# Only historical, region-level civilian notices are carried into the facts.
OPERATIONAL = re.compile(
    r"\b(?:курс\w*|маршрут\w*|вектор\w*|направлени\w*|координат\w*|"
    r"прол[её]т\w*|вылет\w*|перехва\w*|позици\w*|расч[её]т\w*|"
    r"пво|пораж\w*|сбит\w*|сбил\w*|прорыв\w*|зафиксир\w*|летит|летят)\b|[→➜➡]",
    re.I,
)
LINK = "https://t.me/RadarLO_SPB"
FOOTER = (
    "Прогноз источника носит ориентировочный характер. Обстановка может измениться в любой момент.\n\n"
    "📡 Дозор.ру | Питер и Ленинградская область — Подписаться"
)
INTRO = (
    "Вечерняя сводка по Санкт-Петербургу и Ленинградской области.",
    "Коротко о сообщениях за день по Петербургу, Ленобласти и соседним регионам.",
    "К этому вечеру собрали сообщения об оповещениях в Петербурге, Ленобласти и у соседей.",
)
SOURCE_NOTE = (
    "Источник опубликовал прогноз на предстоящую ночь. Это оценка источника.",
    "На предстоящую ночь вышел отдельный прогноз источника. Его оценка предварительная.",
    "Вышел вечерний прогноз источника. К нему стоит относиться как к предварительной оценке.",
)
FOLLOWUP_INTRO = (
    "Дополнение к вечерней сводке по Санкт-Петербургу и Ленинградской области.",
    "Дополнение к вечерней сводке. Новые сообщения об оповещениях.",
    "Дополнение к вечернему выпуску по Петербургу, Ленобласти и соседним регионам.",
)


def night_key(caption: str, published: date) -> str | None:
    """Require the original night's date, including month/year rollover."""
    match = HEADING.match(caption.replace("\u200b", "").replace("\ufeff", ""))
    if not match:
        return None
    start, start_month, end, end_month = match.groups()
    end_month = end_month.casefold()
    if end_month not in MONTHS or (start_month and start_month.casefold() not in MONTHS):
        return None
    tomorrow = published + timedelta(days=1)
    if (int(start), int(end), MONTHS.index(end_month) + 1) != (published.day, tomorrow.day, tomorrow.month):
        return None
    if start_month and MONTHS.index(start_month.casefold()) + 1 != published.month:
        return None
    return published.isoformat()


def is_followup(caption: str, evening: date) -> bool:
    heading = caption.replace("\u200b", "").replace("\ufeff", "").lstrip().splitlines()
    if not heading or not FOLLOWUP_HEADING.match(heading[0]):
        return False
    dated = re.search(r"\bна\s+ночь\s+с\s+\d", heading[0], flags=re.I)
    return not dated or night_key("Прогноз обстановки " + heading[0][dated.start():], evening) is not None


def read_notice(text: str) -> tuple[str, str] | None:
    """Extract a single region and event type, discarding the original message."""
    text = " ".join(text.casefold().replace("ё", "е").split())
    if not text or NEGATIVE.search(text) or OPERATIONAL.search(text):
        return None
    names = [name for name, pattern in REGION_PATTERNS.items() if pattern.search(text)]
    if len(names) != 1:
        return None
    if CLEAR.search(text):
        return names[0], "сообщалось об отбое"
    if WARNING.search(text):
        return names[0], "сообщалось о предупреждении"
    return None


def format_body(facts: dict[str, str], stamp: str, style: int, followup=False) -> str:
    title = (FOLLOWUP_INTRO if followup else INTRO)[style]
    lines = [title, f"Подборка сообщений по состоянию на {stamp} МСК."]
    local = [f"{region} — {facts[region]}." for region in tuple(REGIONS)[:2] if region in facts]
    nearby = [f"{region} — {facts[region]}." for region in tuple(REGIONS)[2:] if region in facts]
    lines.append("\nСПб и Ленобласть\n" + ("\n".join(local) if local else "В подборке нет отдельных оповещений по СПб и ЛО."))
    if nearby:
        lines.append("\nСоседние регионы\n" + "\n".join(nearby))
    if followup:
        lines.append("\nВышло дополнение к вечернему прогнозу.")
    else:
        lines.append("\n" + SOURCE_NOTE[style])
    return "\n".join(lines)


def render(body: str) -> str:
    body = body.strip().lstrip("⚪️🔴🟡🟢 ").strip()
    if not body or len(body) > 3000:
        raise ValueError("Текст должен содержать от 1 до 3000 символов.")
    if OPERATIONAL.search(body) or re.search(r"\d\s*%|https?://|t\.me/", body):
        raise ValueError("Убери из черновика оперативные детали, проценты и внешние ссылки.")
    return f"⚪ {body}\n\n{FOOTER}"
