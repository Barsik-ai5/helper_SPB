"""Editorial rules for the evening civil-information digest."""

import re
from datetime import date, timedelta

MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
HEADING = re.compile(
    r"^[^\w]*(?:вечерний\s+)?прогноз(?:\s+обстановки)?\s+на\s+ночь\s+с\s+(\d{1,2})"
    r"(?:\s+([а-я]+))?\s+на\s+(\d{1,2})\s+([а-я]+)\b",
    re.IGNORECASE,
)
FOLLOWUP_HEADING = re.compile(
    r"^[^\w]*(?:доп(?:олнительный|\.)?\s*прогноз|"
    r"дополнение\s+к\s+(?:(?:вечернему|ночному|основному)\s+)?прогнозу|"
    r"(?:обновление|уточнение)\s+(?:вечернего\s+|ночного\s+)?прогноза)\b",
    re.IGNORECASE,
)
LOCAL_REGIONS = (
    ("petersburg", "Санкт-Петербург", "Санкт-Петербурга",
     re.compile(r"\b(?:(?:санкт[-‑ ])?петербург\w*|спб)\b", re.I)),
    ("leningrad", "Ленинградская область", "Ленинградской области",
     re.compile(r"\b(?:ленинградск\w*\s+област\w*|ленобласт\w*)\b", re.I)),
)
OPERATIONAL = re.compile(
    r"\b(?:курс\w*|маршрут\w*|вектор\w*|направлени\w*|координат\w*|"
    r"прол[её]т\w*|вылет\w*|перехва\w*|позици\w*|расч[её]т\w*|"
    r"пво|пораж\w*|сбит\w*|сбил\w*|прорыв\w*|зафиксир\w*|"
    r"летит|летят|траектори\w*|вероятност\w*|шанс\w*)\b|[→➜➡]",
    re.I,
)
REASSURANCE = re.compile(
    r"\b(?:угроз\w*\s+(?:нет|отсутств\w*|не\s+ожида\w*)|нет\s+угроз\w*|"
    r"без\s+угроз\w*|в\s+безопасности|ничего\s+не\s+угрожает|можно\s+спокойно\s+спать)\b", re.I,
)
ATTACK_PREDICTION = re.compile(
    r"\b(?:(?:ожида\w*|предполага\w*|прогнозиру\w*|возмож\w*)[^.\n]{0,40}"
    r"(?:атак\w*|нал[её]т\w*|удар\w*|бпла|дрон\w*)|"
    r"цел[ья]ми|целью|(?:мест\w*|район\w*)\s+(?:пуск\w*|удар\w*)|"
    r"\d\s+(?:бпла|дрон\w*)|перемещени\w*\s+(?:бпла|дрон\w*))\b", re.I,
)
LINK = "https://t.me/RadarLO_SPB"
FOOTER = (
    "Прогноз предварительный.\n\n"
    "📡 Дозор.ру | Питер и Ленинградская область — Подписаться"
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


def compact(text: str) -> str:
    return " ".join(text.split())


def format_digest(digest, night: date, previous=()) -> str | None:
    """Compose verified metadata around the model's editorial text."""
    tomorrow = night + timedelta(days=1)
    first_month = f" {MONTHS[night.month - 1]}" if night.month != tomorrow.month else ""
    period = f"на ночь с {night.day}{first_month} на {tomorrow.day} {MONTHS[tomorrow.month - 1]}"
    followup = bool(previous)
    heading = f"{'Дополнение к сводке' if followup else 'Вечерняя сводка'} {period}"
    previous_text = compact(" ".join(previous)).casefold()
    blocks = []
    if digest["sourceNote"] and compact(digest["sourceNote"]).casefold() not in previous_text:
        blocks.append(digest["sourceNote"])
    if digest["authorityQuote"] and compact(digest["authorityQuote"]).casefold() not in previous_text:
        quote = digest["authorityQuote"].rstrip(".")
        blocks.append(f'Канал приводит цитату ведомства «{digest["quotedAuthority"]}» — «{quote}».')
    if digest["recommendations"] and compact(digest["recommendations"]).casefold() not in previous_text:
        if blocks:
            blocks[-1] += " " + digest["recommendations"]
        else:
            blocks.append(digest["recommendations"])
    if followup and not blocks:
        return None
    if not followup:
        existing = " ".join(blocks)
        missing = []
        uncertain = []
        explicit = []
        for key, label, genitive, pattern in LOCAL_REGIONS:
            state = digest[key]
            if state == "mentioned" and not pattern.search(existing):
                explicit.append(label)
            elif state == "absent":
                missing.append(genitive)
            elif state == "unclear":
                uncertain.append(genitive)
        mentions = []
        if explicit:
            mentions.append("В публикации прямо " + ("упоминаются " if len(explicit) > 1 else "упоминается ")
                            + " и ".join(explicit) + ".")
        if missing:
            mentions.append("В гражданской части нет отдельных упоминаний " + " и ".join(missing) + ".")
        if uncertain:
            mentions.append("По читаемым материалам не удалось проверить упоминания " + " и ".join(uncertain) + ".")
        if mentions:
            blocks.append(" ".join(mentions))
    body = "\n\n".join([heading, *blocks])
    render(body)
    return body


def render(body: str) -> str:
    body = body.strip().lstrip("⚪️🔴🟡🟢 ").strip()
    if not body or len(body) > 3000:
        raise ValueError("Текст должен содержать от 1 до 3000 символов.")
    if (OPERATIONAL.search(body) or REASSURANCE.search(body) or ATTACK_PREDICTION.search(body)
            or re.search(r"\d\s*%|https?://|t\.me/", body, re.I)):
        raise ValueError("Убери оперативные детали, оценки угрозы и внешние ссылки.")
    return f"⚪ {body}\n\n{FOOTER}"
