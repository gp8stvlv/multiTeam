"""A conservative gate for the one-planner lookup of a named menu item."""
import re
from unicodedata import normalize


OPENING = re.compile(r"^(?:найди|хочу|покажи|посоветуй|порекомендуй|предложи|подбери)\s+(?:мне\s+)?")
TITLE = re.compile(r"[a-zа-я]+(?:[ -][a-zа-я]+)*")
JOIN_WORDS = {"с", "со", "в", "во", "на", "из", "по", "под", "with", "in", "on", "of"}
GUARD_WORDS = {"и", "или", "либо", "но", "а", "не", "ни", "без", "безо", "кроме", "исключая", "до", "от",
               "дешевле", "дороже", "меньше", "больше", "and", "or", "not", "no", "without", "except", "under"}


def normalize_title(text: str) -> str:
    return " ".join(normalize("NFC", text).casefold().translate(str.maketrans("ё‐‑–—", "е----")).split())


def literal_query_name(query: str) -> str | None:
    if len(query) > 100:
        return None
    name = OPENING.sub("", normalize_title(query).removesuffix(".")).strip()
    if (name.startswith("«") and name.endswith("»")) or (name.startswith('"') and name.endswith('"')):
        name = name[1:-1].strip()
    if not TITLE.fullmatch(name):
        return None
    words = set(name.replace("-", " ").split())
    if len(words - JOIN_WORDS) < 2 or words & GUARD_WORDS or any(word.startswith(("аллерг", "allerg")) for word in words):
        return None
    return name
