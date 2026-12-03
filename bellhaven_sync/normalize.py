"""Normalization helpers used for matching. They never change data, only compare it."""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

# Street suffixes and directions collapse to one canonical token so that
# "1250 Northwest Franklin Street" == "1250 NW Franklin St".
_STREET_TOKENS = {
    "street": "st", "st": "st", "str": "st",
    "avenue": "ave", "ave": "ave", "av": "ave",
    "road": "rd", "rd": "rd",
    "boulevard": "blvd", "blvd": "blvd",
    "drive": "dr", "dr": "dr",
    "lane": "ln", "ln": "ln",
    "pike": "pike", "pk": "pike", "pke": "pike",
    "court": "ct", "ct": "ct",
    "place": "pl", "pl": "pl",
    "parkway": "pkwy", "pkwy": "pkwy",
    "highway": "hwy", "hwy": "hwy",
    "circle": "cir", "cir": "cir",
    "terrace": "ter", "ter": "ter",
    "trail": "trl", "trl": "trl",
    "square": "sq", "sq": "sq",
    "north": "n", "n": "n", "south": "s", "s": "s",
    "east": "e", "e": "e", "west": "w", "w": "w",
    "northeast": "ne", "ne": "ne", "northwest": "nw", "nw": "nw",
    "southeast": "se", "se": "se", "southwest": "sw", "sw": "sw",
}

_PO_BOX = re.compile(r"^\s*p\.?\s*o\.?\s*box\b", re.IGNORECASE)

# Website care offerings -> CRM care_type picklist values.
CARE_TYPE_MAP = {
    "short-term rehabilitation & nursing": "Skilled Nursing",
    "short term rehabilitation & nursing": "Skilled Nursing",
    "rehabilitation & nursing": "Skilled Nursing",
    "skilled nursing": "Skilled Nursing",
    "assisted living": "Assisted Living",
    "memory support": "Memory Care",
    "memory care": "Memory Care",
    "independent living": "Independent Living",
}


def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()


def street_key(street: str) -> str:
    """Canonical street string, e.g. '199 Barks Road West' -> '199 barks rd w'."""
    if not street:
        return ""
    text = _ascii(street).lower()
    text = re.sub(r"[.,#]", " ", text)
    tokens = [_STREET_TOKENS.get(tok, tok) for tok in text.split()]
    return " ".join(tokens)


def is_po_box(street: str) -> bool:
    return bool(_PO_BOX.match(street or ""))


def zip5(value: str) -> str:
    digits = re.sub(r"\D", "", value or "")
    return digits[:5]


def city_key(city: str) -> str:
    return re.sub(r"\s+", " ", _ascii(city).lower().strip())


def state_key(state: str) -> str:
    return (state or "").strip().upper()


def phone_key(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    return digits[-10:] if len(digits) >= 10 else ""


def name_key(name: str) -> str:
    """Loose name form for similarity scoring (renames are still detected on the raw name)."""
    text = _ascii(name).lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9 ]", " ", text)
    text = re.sub(r"\bcentre\b", "center", text)
    text = re.sub(r"\bhealthcare\b", "health care", text)
    text = re.sub(r"\brehab\b", "rehabilitation", text)
    text = re.sub(r"^the\s+", "", text.strip())
    return re.sub(r"\s+", " ", text).strip()


def name_similarity(a: str, b: str) -> float:
    """0..1 similarity: best of character ratio and token-overlap ratio."""
    ka, kb = name_key(a), name_key(b)
    if not ka or not kb:
        return 0.0
    char_ratio = SequenceMatcher(None, ka, kb).ratio()
    ta, tb = set(ka.split()), set(kb.split())
    token_ratio = len(ta & tb) / len(ta | tb)
    return round(max(char_ratio, token_ratio), 3)


def person_key(name: str) -> str:
    return re.sub(r"\s+", " ", _ascii(name).lower().strip())


def map_care_offering(offering: str) -> str | None:
    return CARE_TYPE_MAP.get(re.sub(r"\s+", " ", (offering or "").strip().lower()))
