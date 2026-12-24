from unittest.mock import patch

import pytest
from boto3.dynamodb.conditions import Key

from database import album_stats

# 2026-09-08 00:30:00 UTC
_EPOCH = 1788827400


def test_date_key_uses_utc():
    assert album_stats._date_key(_EPOCH) == "2026-09-08"


@pytest.mark.asyncio
async def test_increment_view_count_writes_expected_item():
    with patch.object(album_stats, "album_stats_table") as mock_table, patch.object(
        album_stats.secrets, "token_hex", return_value="deadbeef"
    ):
        await album_stats.increment_view_count("trip", _EPOCH)

    mock_table.put_item.assert_called_once_with(
        Item={
            "pk": "DATE#2026-09-08",
            "sk": f"TS#{_EPOCH}#trip#view#deadbeef",
            "album_id": "trip",
            "event_type": "view",
            "ts": _EPOCH,
        }
    )


@pytest.mark.asyncio
async def test_increment_download_count_writes_expected_item():
    with patch.object(album_stats, "album_stats_table") as mock_table, patch.object(
        album_stats.secrets, "token_hex", return_value="deadbeef"
    ):
        await album_stats.increment_download_count("trip", _EPOCH)

    mock_table.put_item.assert_called_once_with(
        Item={
            "pk": "DATE#2026-09-08",
            "sk": f"TS#{_EPOCH}#trip#download#deadbeef",
            "album_id": "trip",
            "event_type": "download",
            "ts": _EPOCH,
        }
    )


@pytest.mark.asyncio
async def test_get_stats_for_date_queries_by_date_partition():
    items = [
        {"album_id": "a", "event_type": "view", "ts": _EPOCH},
        {"album_id": "b", "event_type": "download", "ts": _EPOCH},
    ]
    with patch.object(album_stats, "album_stats_table") as mock_table:
        mock_table.query.return_value = {"Items": items}

        result = await album_stats.get_stats_for_date("2026-09-08")

    assert result == items
    mock_table.query.assert_called_once_with(
        KeyConditionExpression=Key("pk").eq("DATE#2026-09-08")
    )


@pytest.mark.asyncio
async def test_get_stats_for_date_follows_pagination():
    with patch.object(album_stats, "album_stats_table") as mock_table:
        mock_table.query.side_effect = [
            {"Items": [{"album_id": "a"}], "LastEvaluatedKey": {"k": 1}},
            {"Items": [{"album_id": "b"}]},
        ]

        result = await album_stats.get_stats_for_date("2026-09-08")

    assert result == [{"album_id": "a"}, {"album_id": "b"}]
    assert mock_table.query.call_count == 2
    assert mock_table.query.call_args_list[1].kwargs["ExclusiveStartKey"] == {"k": 1}


@pytest.mark.asyncio
async def test_get_history_uses_by_album_index():
    with patch.object(album_stats, "album_stats_table") as mock_table:
        mock_table.query.return_value = {
            "Items": [{"ts": 1}, {"ts": 2}],
        }

        result = await album_stats.get_history("trip")

    assert result == [{"ts": 1}, {"ts": 2}]
    _, kwargs = mock_table.query.call_args
    assert kwargs["IndexName"] == "ByAlbum"
    assert kwargs["KeyConditionExpression"] == Key("album_id").eq("trip")


@pytest.mark.asyncio
async def test_get_history_with_range_adds_ts_condition():
    with patch.object(album_stats, "album_stats_table") as mock_table:
        mock_table.query.return_value = {"Items": []}

        await album_stats.get_history("trip", start_ts=100, end_ts=200)

    _, kwargs = mock_table.query.call_args
    assert kwargs["KeyConditionExpression"] == (
        Key("album_id").eq("trip") & Key("ts").between(100, 200)
    )


@pytest.mark.asyncio
async def test_get_history_follows_pagination():
    with patch.object(album_stats, "album_stats_table") as mock_table:
        mock_table.query.side_effect = [
            {"Items": [{"ts": 1}], "LastEvaluatedKey": {"k": 1}},
            {"Items": [{"ts": 2}]},
        ]

        result = await album_stats.get_history("trip")

    assert result == [{"ts": 1}, {"ts": 2}]
    assert mock_table.query.call_count == 2
    assert mock_table.query.call_args_list[1].kwargs["ExclusiveStartKey"] == {"k": 1}


