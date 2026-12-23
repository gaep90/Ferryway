"""The forms a secret is searched in, shared by the secrets suite (``leak_scan.py``) and the
end-to-end tests (``tests/e2e/stage4.py`` loads this file by path): standard library only."""

import base64
import json
from urllib.parse import quote, quote_plus


def base64_forms(value: bytes) -> list[tuple[str, str]]:
    """Substrings any base64 encoding of ``value`` contains, whatever bytes come before it:
    the characters that depend only on ``value`` at each of the three alignments."""
    out: list[tuple[str, str]] = []
    for offset in range(3):
        encoded = base64.b64encode(b"\0" * offset + value).decode()
        start = -(-offset * 4 // 3)  # characters touched by the leading bytes
        end = (offset + len(value)) // 3 * 4  # the last full group
        middle = encoded[start:end]
        if len(middle) >= 8:
            out.append((f"base64@{offset}", middle))
            urlsafe = middle.replace("+", "-").replace("/", "_")
            if urlsafe != middle:
                out.append((f"base64url@{offset}", urlsafe))
    return out


def unique(found: dict[str, str]) -> list[tuple[str, str]]:
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for name, text in found.items():
        if text not in seen:
            seen.add(text)
            out.append((name, text))
    return out


def forms(value: str) -> list[tuple[str, str]]:
    """``(form name, text)`` for every form a canary is searched in."""
    raw = value.encode()
    found: dict[str, str] = {"raw": value}
    found["json"] = json.dumps(value)[1:-1]
    found["json_ascii"] = json.dumps(value, ensure_ascii=True)[1:-1]
    found["url"] = quote(value, safe="")
    found["url_plus"] = quote_plus(value, safe="")
    found["hex"] = raw.hex()
    found["HEX"] = raw.hex().upper()
    found.update(base64_forms(raw))
    return unique(found)
