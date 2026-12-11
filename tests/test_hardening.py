"""Security hardening: URL allow-list, header injection, token auth, credential policy."""

import asyncio
import logging

import httpx
import pytest
from starlette.middleware import Middleware

from icloud_mcp import calendar, contacts, mail_utils, server
from icloud_mcp.config import _parse_categories, config
from icloud_mcp.urls import ensure_dav_url, is_service_host

EVENT = "https://p72-caldav.icloud.com/123/calendars/home/x.ics"
CAL = "https://p72-caldav.icloud.com/123/calendars/home/"
CARD = "https://p12-contacts.icloud.com/123/carddavhome/card/abc.vcf"


def test_service_hosts():
    assert is_service_host("p72-caldav.icloud.com", "caldav")
    assert is_service_host("caldav.icloud.com", "caldav")
    assert is_service_host("contacts.icloud.com", "carddav")
    assert is_service_host("p12-contacts.icloud.com", "carddav")
    # each service only reaches its own hosts
    assert not is_service_host("p12-contacts.icloud.com", "caldav")
    assert not is_service_host("p72-caldav.icloud.com", "carddav")
    for host in ["icloud.com.attacker.net", "attacker.com", "www.icloud.com", "idmsa.apple.com", "x.me.com"]:
        assert not is_service_host(host, "caldav")


def test_ensure_dav_url_accepts_list_tool_ids():
    assert ensure_dav_url(EVENT, "caldav", "event", "item") == EVENT
    assert ensure_dav_url(CAL, "caldav", "calendar", "collection") == CAL
    assert ensure_dav_url(CARD, "carddav", "contact", "item") == CARD
    # explicit default port and host case are normalised away
    assert ensure_dav_url("https://P72-CalDAV.icloud.com:443/123/calendars/home/", "caldav", "calendar") == CAL
    assert ensure_dav_url(EVENT.replace("x.ics", "a%40b.ics"), "caldav", "event", "item").endswith("a%40b.ics")


@pytest.mark.parametrize(
    "bad",
    [
        "https://attacker.com/x.ics",
        "http://p72-caldav.icloud.com/1/calendars/h/x.ics",
        "https://user:pw@p72-caldav.icloud.com/1/calendars/h/x.ics",
        "https://attacker.example@p72-caldav.icloud.com/1/calendars/h/x.ics",
        "p72-caldav.icloud.com/x.ics",
        "",
        # the reported bypass: requests ends the host at the backslash
        "https://attacker.example\\.caldav.icloud.com/1/c/h/x.ics",
        "https://attacker.example\\@p72-caldav.icloud.com/1/c/h/x.ics",
        "https://attacker.example\t.caldav.icloud.com/1/c/h/x.ics",
        "https://attacker.example%2f.caldav.icloud.com/1/c/h/x.ics",
        "https://attacker.example%5c.caldav.icloud.com/1/c/h/x.ics",
        "https://p72-caldav.icloud.com:8443/1/calendars/h/x.ics",
        "https://p72-caldav.icloud.com/1/calendars/h/x.ics?x=1",
        "https://p72-caldav.icloud.com/1/calendars/h/x.ics#f",
        "https://p72-caldav.icloud.com/1/calendars/h/x%zz.ics",
        "https://p72-caldav.icloud.com/1/calendars/h/x y.ics",
        # dot segments resolve to the parent collection (follow-up report)
        "https://p72-caldav.icloud.com/1/calendars/h/x/..",
        "https://p72-caldav.icloud.com/1/calendars/h/x/%2e%2e",
        "https://p72-caldav.icloud.com/1/calendars/h/x/.%2E",
        "https://p72-caldav.icloud.com/1/calendars/./h/x.ics",
        "https://p72-caldav.icloud.com/1/calendars/h/../x.ics",
        "https://p72-caldav.icloud.com/1/calendars//h/x.ics",
        "https://p72-caldav.icloud.com/1/calendars/h%2fx.ics",
        "https://p72-caldav.icloud.com/1/calendars/h%5cx.ics",
    ],
)
def test_ensure_dav_url_rejects(bad):
    with pytest.raises(ValueError):
        ensure_dav_url(bad, "caldav", "event", "item")


def test_item_vs_collection_shape():
    with pytest.raises(ValueError, match="single item"):
        ensure_dav_url(CAL, "caldav", "event", "item")
    with pytest.raises(ValueError, match="single item"):
        ensure_dav_url("https://p72-caldav.icloud.com/x.ics", "caldav", "event", "item")
    with pytest.raises(ValueError, match="ending in"):
        ensure_dav_url(EVENT, "caldav", "calendar", "collection")


def test_calendar_client_refuses_foreign_host():
    with pytest.raises(ValueError, match="untrusted host"):
        calendar._client_for_url("https://evil.example/cal/", "me@icloud.com", "pw", "collection", "calendar")


