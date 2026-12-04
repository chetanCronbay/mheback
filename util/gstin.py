"""GSTIN (Indian GST registration number) checks, used for the GSTIN on quote/rental requests.

A GSTIN has 15 characters: 2-digit state code, the holder's 10-character PAN, the entity number
for that PAN (1-9, A-Z), the letter Z, and a check character computed from the first 14.
These checks catch typos; they don't confirm the number is registered with the GST portal.
"""
import re

GSTIN_LENGTH = 15
GSTIN_PATTERN = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
_CHARSET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def normalize_gstin(value) -> str:
    """Upper case without spaces or dashes ("29abcde 1234f1z5" -> "29ABCDE1234F1Z5")."""
    return re.sub(r"[\s\-]+", "", str(value or "")).upper()


def gstin_check_char(first14: str) -> str:
    """The 15th character of a GSTIN, computed from its first 14 (mod-36 checksum)."""
    total = 0
    for index, char in enumerate(first14):
        product = _CHARSET.index(char) * (2 if index % 2 else 1)
        total += product // 36 + product % 36
    return _CHARSET[(36 - total % 36) % 36]


def gstin_error(gstin: str):
    """Why a (normalized) GSTIN is not valid, or None when it is."""
    if len(gstin) != GSTIN_LENGTH:
        return f"A GSTIN has {GSTIN_LENGTH} characters (this one has {len(gstin)})."
    if not GSTIN_PATTERN.match(gstin):
        return "This doesn't look like a GSTIN. Format: 2-digit state code, PAN, entity number, Z, check character (e.g. 29ABCDE1234F1ZW)."
    if not 1 <= int(gstin[:2]) <= 38 and gstin[:2] not in ("97", "99"):
        return "The first two digits must be a valid state code."
    if gstin_check_char(gstin[:14]) != gstin[14]:
        return "This GSTIN has a typo: its last character doesn't match the rest."
    return None
