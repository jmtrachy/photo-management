"""Tests for album Draft/Published and Private/Public handling in app.py.

The endpoint functions are called directly with the database layer mocked.
"""
import os

import pytest
from botocore.exceptions import ClientError
from unittest.mock import AsyncMock, patch

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("COOKIE_SECRET_SSM_PARAM", "/test/cookie-secret")
os.environ.setdefault("PHOTOS_BUCKET", "test-photos-bucket")
os.environ.setdefault("FROM_EMAIL", "noreply@example.com")
os.environ.setdefault("BASE_URL", "https://photos.example.com")
os.environ.setdefault("ADMIN_EMAILS", "admin@example.com")

import app  # noqa: E402

pytestmark = pytest.mark.asyncio

ADMIN = "admin@example.com"


@pytest.fixture
def dbs():
    """Mock the database modules and the zip build trigger."""
    with patch.object(app, "albums_db", AsyncMock()) as albums_db, patch.object(
        app, "collection_albums_db", AsyncMock()
    ) as collection_albums_db, patch.object(
        app, "collections_db", AsyncMock()
    ) as collections_db, patch.object(
        app, "shares", AsyncMock()
    ) as shares, patch.object(
        app, "memberships_db", AsyncMock()
    ) as memberships_db, patch.object(
        app, "_trigger_share_zip_build", AsyncMock()
    ), patch.object(app.time, "time", return_value=1000):
        memberships_db.list_album_photo_ids.return_value = []
        collections_db.get_collection.return_value = {"collection_id": "c1"}
        yield type(
            "Dbs",
            (),
            {
                "albums": albums_db,
                "collection_albums": collection_albums_db,
                "collections": collections_db,
                "shares": shares,
            },
        )


async def test_new_album_is_draft_and_private(dbs):
    result = await app.create_album(app.CreateAlbumRequest(title="Trip"), _email=ADMIN)

    item = dbs.albums.create_album.await_args.args[0]
    assert "published_at" not in item
    assert item["is_public"] is False
    assert result["published_at"] is None
    assert result["is_public"] is False


async def test_share_link_publishes_with_the_links_timestamp(dbs):
    dbs.shares.get_share.return_value = {"created_at": 1000}

    result = await app.create_album_share("a1", _email=ADMIN)

    dbs.shares.create_album_share.assert_awaited_once_with(
        result["share_id"], "a1", 1000
    )
    dbs.albums.mark_published.assert_awaited_once_with("a1", 1000)
    dbs.albums.set_public.assert_not_awaited()


async def test_slug_collision_publishes_once(dbs):
    taken = ClientError(
        {"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem"
    )
    dbs.shares.create_album_share.side_effect = [taken, None]

    await app._mint_album_share("a1")

    dbs.albums.mark_published.assert_awaited_once_with("a1", 1000)


async def test_zip_build_starts_even_if_publishing_fails(dbs):
    dbs.albums.mark_published.side_effect = ClientError(
        {"Error": {"Code": "ThrottlingException"}}, "UpdateItem"
    )

    with pytest.raises(ClientError):
        await app._mint_album_share("a1")

    app._trigger_share_zip_build.assert_awaited_once()


async def test_link_created_for_listed_collection_card_publishes(dbs):
    dbs.shares.scan_album_shares.return_value = []

    await app._ensure_card_share_id("c1", {"sk": "ALBUM#a1"})

    dbs.albums.mark_published.assert_awaited_once_with("a1", 1000)
    dbs.albums.set_public.assert_not_awaited()


async def test_adding_as_listed_makes_albums_public(dbs):
    dbs.albums.batch_get_albums.return_value = {"a1": {}, "a2": {}}

    await app.add_albums_to_collection(
        "c1", app.AddAlbumsToCollectionRequest(album_ids=["a1", "a2"]), _email=ADMIN
    )

    assert [c.args for c in dbs.albums.set_public.await_args_list] == [
        ("a1", True),
        ("a2", True),
    ]
    dbs.albums.mark_published.assert_not_awaited()


async def test_adding_with_a_missing_album_changes_nothing(dbs):
    dbs.albums.batch_get_albums.return_value = {"a1": {}}

    with pytest.raises(app.HTTPException):
        await app.add_albums_to_collection(
            "c1",
            app.AddAlbumsToCollectionRequest(album_ids=["a1", "nope"]),
            _email=ADMIN,
        )

    dbs.albums.set_public.assert_not_awaited()


async def test_adding_as_unlisted_changes_neither_field(dbs):
    dbs.albums.batch_get_albums.return_value = {"a1": {}}

    await app.add_albums_to_collection(
        "c1",
        app.AddAlbumsToCollectionRequest(album_ids=["a1"], visibility="unlisted"),
        _email=ADMIN,
    )

    dbs.albums.set_public.assert_not_awaited()
    dbs.albums.mark_published.assert_not_awaited()


@pytest.mark.parametrize(
    "before, after, becomes_public",
    [
        ("unlisted", "listed", True),
        ("listed", "listed", False),
        ("listed", "unlisted", False),
        ("unlisted", "unlisted", False),
    ],
)
async def test_switching_visibility(dbs, before, after, becomes_public):
    dbs.collection_albums.get_membership.return_value = {
        "sk": "ALBUM#a1",
        "visibility": before,
        "share_id": "s1",
    }

    await app.set_album_visibility(
        "c1", "a1", app.SetVisibilityRequest(visibility=after), _email=ADMIN
    )

    calls = [c.args for c in dbs.albums.set_public.await_args_list]
    assert calls == ([("a1", True)] if becomes_public else [])
    dbs.albums.mark_published.assert_not_awaited()


async def test_removing_from_collection_changes_neither_field(dbs):
    await app.remove_album_from_collection("c1", "a1", _email=ADMIN)

    dbs.albums.set_public.assert_not_awaited()
    dbs.albums.mark_published.assert_not_awaited()


@pytest.mark.parametrize(
    "stored, expected",
    [
        ({}, {"published_at": None, "is_public": False}),
        (
            {"published_at": 500, "is_public": True},
            {"published_at": 500, "is_public": True},
        ),
    ],
)
async def test_admin_album_responses_include_status(dbs, stored, expected):
    album = {"album_id": "a1", "title": "Trip", **stored}
    dbs.albums.get_album.return_value = album
    dbs.albums.list_recent_albums.return_value = [album]

    detail = await app.get_album("a1", _email=ADMIN)
    listing = (await app.list_albums(_email=ADMIN))["albums"][0]

    for response in (detail, listing):
        assert {k: response[k] for k in expected} == expected
