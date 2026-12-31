"""Tests for the one-time per-album photo count backfill, with AWS mocked."""
import json

import pytest
from unittest.mock import AsyncMock, patch

import backfill_photo_album_counts as backfill


def _event(name, album_id, photo_id=None):
    entry = {"event": name, "album_id": album_id}
    return entry | {"photo_id": photo_id} if photo_id else entry


def _view(album_id, photo_id):
    return _event(backfill.VIEWED, album_id, photo_id)


def _download(album_id, photo_id):
    return _event(backfill.DOWNLOADED, album_id, photo_id)


def test_tally_splits_counts_by_album():
    events = [
        (1, _view("game", "p1")),
        (2, _view("game", "p1")),
        (3, _download("game", "p1")),
        (4, _view("athlete", "p1")),
    ]
    assert backfill.tally(events) == {
        ("game", "p1"): (2, 1),
        ("athlete", "p1"): (1, 0),
    }


def test_tally_leaves_out_events_the_app_already_counted():
    # Old and new versions can overlap during a deploy, so order doesn't matter.
    counted = {"album_counted": True}
    events = [
        (1, _view("a", "p") | counted),
        (2, _view("a", "p")),
        (3, _download("a", "p") | counted),
        (4, _view("a", "new") | counted),
    ]
    assert backfill.tally(events) == {("a", "p"): (1, 0)}


def test_tally_uses_only_events_after_the_albums_last_reset():
    events = [
        (50, _event(backfill.RESET, "a")),
        (10, _view("a", "p")),
        (20, _event(backfill.RESET, "a")),
        (30, _view("a", "p")),
        (60, _view("a", "p")),
        (10, _view("b", "p")),
    ]
    assert backfill.tally(events) == {("a", "p"): (1, 0), ("b", "p"): (1, 0)}


def test_tally_drops_albums_with_nothing_since_their_reset():
    events = [(10, _view("a", "p")), (150, _event(backfill.RESET, "a"))]
    assert backfill.tally(events) == {}


def _read(messages):
    with patch.object(backfill.boto3, "client") as client:
        paginate = client.return_value.get_paginator.return_value.paginate
        paginate.return_value = [
            {"events": [{"timestamp": i, "message": m}]}
            for i, m in enumerate(messages)
        ]
        entries = list(backfill.read_log_events("group"))
    client.return_value.get_paginator.assert_called_once_with("filter_log_events")
    paginate.assert_called_once_with(
        logGroupName="group",
        filterPattern=(
            '?"public_photo_viewed" ?"public_photo_downloaded" ?"album_counts_reset"'
        ),
    )
    return entries


def test_read_log_events_parses_lambda_lines_across_pages():
    entry = _view("a", "p")
    line = json.dumps(entry)
    assert _read([f"[INFO]\t2026-12-01T00:00:00Z\treq-1\t{line}\n", line]) == [
        (0, entry),
        (1, entry),
    ]


@pytest.mark.parametrize(
    "message", ["public_photo_viewed", '{"event": "public_photo_viewed"', "{}"]
)
def test_read_log_events_rejects_unreadable_entries(message):
    with pytest.raises(ValueError, match="Unreadable"):
        _read([message])


@pytest.mark.asyncio
@pytest.mark.parametrize("apply", [False, True])
async def test_run_only_saves_with_apply(apply, capsys):
    rows = {"new": {"pk": "x"}, "done": {"pk": "x", "counts_backfilled": True}}
    events = [(1, _view("a", p)) for p in ("new", "done", "removed")]
    with patch.object(
        backfill, "read_log_events", return_value=events
    ), patch.object(
        backfill.memberships,
        "get_membership",
        AsyncMock(side_effect=lambda album_id, photo_id: rows.get(photo_id)),
    ), patch.object(
        backfill.memberships, "backfill_counts", AsyncMock(return_value=True)
    ) as save:
        await backfill.run("group", apply)

    out = capsys.readouterr().out
    assert "a  new: +1 views, +0 downloads" in out
    assert "Skipped 1 no longer in the album, 1 already backfilled." in out
    if apply:
        save.assert_awaited_once_with("a", "new", 1, 0)
    else:
        assert "Dry run" in out
        save.assert_not_awaited()
