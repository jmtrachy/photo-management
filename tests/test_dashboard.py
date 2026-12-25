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
        result = await app.dashboard_top_albums(window="all", _email="admin@example.com")

    mock_list.assert_awaited_once_with(app.DASHBOARD_TOP_ALBUMS_LIMIT)
    assert app.DASHBOARD_TOP_ALBUMS_LIMIT == 12
    assert result == {
        "window": "all",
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
        result = await app.dashboard_top_albums(window="all", _email="admin@example.com")

    assert result == {"window": "all", "albums": []}


async def test_top_albums_returns_503_while_index_backfills():
    with patch.object(
        app.albums_db,
        "list_most_viewed_albums",
        AsyncMock(side_effect=app.most_viewed_db.IndexNotReady("ByViewCount")),
    ):
        with pytest.raises(app.HTTPException) as exc_info:
            await app.dashboard_top_albums(window="all", _email="admin@example.com")

    assert exc_info.value.status_code == 503
    assert "indexed" in exc_info.value.detail


async def test_top_albums_defaults_to_past_week_with_windowed_counts():
    now = 1_800_000_000
    counts = {"a1": {"view": 3, "download": 1}, "a2": {"view": 2}, "a3": {"download": 4}}
    items = [
        {"album_id": "a1", "title": "Lake", "view_count": 500, "download_count": 90},
        {"album_id": "a2", "title": "Hike", "view_count": 700, "download_count": 80},
    ]
    with patch.object(app.time, "time", return_value=now), patch.object(
        app.album_stats_db, "count_events_by_album", AsyncMock(return_value=counts)
    ) as mock_count, patch.object(
        app.albums_db, "top_albums_by_views", AsyncMock(return_value=items)
    ) as mock_top:
        result = await app.dashboard_top_albums(_email="admin@example.com")

    mock_count.assert_awaited_once_with(now - 7 * 86400, now)
    mock_top.assert_awaited_once_with({"a1": 3, "a2": 2, "a3": 0}, 12)
    assert result["window"] == "7d"
    assert [
        (a["album_id"], a["view_count"], a["download_count"]) for a in result["albums"]
    ] == [("a1", 3, 1), ("a2", 2, 0)]


async def test_top_albums_rejects_unknown_window():
    with pytest.raises(app.HTTPException) as exc_info:
        await app.dashboard_top_albums(window="24h", _email="admin@example.com")

    assert exc_info.value.status_code == 400


async def test_dashboard_dropdown_starts_on_past_week():
    assert '<option value="7d" selected>Past week</option>' in app._DASHBOARD_HTML
    assert '<option value="all">All time</option>' in app._DASHBOARD_HTML


async def test_dashboard_grid_can_be_hidden_when_switching_periods():
    # .top-grid sets display: grid, which beats the browser's [hidden] rule.
    assert ".top-grid[hidden] { display: none; }" in app._DASHBOARD_HTML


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
    ["all_photos.html", "albums.html", "album.html", "collections.html",
     "collection.html", "photo.html"],
)
async def test_admin_pages_link_to_dashboard(page):
    html = (app._HERE / page).read_text()

    assert '<a class="nav-link" href="/dashboard">Dashboard</a>' in html


async def test_top_photos_returns_cards_in_db_order():
    items = [
        {"photo_id": "p1", "taken_at": 100, "view_count": 9, "download_count": 2},
        {"photo_id": "p2", "taken_at": 50, "view_count": 4},
    ]
    with patch.object(
        app.photos_db, "list_most_viewed_photos", AsyncMock(return_value=items)
    ) as mock_list, patch.object(
        app, "_derivative_url", side_effect=lambda pid, v: f"https://cdn/{pid}/{v}"
    ):
        result = await app.dashboard_top_photos(_email="admin")

    mock_list.assert_awaited_once_with(12)
    assert result == {
        "photos": [
            {
                "photo_id": "p1",
                "thumb_url": "https://cdn/p1/thumb",
                "taken_at": 100,
                "view_count": 9,
                "download_count": 2,
            },
            {
                "photo_id": "p2",
                "thumb_url": "https://cdn/p2/thumb",
                "taken_at": 50,
                "view_count": 4,
                "download_count": 0,
            },
        ]
    }


async def test_top_photos_returns_503_while_index_is_not_ready():
    with patch.object(
        app.photos_db,
        "list_most_viewed_photos",
        AsyncMock(side_effect=app.most_viewed_db.IndexNotReady("ByViewCount")),
    ):
        with pytest.raises(app.HTTPException) as exc_info:
            await app.dashboard_top_photos(_email="admin")

    assert exc_info.value.status_code == 503
    assert "still being indexed" in exc_info.value.detail


async def test_top_photos_requires_admin():
    route = next(
        r
        for r in app.app.routes
        if getattr(r, "path", "") == "/api/dashboard/top-photos"
    )
    assert app.require_admin in [d.call for d in route.dependant.dependencies]


async def test_dashboard_shows_hot_photos_below_albums():
    page = app._DASHBOARD_HTML
    assert page.index('id="top-albums-heading"') < page.index('id="hot-photos-heading"')


async def test_hot_photo_cards_link_back_to_dashboard():
    assert '?from=${encodeURIComponent("/dashboard")}' in app._DASHBOARD_HTML


async def test_photo_page_fetches_photos_missing_from_its_list():
    assert "fetchPhoto(initialPhotoId)" in app._PHOTO_HTML


async def test_get_photo_returns_photo_by_id():
    with patch.object(
        app.photos_db, "get_photo_by_id", AsyncMock(return_value={"photo_id": "p1"})
    ), patch.object(
        app, "_derivative_url", side_effect=lambda pid, v: f"https://cdn/{pid}/{v}"
    ):
        result = await app.get_photo("p1", _email="admin")

    assert result == {"photo_id": "p1", "medium_url": "https://cdn/p1/medium"}


async def test_get_photo_missing_returns_404():
    with patch.object(app.photos_db, "get_photo_by_id", AsyncMock(return_value=None)):
        with pytest.raises(app.HTTPException) as exc_info:
            await app.get_photo("gone", _email="admin")

    assert exc_info.value.status_code == 404


async def test_get_photo_requires_admin():
    route = next(
        r for r in app.app.routes if getattr(r, "path", "") == "/api/photos/{photo_id}"
    )
    assert app.require_admin in [d.call for d in route.dependant.dependencies]