@pytest.mark.asyncio
async def test_delete_album_events_deletes_by_base_table_key():
    with patch.object(album_stats, "album_stats_table") as mock_table:
        mock_table.query.return_value = {
            "Items": [
                {"pk": "DATE#2026-09-08", "sk": "TS#1#trip#view#aa"},
                {"pk": "DATE#2026-09-09", "sk": "TS#2#trip#download#bb"},
            ],
        }

        deleted = await album_stats.delete_album_events("trip")

    assert deleted == 2
    mock_table.query.assert_called_once_with(
        IndexName="ByAlbum",
        KeyConditionExpression=Key("album_id").eq("trip"),
        ProjectionExpression="pk, sk",
    )
    batch = mock_table.batch_writer.return_value.__enter__.return_value
    assert [c.kwargs for c in batch.delete_item.call_args_list] == [
        {"Key": {"pk": "DATE#2026-09-08", "sk": "TS#1#trip#view#aa"}},
        {"Key": {"pk": "DATE#2026-09-09", "sk": "TS#2#trip#download#bb"}},
    ]


@pytest.mark.asyncio
async def test_delete_album_events_follows_pagination():
    with patch.object(album_stats, "album_stats_table") as mock_table:
        mock_table.query.side_effect = [
            {"Items": [{"pk": "DATE#a", "sk": "TS#1"}], "LastEvaluatedKey": {"k": 1}},
            {"Items": [{"pk": "DATE#b", "sk": "TS#2"}]},
        ]

        deleted = await album_stats.delete_album_events("trip")

    assert deleted == 2
    assert mock_table.query.call_count == 2
    assert mock_table.query.call_args_list[1].kwargs["ExclusiveStartKey"] == {"k": 1}
    batch = mock_table.batch_writer.return_value.__enter__.return_value
    assert batch.delete_item.call_count == 2


@pytest.mark.asyncio
async def test_delete_album_events_no_events_returns_zero():
    with patch.object(album_stats, "album_stats_table") as mock_table:
        mock_table.query.return_value = {"Items": []}

        deleted = await album_stats.delete_album_events("trip")

    assert deleted == 0
    batch = mock_table.batch_writer.return_value.__enter__.return_value
    batch.delete_item.assert_not_called()


@pytest.mark.asyncio
async def test_count_events_by_album_queries_each_day_and_tallies():
    start, end = _EPOCH - 86400, _EPOCH
    with patch.object(album_stats, "album_stats_table") as mock_table:
        mock_table.query.side_effect = [
            {
                "Items": [
                    {"album_id": "a", "event_type": "view"},
                    {"album_id": "a", "event_type": "download"},
                ]
            },
            {
                "Items": [
                    {"album_id": "a", "event_type": "view"},
                    {"album_id": "b", "event_type": "view"},
                ]
            },
        ]

        result = await album_stats.count_events_by_album(start, end)

    assert result == {"a": {"view": 2, "download": 1}, "b": {"view": 1}}
    sk_range = Key("sk").between(f"TS#{start}#", f"TS#{end}$")
    assert [
        c.kwargs["KeyConditionExpression"] for c in mock_table.query.call_args_list
    ] == [
        Key("pk").eq("DATE#2026-09-07") & sk_range,
        Key("pk").eq("DATE#2026-09-08") & sk_range,
    ]


@pytest.mark.asyncio
async def test_count_events_by_album_range_includes_both_end_seconds():
    start, end = _EPOCH - 100, _EPOCH
    with patch.object(album_stats, "album_stats_table") as mock_table:
        mock_table.query.return_value = {"Items": []}
        await album_stats.count_events_by_album(start, end)

    # The range compares sort keys as strings, so check it against real keys.
    condition = mock_table.query.call_args.kwargs["KeyConditionExpression"]
    _, low, high = condition.get_expression()["values"][1].get_expression()["values"]

    def in_range(epoch):
        return low <= f"TS#{epoch}#ffff#view#ffffffff" <= high

    assert in_range(start) and in_range(end)
    assert not in_range(start - 1) and not in_range(end + 1)


@pytest.mark.asyncio
async def test_count_events_by_album_follows_pagination():
    event = {"album_id": "a", "event_type": "view"}
    with patch.object(album_stats, "album_stats_table") as mock_table:
        calls = []

        def query(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return {"Items": [event], "LastEvaluatedKey": {"k": 1}}
            return {"Items": [event]}

        mock_table.query.side_effect = query
        result = await album_stats.count_events_by_album(_EPOCH - 60, _EPOCH)

    assert result == {"a": {"view": 2}}
    assert len(calls) == 2
    assert calls[1]["ExclusiveStartKey"] == {"k": 1}
