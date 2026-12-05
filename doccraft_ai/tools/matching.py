"""Small helpers to compare what a document says with what Odoo knows."""

import difflib
import re
import unicodedata
from datetime import date, datetime

LEGAL_FORMS = re.compile(
    r"\b(gmbh|mbh|ag|kg|ohg|ug|llc|l\.l\.c|ltd|limited|inc|incorporated|corp|corporation|co|company|plc|"
    r"sa|sas|sarl|sàrl|eurl|srl|spa|s\.p\.a|bv|b\.v|nv|n\.v|oy|ab|as|aps|wll|w\.l\.l|fze|fzco|fzc|fz llc|"
    r"est|establishment|trading|group|holding|pty|pte|pvt|private|public|sl|s\.l|sa de cv|ltda|lda|"
    r"a\.s|a\.ş|ltd\.? şti|şti|ş\.t\.i|ооо|zao|oao|kk|k\.k)\b\.?",
    re.IGNORECASE,
)
FREE_MAIL = {
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "yahoo.com", "icloud.com",
    "me.com", "aol.com", "gmx.de", "gmx.net", "web.de", "proton.me", "protonmail.com", "mail.com",
    "yandex.ru", "orange.fr", "free.fr", "wanadoo.fr", "libero.it", "qq.com", "163.com",
}


def clean_text(value, limit=None):
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:limit] if limit else text


def to_float(value):
    """A number from an AI answer, which may be a number or text like "1.234,50"."""
    if isinstance(value, bool) or value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    text = re.sub(r"[^\d,.\-]", "", str(value))
    if not text:
        return 0.0
    if "," in text and "." in text:
        # the last separator is the decimal one
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        head, _sep, tail = text.rpartition(",")
        text = head.replace(",", "") + "." + tail if len(tail) != 3 else text.replace(",", "")
    try:
        return float(text)
    except ValueError:
        return 0.0


def to_date(value):
    """A date from "YYYY-MM-DD" (what the AI is asked for), or False."""
    if isinstance(value, (date, datetime)):
        return value if isinstance(value, date) and not isinstance(value, datetime) else value.date()
    text = clean_text(value)
    match = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", text)
    if not match:
        return False
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return False


def vat_key(value):
    """VAT number reduced to letters and digits, upper case."""
    return re.sub(r"[^0-9A-Z]", "", str(value or "").upper())


def same_vat(a, b):
    a, b = vat_key(a), vat_key(b)
    if not a or not b or len(a) < 5 or len(b) < 5:
        return False
    if a == b:
        return True
    # one written with the country prefix, the other without
    strip = lambda v: v[2:] if v[:2].isalpha() else v  # noqa: E731
    return strip(a) == strip(b) and len(strip(a)) >= 5


def account_key(value):
    return re.sub(r"[^0-9A-Z]", "", str(value or "").upper())


def name_key(value):
    """A company name without accents, punctuation and legal form, for comparison."""
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode() or str(value or "")
    text = LEGAL_FORMS.sub(" ", text.lower())
    text = re.sub(r"[^\w]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def similarity(a, b):
    a, b = name_key(a), name_key(b)
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def line_key(value):
    """A line description reduced for comparison with earlier lines."""
    text = name_key(value)
    text = re.sub(r"\b\d+([.,]\d+)?\b", " ", text)  # quantities, sizes, dates
    return re.sub(r"\s+", " ", text).strip()[:80]


def email_domain(email):
    match = re.search(r"@([\w.-]+\.\w+)", str(email or "").lower())
    if not match or match.group(1) in FREE_MAIL:
        return ""
    return match.group(1)


def web_domain(url):
    match = re.search(r"^(?:https?://)?(?:www\.)?([\w.-]+\.\w+)", clean_text(url).lower())
    return match.group(1) if match else ""