def test_contacts_refuse_foreign_and_calendar_hosts(monkeypatch):
    monkeypatch.setattr(contacts, "require_auth", lambda: ("me@icloud.com", "pw"))
    for url in ["https://evil.example/card.vcf", r"https://evil.example\.contacts.icloud.com/1/c/x.vcf", CAL, EVENT]:
        for fn in (contacts.get_contact, contacts.delete_contact):
            with pytest.raises(ValueError):
                fn(url)
        with pytest.raises(ValueError):
            contacts.update_contact(url, name="x")


class _Resp:
    def __init__(self, text, status=200, etag='"e1"'):
        self.text, self.status_code, self.headers = text, status, {"ETag": etag}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class _Session:
    def __init__(self, body):
        self.body, self.calls = body, []

    def get(self, url, **kw):
        self.calls.append(("GET", url, kw.get("headers")))
        return _Resp(self.body)

    def delete(self, url, **kw):
        self.calls.append(("DELETE", url, kw.get("headers")))
        return _Resp("", 204)


def test_contacts_delete_requires_a_vcard(monkeypatch):
    monkeypatch.setattr(contacts, "require_auth", lambda: ("me@icloud.com", "pw"))
    # an address book collection (or anything that is not one vCard) is refused
    session = _Session("<html>collection</html>")
    monkeypatch.setattr(contacts, "_get_carddav_session", lambda e, p: session)
    with pytest.raises(ValueError, match="not"):
        contacts.delete_contact("https://p12-contacts.icloud.com/123/carddavhome/card")
    assert not [c for c in session.calls if c[0] == "DELETE"]

    session = _Session("BEGIN:VCARD\r\nVERSION:3.0\r\nFN:A\r\nN:;A;;;\r\nEND:VCARD\r\n")
    monkeypatch.setattr(contacts, "_get_carddav_session", lambda e, p: session)
    contacts.delete_contact(CARD)
    assert session.calls[-1] == ("DELETE", CARD, {"If-Match": '"e1"'})


class _FakeObj:
    """Stands in for caldav.CalendarObjectResource."""

    body = ""
    deleted = []

    def __init__(self, client, url):
        self.url, self.etag = url, '"e1"'

    def load(self, multiget_fallback=True):
        import vobject

        self.vobject_instance = vobject.readOne(self.body) if self.body else None

    def delete(self, if_match=None):
        _FakeObj.deleted.append((self.url, if_match))


EVENT_ICS = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\nBEGIN:VEVENT\r\nUID:u1\r\nDTSTAMP:20260101T000000Z\r\nDTSTART:20260101T100000Z\r\nSUMMARY:s\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"


@pytest.fixture
def fake_caldav(monkeypatch):
    monkeypatch.setattr(calendar, "require_auth", lambda: ("me@icloud.com", "pw"))
    monkeypatch.setattr(calendar.caldav, "CalendarObjectResource", _FakeObj)
    _FakeObj.deleted = []
    return _FakeObj


def test_delete_event_refuses_calendar_url(fake_caldav):
    for url in [CAL, CAL.rstrip("/"), CARD, EVENT + "/..", EVENT + "/%2E%2E"]:
        with pytest.raises(ValueError):
            calendar.delete_event(url)
    assert fake_caldav.deleted == []


@pytest.mark.parametrize(
    "body",
    [
        "",  # load failed / nothing there
        "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:A\r\nEND:VCARD\r\n",
        EVENT_ICS.replace("END:VCALENDAR", "BEGIN:VEVENT\\r\\nUID:u2\\r\\nDTSTART:20260102T100000Z\\r\\nEND:VEVENT\\r\\nEND:VCALENDAR"),  # whole-calendar export
    ],
)
def test_delete_event_refuses_non_event(fake_caldav, body):
    fake_caldav.body = body
    with pytest.raises(ValueError):
        calendar.delete_event(EVENT)
    assert fake_caldav.deleted == []


def test_delete_event_deletes_checked_version(fake_caldav):
    fake_caldav.body = EVENT_ICS
    result = calendar.delete_event(EVENT)
    assert result["status"] == "success"
    assert fake_caldav.deleted == [(EVENT, '"e1"')]


def test_parse_recipients_validates_and_rejects_injection():
    assert mail_utils.parse_recipients("a@x.com, Bob <b@x.com>;c@x.com") == [
        "a@x.com",
        "Bob <b@x.com>",
        "c@x.com",
    ]
    with pytest.raises(ValueError, match="line breaks"):
        mail_utils.parse_recipients("a@x.com\r\nBcc: victim@x.com")
    with pytest.raises(ValueError, match="Invalid email"):
        mail_utils.parse_recipients("not-an-address")
    with pytest.raises(ValueError, match="line breaks"):
        mail_utils.validate_header_text("Hi\nX-Injected: 1", "subject")
    assert mail_utils.bare_addresses(["Bob <b@x.com>", "a@x.com"]) == ["b@x.com", "a@x.com"]


