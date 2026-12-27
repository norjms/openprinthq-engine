"""A camera address in its proper form, with a plain password in it or an encoded one.

``rtsp://cam:p@ss/w#rd@192.0.2.13/stream`` is what people type, while an address needs the ``/`` and ``#`` of a
password as ``%2F`` and ``%23``. ``proper_camera_url`` reads where the login ends and encodes it once; an address that
is already encoded comes back as it was. The hub's farm does the same for the cameras added there (openprinthq,
farm/control-plane/src/camera-address.js); keep the two alike.
"""

import re
from urllib.parse import quote, unquote, urlsplit

_SCHEME = re.compile(r"(?:rtsps?|rtmp|https?)://", re.IGNORECASE)
_HOST = re.compile(r"(?:\[[0-9a-f:.]{1,64}\]|[\w.-]{1,253})(?::\d{1,5})?(?=[/?#]|$)", re.IGNORECASE)
_PLAIN_HOST = re.compile(r"\[|\d{1,3}(?:\.\d{1,3}){3}(?::|$)|localhost(?::|$)", re.IGNORECASE)
# What a login that is already encoded may hold.
_ENCODED = re.compile(r"(?:[A-Za-z0-9\-._:~!$&'()*+,;=@]|%[0-9A-Fa-f]{2})*")
_SAFE = "!'()*-._~"
_MAX_LENGTH = 1000
_MASK = "[REDACTED]"  # what a reader is shown in place of a login, and may send back


def _login_end(rest: str) -> int | None:
    """The index of the ``@`` that ends the login, -1 without one, None when it can be read in two ways."""
    ats = [(m.start(), h.group()) for m in re.finditer("@", rest) if (h := _HOST.match(rest, m.end()))]
    cut = re.search(r"[/?#]", rest)
    authority = cut.start() if cut else len(rest)
    usual = [a for a in ats if a[0] < authority]
    later = [a for a in ats if a[0] > authority]
    end = usual[-1][0] if usual else -1
    if not later:
        return end

    # Only a password with a /, ? or # in it puts the login's @ further on; else that @ belongs to the path.
    at_start = _HOST.match(rest)
    first = usual[-1][1] if usual else (at_start.group() if at_start else None)
    numbered = [a for a in later if _PLAIN_HOST.match(a[1])]
    pick = later[0] if len(later) == 1 else numbered[0] if len(numbered) == 1 else None
    if pick and ":" not in rest[: pick[0]]:
        pick = None
    if first is None:
        return pick[0] if pick else None
    if (_PLAIN_HOST.match(first) and not numbered) or "://" in rest[authority : later[0][0]]:
        return end
    if pick and _PLAIN_HOST.match(pick[1]) and not _PLAIN_HOST.match(first):
        return pick[0]
    return None


def _proper(part: str, encoded: bool) -> str:
    if not encoded:
        return quote(part, safe=_SAFE)
    try:
        return quote(unquote(part, errors="strict"), safe=_SAFE)
    except UnicodeDecodeError:  # escapes of another character set than UTF-8 stay as they are
        return part.replace(":", "%3A").replace("@", "%40")


def proper_camera_url(url: str | None) -> str | None:
    """*url* with its login encoded once. Anything it cannot read for certain comes back unchanged."""
    text = (url or "").strip()
    scheme = _SCHEME.match(text)
    if not scheme or len(text) > _MAX_LENGTH or "@" not in text or _MASK in text:
        return url
    rest = text[scheme.end() :]
    end = _login_end(rest)
    if end is None or end < 0:
        return url
    login, tail = rest[:end], rest[end + 1 :]
    if re.search(r"\s", tail):
        return url
    try:
        urlsplit(scheme.group() + tail)
        encoded = _ENCODED.fullmatch(login) is not None
        user, colon, password = login.partition(":")
        return f"{scheme.group()}{_proper(user, encoded)}{colon}{_proper(password, encoded)}@{tail}"
    except ValueError:  # a bad host, or text that is not Unicode
        return url
