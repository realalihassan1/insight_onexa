"""
Compare AI-quoted evidence with the text it claims to come from.

The grounding rule stays strict: a verified fact must be an excerpt of the
cited source. Only differences that carry no meaning are ignored: letter
case, runs of whitespace, typographic versus plain quotes and dashes, and
how a page address is written (scheme, "www.", trailing slash).
"""

import re
import unicodedata
from urllib.parse import urlsplit

_PUNCTUATION = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'", "\u2032": "'", "`": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u2033": '"',
    "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2014": "-", "\u2212": "-",
    "\u200b": None, "\u200c": None, "\u200d": None, "\ufeff": None, "\u00ad": None,
})


def normalize_text(value):
    text = unicodedata.normalize("NFKC", str(value or "")).translate(_PUNCTUATION)
    return re.sub(r"\s+", " ", text).strip().casefold()


def contains(source_text, excerpt):
    """True when the excerpt is literally in the source (see module docstring)."""
    needle = normalize_text(excerpt).strip(" .\"'")
    return bool(needle) and needle in normalize_text(source_text)


def _url_key(value):
    raw = str(value or "").strip()
    if "://" not in raw:
        return ""
    p = urlsplit(raw)
    host = p.netloc.lower().removeprefix("www.")
    return f"{host}{p.path.rstrip('/')}" + (f"?{p.query}" if p.query else "")


def resolve_source(source, known):
    """The entry of `known` (page URLs / source labels) that `source` names, or ''."""
    raw = str(source or "").strip()
    if raw in known:
        return raw
    key = _url_key(raw)
    if key:
        return next((k for k in known if _url_key(k) == key), "")
    folded = normalize_text(raw)
    return next((k for k in known if normalize_text(k) == folded), "")
