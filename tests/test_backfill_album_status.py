"""Tests for the one-time album status backfill, with the database mocked."""
import pytest
from unittest.mock import AsyncMock, patch

import backfill_album_status as backfill

ALBUMS = [
    {"album_id": "both", "title": "Both"},
    {"album_id": "shared", "title": "Shared"},
    {"album_id": "draft", "title": "Draft"},
    # Minted a second link after the deploy but before the backfill.
    {"album_id": "late", "title": "Late", "published_at": 900, "is_public": False},
    {"album_id": "done", "title": "Done", "published_at": 50, "is_public": False},
]
OLDEST = {"both": 100, "shared": 200, "late": 300, "done": 50}
LISTED = {"both", "done"}
EXPECTED = [
    {"album_id": "both", "title": "Both", "published_at": 100, "is_public": True},
    {"album_id": "shared", "title": "Shared", "published_at": 200, "is_public": False},
    {"album_id": "draft", "title": "Draft", "is_public": False},
    {"album_id": "late", "title": "Late", "published_at": 300},
]


def test_plan_changes():
    assert backfill.plan_changes(ALBUMS, OLDEST, LISTED) == EXPECTED


@pytest.mark.asyncio
@pytest.mark.parametrize("apply", [False, True])
async def test_run_only_saves_with_apply(apply, capsys):
    with patch.object(
        backfill.albums, "scan_album_statuses", AsyncMock(return_value=ALBUMS)
    ), patch.object(
        backfill.shares, "oldest_album_share_times", AsyncMock(return_value=OLDEST)
    ), patch.object(
        backfill.collection_albums,
        "all_listed_album_ids",
        AsyncMock(return_value=LISTED),
    ), patch.object(
        backfill.albums, "backfill_published_at", AsyncMock(return_value=True)
    ) as set_published, patch.object(
        backfill.albums, "backfill_is_public", AsyncMock(return_value=True)
    ) as set_public:
        assert await backfill.run(apply) == EXPECTED

    out = capsys.readouterr().out
    assert "both  'Both': published_at=100, is_public=True" in out
    if apply:
        assert [c.args for c in set_published.await_args_list] == [
            ("both", 100),
            ("shared", 200),
            ("late", 300),
        ]
        assert [c.args for c in set_public.await_args_list] == [
            ("both", True),
            ("shared", False),
            ("draft", False),
        ]
    else:
        assert "Dry run" in out
        set_published.assert_not_awaited()
        set_public.assert_not_awaited()
