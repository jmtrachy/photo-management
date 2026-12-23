"""Tests for the admin dashboard endpoints in app.py.

The endpoint functions are called directly with the database layer mocked, so
no AWS calls happen. app.py reads a few env vars at import time; dummy values
are set here before it is imported.
"""
import os

import pytest
from unittest.mock import AsyncMock, patch

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("COOKIE_SECRET_SSM_PARAM", "/test/cookie-secret")
os.environ.setdefault("PHOTOS_BUCKET", "test-photos-bucket")
os.environ.setdefault("FROM_EMAIL", "noreply@example.com")
os.environ.setdefault("BASE_URL", "https://photos.example.com")
os.environ.setdefault("ADMIN_EMAILS", "admin@example.com")

import app  # noqa: E402

pytestmark = pytest.mark.asyncio


async def test_top_albums_returns_cards_in_db_order():
    items = [
        {
            "album_id": "a1",
            "title": "Lake",
            "view_count": 12,
            "download_count": 3,
            "created_at": 100,
            "event_date": 90,
            "cover_photo_id": "p1",
        },
        {"album_id": "a2", "title": "Hike", "view_count": 7, "created_at": 50},
    ]
    with patch.object(
        app.albums_db, "list_most_viewed_albums", AsyncMock(return_value=items)
    ) as mock_list, patch.object(
        app, "_derivative_url", side_effect=lambda pid, v: f"https://cdn/{pid}/{v}"
    ):
        result = await app.dashboard_top_albums(_email="admin@example.com")

    mock_list.assert_awaited_once_with(app.DASHBOARD_TOP_ALBUMS_LIMIT)
    assert app.DASHBOARD_TOP_ALBUMS_LIMIT == 5
    assert result == {
        "albums": [
            {
                "album_id": "a1",
                "title": "Lake",
                "view_count": 12,
                "download_count": 3,
                "created_at": 100,
                "event_date": 90,
                "cover_photo_id": "p1",
                "cover_thumb_url": "https://cdn/p1/thumb",
            },
            {
                "album_id": "a2",
                "title": "Hike",
                "view_count": 7,
                "download_count": 0,
                "created_at": 50,
                "event_date": None,
                "cover_photo_id": None,
                "cover_thumb_url": None,
            },
        ]
    }


async def test_top_albums_empty():
    with patch.object(
        app.albums_db, "list_most_viewed_albums", AsyncMock(return_value=[])
    ):
        result = await app.dashboard_top_albums(_email="admin@example.com")

    assert result == {"albums": []}


async def test_top_albums_returns_503_while_index_backfills():
    with patch.object(
        app.albums_db,
        "list_most_viewed_albums",
        AsyncMock(side_effect=app.albums_db.IndexNotReady("ByViewCount")),
    ):
        with pytest.raises(app.HTTPException) as exc_info:
            await app.dashboard_top_albums(_email="admin@example.com")

    assert exc_info.value.status_code == 503
    assert "indexed" in exc_info.value.detail


async def test_dashboard_page_serves_dashboard_html():
    html = await app.dashboard_page(_email="admin@example.com")

    assert html == app._DASHBOARD_HTML
    assert 'class="nav-link active" href="/dashboard"' in html


async def test_login_verify_lands_on_dashboard():
    with patch.object(
        app.tokens, "consume_token", AsyncMock(return_value="admin@example.com")
    ), patch.object(app, "make_session_cookie", return_value="cookie"):
        resp = await app.login_verify(token="t")

    assert resp.status_code == 302
    assert resp.headers["location"] == "/dashboard"


@pytest.mark.parametrize(
    "page",
    ["index.html", "albums.html", "album.html", "collections.html",
     "collection.html", "photo.html"],
)
async def test_admin_pages_link_to_dashboard(page):
    html = (app._HERE / page).read_text()

    assert '<a class="nav-link" href="/dashboard">Dashboard</a>' in html
