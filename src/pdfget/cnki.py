"""CNKI article identities. Download tickets are never article identifiers."""

from __future__ import annotations

import hashlib
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit


def is_cnki_url(value: str) -> bool:
    """Accept article/detail/URLID links, not arbitrary CNKI service URLs."""
    try:
        url = urlsplit(value.strip())
        host = (url.hostname or "").lower()
        return (
            url.scheme in {"http", "https"}
            and not url.username
            and not url.password
            and (host == "cnki.net" or host.endswith(".cnki.net"))
            and (
                url.path.lower().startswith("/urlid/")
                or "/article/abstract" in url.path.lower()
                or "/kcms/detail/" in url.path.lower()
                or "/kcms2/detail/" in url.path.lower()
                or url.path.lower().endswith("/detail.aspx")
            )
        )
    except ValueError:
        return False


def article_key(url: str) -> str:
    """Prefer native file identity, otherwise normalize the submitted locator."""
    parts = urlsplit(url)
    query = {k.lower(): v[0] for k, v in parse_qs(parts.query).items() if v}
    if query.get("filename"):
        return f"{query.get('dbcode', '')}:{query['filename']}".lower()
    stable = {
        k: v for k, v in query.items() if k not in {"language", "uniplatform", "from"}
    }
    return urlunsplit(
        (
            parts.scheme.lower(),
            parts.netloc.lower(),
            parts.path,
            urlencode(sorted(stable.items())),
            "",
        )
    )


def locator_hash(url: str) -> str:
    return hashlib.sha256(article_key(url).encode()).hexdigest()[:24]
