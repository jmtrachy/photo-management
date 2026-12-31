"""Tests for photo view/download counting and album resets in app.py.

The endpoint functions are called directly with the database layer mocked.
"""
import os

import pytest
from fastapi import HTTPException
from unittest.mock import AsyncMock, patch

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("COOKIE_SECRET_SSM_PARAM", "/test/cookie-secret")
os.environ.setdefault("PHOTOS_BUCKET", "test-photos-bucket")
os.environ.setdefault("FROM_EMAIL", "noreply@example.com")
os.environ.setdefault("BASE_URL", "https://photos.example.com")
os.environ.setdefault("ADMIN_EMAILS", "admin@example.com")

import app  # noqa: E402

pytestmark = pytest.mark.asyncio


@pytest.fixture
def photos():
    with patch.object(app, "photos_db", AsyncMock()) as photos_db:
        photos_db.get_photo_by_id.return_value = {"s3_key": "originals/p1.jpg"}
        yield photos_db


@pytest.fixture
def memberships(photos):
    with patch.object(app, "memberships_db", AsyncMock()) as memberships_db, patch.object(
        app, "shares", AsyncMock()
    ) as shares, patch.object(app, "s3_client") as s3_client:
        shares.get_share.return_value = {"album_id": "a1"}
        s3_client.generate_presigned_url.return_value = "https://example.com/p1.jpg"
        yield memberships_db


async def test_view_counts_for_the_photo_and_the_album(photos, memberships):
    assert await app.increment_public_photo_view("s1", "p1") == {"ok": True}

    photos.increment_photo_view_count.assert_awaited_once_with(photo_id="p1")
    memberships.increment_view_count.assert_awaited_once_with("a1", "p1")
    memberships.increment_download_count.assert_not_awaited()


async def test_download_counts_for_the_photo_and_the_album(photos, memberships):
    # The photo being removed mid-request must not break the download.
    memberships.increment_download_count.return_value = False

    response = await app.download_public_photo("s1", "p1")

    assert response.status_code == 302
    photos.increment_photo_download_count.assert_awaited_once_with(photo_id="p1")
    memberships.increment_download_count.assert_awaited_once_with("a1", "p1")
    memberships.increment_view_count.assert_not_awaited()


async def test_photo_not_in_album_is_not_counted(photos, memberships):
    memberships.get_membership.return_value = None

    for endpoint in (app.increment_public_photo_view, app.download_public_photo):
        with pytest.raises(HTTPException) as e:
            await endpoint("s1", "p1")
        assert e.value.status_code == 404

    memberships.increment_view_count.assert_not_awaited()
    memberships.increment_download_count.assert_not_awaited()


async def test_reset_clears_the_albums_photo_counts(photos, memberships):
    memberships.list_album_photo_ids.return_value = ["p1", "p2"]
    with patch.object(app, "albums_db", AsyncMock()), patch.object(
        app, "album_stats_db", AsyncMock()
    ) as album_stats_db:
        album_stats_db.delete_album_events.return_value = 0
        result = await app.reset_album_counts("a1", _email="admin@example.com")

    assert result == {"album_id": "a1", "photos_reset": 2}
    assert photos.reset_photo_counts.await_count == 2
    memberships.reset_counts.assert_awaited_once_with("a1")
