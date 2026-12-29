import re
import unicodedata

_NOISE = {"feat", "ft", "featuring", "official", "audio", "video", "remaster", "remastered", "lyrics"}


def normalize(value: str) -> str:
    #----- Case, accent and punctuation insensitive; non-Latin letters and vowel signs are kept
    text = unicodedata.normalize("NFKD", value or "").casefold()
    text = "".join(c for c in text if not 0x300 <= ord(c) <= 0x36F)
    text = "".join(" " if unicodedata.category(c)[0] in "PSZC" else c for c in text)
    return re.sub(r"\s+", " ", text).strip()


def query_tokens(query: str) -> list:
    words = normalize((query or "")[:200]).split()
    return ([w for w in words if w not in _NOISE] or words)[:12]
