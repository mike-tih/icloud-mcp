"""Guard against credential exfiltration through attacker-controlled URLs.

Calendar, event and contact IDs are full URLs that the server later requests
with the user's Basic-auth credentials attached. An ID can come from a prompt
injection, so every ID is validated strictly and then *rebuilt* from its parsed
parts: the HTTP client only ever sees a URL whose host we checked.

Rules:
- https only, no user info, port 443 or none, no query or fragment;
- only plain URL characters (no backslash, whitespace, control characters);
- the host is a plain DNS name belonging to the service the tool talks to:
  ``caldav.icloud.com`` / ``pNN-caldav.icloud.com`` for calendars,
  ``contacts.icloud.com`` / ``pNN-contacts.icloud.com`` for contacts, plus the
  host of ``CALDAV_SERVER`` / ``CARDDAV_SERVER`` respectively;
- no ``.``/``..``/empty path segments and no encoded ``/`` or ``\\``, also
  after percent-decoding (clients and servers resolve them);
- ``kind="item"`` (one event or contact) must not end in ``/``;
  ``kind="collection"`` (a calendar) must.
"""

import re
from typing import Literal
from urllib.parse import unquote, urlsplit

from urllib3.util import parse_url

from .config import config

Service = Literal["caldav", "carddav"]
Kind = Literal["item", "collection"]

# RFC 3986 unreserved + sub-delims + ":/@" + "%" for percent-escapes in the path.
# "?", "#", "[" and "]" are left out: DAV IDs never carry a query, fragment or IPv6 host.
_URL_CHARS = re.compile(r"[A-Za-z0-9\-._~:/@!$&'()*+,;=%]+")
_DNS_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")

_ICLOUD_HOSTS: dict[Service, re.Pattern[str]] = {
    "caldav": re.compile(r"(?:p\d{1,3}-)?caldav\.icloud\.com"),
    "carddav": re.compile(r"(?:p\d{1,3}-)?contacts\.icloud\.com"),
}


def _configured_host(service: Service) -> str | None:
    server = config.CALDAV_SERVER if service == "caldav" else config.CARDDAV_SERVER
    try:
        host = urlsplit(server).hostname
    except ValueError:
        return None
    return host.lower() if host else None


def is_service_host(host: str, service: Service) -> bool:
    """True if ``host`` is a plain DNS name that belongs to ``service``."""
    host = (host or "").lower()
    if not _DNS_HOST.fullmatch(host):
        return False
    return bool(_ICLOUD_HOSTS[service].fullmatch(host)) or host == _configured_host(service)


def ensure_dav_url(url: str, service: Service, what: str, kind: Kind | None = None) -> str:
    """Validate a calendar/event/contact ID and return a canonical URL rebuilt from it.

    Raises ValueError if the ID is not an https URL on a host of ``service``.
    Callers must use the returned value, never the original string.
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError(f"{what} URL/ID is empty")
    url = url.strip()
    hint = f"{what} must be a full https URL exactly as returned by the list tools, got: {url!r}"
    if not _URL_CHARS.fullmatch(url) or _PERCENT.search(url):
        raise ValueError(hint)
    parts = urlsplit(url)
    if parts.scheme.lower() != "https" or parts.query or parts.fragment:
        raise ValueError(hint)
    if "@" in parts.netloc:
        raise ValueError(f"{what} URL must not contain credentials")
    try:
        port = parts.port
    except ValueError as e:
        raise ValueError(hint) from e
    if port not in (None, 443):
        raise ValueError(f"{what} URL must not use a custom port")
    host = (parts.hostname or "").lower()
    if not is_service_host(host, service):
        raise ValueError(
            f"Refusing to use {what} URL on untrusted host {host!r}; "
            f"only iCloud {'CalDAV' if service == 'caldav' else 'CardDAV'} hosts are allowed."
        )
    path = parts.path or "/"
    if not path.startswith("/"):
        raise ValueError(hint)
    # HTTP clients resolve "." and ".." before sending, and servers may decode
    # escapes, so ".../event.ics/.." or ".../%2e%2e" would reach the parent
    # collection. Refuse dot segments, empty segments and encoded separators.
    for segment in path.strip("/").split("/") if path != "/" else []:
        decoded = unquote(segment)
        if decoded in ("", ".", "..") or "/" in decoded or "\\" in decoded:
            raise ValueError(f"{what} URL must not contain '.', '..', empty or encoded path segments: {url!r}")
    if kind == "item" and (path.endswith("/") or path.strip("/").count("/") < 1):
        raise ValueError(f"{what} ID must point to a single item, not a collection: {url!r}")
    if kind == "collection" and not path.endswith("/"):
        raise ValueError(f"{what} ID must be a calendar URL ending in '/': {url!r}")

    canonical = f"https://{host}{path}"
    # Belt and braces: the parser requests/urllib3 use must see the same host.
    if (parse_url(canonical).host or "").lower() != host:
        raise ValueError(hint)
    return canonical
