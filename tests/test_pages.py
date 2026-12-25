"""Tests for the public landing page and the admin All Photos page.

Requests go through the whole ASGI app, so auth and redirects are covered. No
AWS calls happen: sign-in state is mocked. app.py reads a few env vars at import
time; dummy values are set here before it is imported.
"""
import os
import re
from pathlib import Path

import pytest
from unittest.mock import patch

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("COOKIE_SECRET_SSM_PARAM", "/test/cookie-secret")
os.environ.setdefault("PHOTOS_BUCKET", "test-photos-bucket")
os.environ.setdefault("FROM_EMAIL", "noreply@example.com")
os.environ.setdefault("BASE_URL", "https://photos.example.com")
os.environ.setdefault("ADMIN_EMAILS", "admin@example.com")

import app  # noqa: E402

pytestmark = pytest.mark.asyncio

ROOT = Path(app.__file__).parent


async def _get(path: str) -> tuple[int, dict[str, str], str]:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [],
        "server": ("photos.example.com", 443),
        "client": ("127.0.0.1", 1234),
    }
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await app.app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
    body = b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body"
    )
    return start["status"], headers, body.decode()


async def test_root_is_public_coming_soon_page():
    with patch.object(app, "get_current_email", return_value=None):
        status, _headers, body = await _get("/")

    assert status == 200
    assert "Coming soon" in body
    assert "All Photos" not in body


async def test_all_photos_redirects_to_login_when_signed_out():
    with patch.object(app, "get_current_email", return_value=None):
        status, headers, _body = await _get("/all_photos")

    assert status == 302
    assert headers["location"] == "/login"


async def test_all_photos_serves_admin_page_when_signed_in():
    with patch.object(app, "get_current_email", return_value="admin@example.com"):
        status, _headers, body = await _get("/all_photos")

    assert status == 200
    assert body == (ROOT / "all_photos.html").read_text()
    assert 'class="nav-link active" href="/all_photos"' in body


async def test_admin_pages_do_not_link_to_the_public_root():
    for page in ROOT.glob("*.html"):
        assert 'href="/"' not in page.read_text(), page.name


async def test_dockerfile_copies_every_page_app_reads():
    pages = re.findall(r'_HERE\.joinpath\("([^"]+)"\)', (ROOT / "app.py").read_text())
    dockerfile = (ROOT / "Dockerfile").read_text().split()
    assert pages
    assert [p for p in pages if p not in dockerfile] == []