def test_clean_rich_text_modes(monkeypatch):
    html = "Reynier Park<br>2803 Reynier Ave<br><b>LA</b>"
    monkeypatch.setattr(config, "HTML_MODE", "text")
    assert "<br>" not in mail_utils.clean_rich_text(html)
    assert "Reynier Park" in mail_utils.clean_rich_text(html)
    assert mail_utils.clean_rich_text("plain, text") == "plain, text"
    monkeypatch.setattr(config, "HTML_MODE", "raw")
    assert mail_utils.clean_rich_text(html) == html
    monkeypatch.setattr(config, "HTML_MODE", "markdown")
    rendered = mail_utils.clean_rich_text('See <a href="https://x.test/map">map</a><br><b>LA</b><ul><li>one</li></ul>')
    assert "[map](https://x.test/map)" in rendered and "**LA**" in rendered and "- one" in rendered


def test_parse_categories():
    assert _parse_categories(None) == {"calendar", "contacts", "email"}
    assert _parse_categories("mail, Calendar") == {"email", "calendar"}
    with pytest.raises(ValueError):
        _parse_categories("calendar,bogus")
    with pytest.raises(ValueError):
        _parse_categories(" , ")


def test_http_credential_policy(monkeypatch, caplog):
    monkeypatch.setattr(config, "FALLBACK_EMAIL", "a@icloud.com")
    monkeypatch.setattr(config, "FALLBACK_PASSWORD", "pw")

    monkeypatch.setattr(config, "MCP_AUTH_TOKEN", None)
    monkeypatch.setattr(config, "ALLOW_ENV_CREDENTIALS", None)
    with caplog.at_level(logging.WARNING):
        assert server._http_credential_policy() == []
    assert config.ENV_CREDENTIALS_ACTIVE is False
    assert "ignored over HTTP" in caplog.text

    monkeypatch.setattr(config, "MCP_AUTH_TOKEN", "s3cret")
    middleware = server._http_credential_policy()
    assert config.ENV_CREDENTIALS_ACTIVE is True
    assert len(middleware) == 1

    monkeypatch.setattr(config, "MCP_AUTH_TOKEN", None)
    monkeypatch.setattr(config, "ALLOW_ENV_CREDENTIALS", True)
    server._http_credential_policy()
    assert config.ENV_CREDENTIALS_ACTIVE is True

    config.ENV_CREDENTIALS_ACTIVE = True  # restore for other tests


def test_env_credentials_ignored_when_inactive(monkeypatch):
    from icloud_mcp import auth

    monkeypatch.setattr(auth, "_request_headers", lambda: {})
    monkeypatch.setattr(config, "ENV_CREDENTIALS_ACTIVE", False)
    with pytest.raises(auth.AuthenticationError):
        auth.get_credentials()


def test_token_middleware():
    app = server.mcp.http_app(
        path="/mcp", middleware=[Middleware(server.TokenAuthMiddleware, token="s3cret")]
    )

    async def run():
        transport = httpx.ASGITransport(app=app)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            health = await client.get("/health")
            anon = await client.post("/mcp", json={})
            wrong = await client.post("/mcp", json={}, headers={"Authorization": "Bearer nope"})
            bearer = await client.post("/mcp", json={}, headers={"Authorization": "Bearer s3cret"})
            header = await client.post("/mcp", json={}, headers={"X-MCP-Token": "s3cret"})
            return health.status_code, anon.status_code, wrong.status_code, bearer.status_code, header.status_code

    health, anon, wrong, bearer, header = asyncio.run(run())
    assert health == 200
    assert anon == 401 and wrong == 401
    assert bearer != 401 and header != 401


def test_redact_secrets(monkeypatch):
    from icloud_mcp import auth

    monkeypatch.setattr(auth, "get_credentials", lambda: ("a@icloud.com", "hunter2"))
    assert auth.redact_secrets("login failed for hunter2 at host") == "login failed for *** at host"


def test_send_allowlist(monkeypatch):
    monkeypatch.setattr(config, "EMAIL_SEND_ALLOWLIST", frozenset({"@ok.test", "vip@other.test"}))
    mail_utils.check_recipients_allowed(["a@ok.test", "VIP@other.test"])
    with pytest.raises(PermissionError, match="EMAIL_SEND_ALLOWLIST"):
        mail_utils.check_recipients_allowed(["a@ok.test", "x@evil.test"])
    monkeypatch.setattr(config, "EMAIL_SEND_ALLOWLIST", frozenset())
    mail_utils.check_recipients_allowed(["anyone@anywhere.test"])


def test_attendees_respect_allowlist(monkeypatch):
    monkeypatch.setattr(config, "EMAIL_SEND_ALLOWLIST", frozenset({"@ok.test"}))
    assert calendar._validate_attendees(["Bob <bob@ok.test>", "amy@ok.test"]) == ["bob@ok.test", "amy@ok.test"]
    with pytest.raises(PermissionError):
        calendar._validate_attendees(["x@evil.test"])
    with pytest.raises(ValueError):
        calendar._validate_attendees(["not-an-address"])
