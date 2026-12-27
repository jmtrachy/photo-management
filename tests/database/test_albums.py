from unittest.mock import patch

import pytest
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from database import albums, most_viewed

pytestmark = pytest.mark.asyncio
db_module = albums


async def test_get_album_returns_item_when_found(mock_dynamo_table):
    fake = {"album_id": "a1", "title": "Trip"}
    mock_dynamo_table.get_item.return_value = {"Item": fake}

    result = await albums.get_album("a1")

    assert result == fake
    mock_dynamo_table.get_item.assert_called_once_with(Key={"album_id": "a1"})


async def test_get_album_returns_none_when_missing(mock_dynamo_table):
    mock_dynamo_table.get_item.return_value = {}

    result = await albums.get_album("nope")

    assert result is None


async def test_create_album_puts_item(mock_dynamo_table):
    item = {"album_id": "a1", "entity_type": "ALBUM", "title": "Trip"}

    await albums.create_album(item)

    mock_dynamo_table.put_item.assert_called_once_with(Item=item)


async def test_delete_album(mock_dynamo_table):
    await albums.delete_album("a1")

    mock_dynamo_table.delete_item.assert_called_once_with(Key={"album_id": "a1"})


async def test_list_recent_albums_queries_by_created_at(mock_dynamo_table):
    items = [{"album_id": "a1"}, {"album_id": "a2"}]
    mock_dynamo_table.query.return_value = {"Items": items}

    result = await albums.list_recent_albums(50)

    assert result == items
    mock_dynamo_table.query.assert_called_once_with(
        IndexName="ByCreatedAt",
        KeyConditionExpression=Key("entity_type").eq("ALBUM"),
        ScanIndexForward=False,
        Limit=50,
    )


async def test_list_recent_albums_empty(mock_dynamo_table):
    mock_dynamo_table.query.return_value = {}

    result = await albums.list_recent_albums(10)

    assert result == []


def _album(album_id, views, created_at):
    return {"album_id": album_id, "view_count": views, "created_at": created_at}


async def test_list_most_viewed_albums_queries_by_view_count(mock_dynamo_table):
    items = [_album("a", 9, 1), _album("b", 5, 2)]
    mock_dynamo_table.query.return_value = {"Items": items}

    result = await albums.list_most_viewed_albums(5)

    assert [a["album_id"] for a in result] == ["a", "b"]
    mock_dynamo_table.query.assert_called_once_with(
        IndexName="ByViewCount",
        KeyConditionExpression=Key("entity_type").eq("ALBUM")
        & Key("view_count").gt(0),
        ScanIndexForward=False,
        Limit=most_viewed.PAGE_SIZE,
    )


async def test_list_most_viewed_albums_stops_after_limit(mock_dynamo_table):
    items = [_album(f"a{i}", 100 - i, i) for i in range(10)]
    mock_dynamo_table.query.return_value = {
        "Items": items,
        "LastEvaluatedKey": {"k": "more"},
    }

    result = await albums.list_most_viewed_albums(5)

    assert [a["album_id"] for a in result] == ["a0", "a1", "a2", "a3", "a4"]
    # The 6th item is below the cutoff, so no second page is fetched.
    mock_dynamo_table.query.assert_called_once()


async def test_list_most_viewed_albums_ties_go_to_oldest(mock_dynamo_table):
    # Index order within a tie is arbitrary; here the newer album comes first.
    items = [
        _album("top", 50, 500),
        _album("new", 10, 300),
        _album("old", 10, 100),
        _album("mid", 10, 200),
    ]
    mock_dynamo_table.query.return_value = {"Items": items}

    result = await albums.list_most_viewed_albums(3)

    assert [a["album_id"] for a in result] == ["top", "old", "mid"]


async def test_list_most_viewed_albums_reads_tie_across_pages(mock_dynamo_table):
    page1 = [_album("a", 9, 50), _album("b", 4, 40)]
    page2 = [_album("c", 4, 10), _album("d", 2, 5)]
    mock_dynamo_table.query.side_effect = [
        {"Items": page1, "LastEvaluatedKey": {"k": "p2"}},
        {"Items": page2, "LastEvaluatedKey": {"k": "p3"}},
    ]

    result = await albums.list_most_viewed_albums(2)

    # "c" ties "b" at the cutoff and is older, so it takes the second slot.
    assert [a["album_id"] for a in result] == ["a", "c"]
    assert mock_dynamo_table.query.call_count == 2
    second_call = mock_dynamo_table.query.call_args_list[1].kwargs
    assert second_call["ExclusiveStartKey"] == {"k": "p2"}


async def test_list_most_viewed_albums_caps_tie_scan(mock_dynamo_table):
    items = [_album(f"a{i}", 3, 100 - i) for i in range(10)]
    mock_dynamo_table.query.return_value = {
        "Items": items,
        "LastEvaluatedKey": {"k": "more"},
    }

    result = await albums.list_most_viewed_albums(2, max_scan=4)

    # Only the first 4 tied items are considered; the oldest two of those win.
    assert [a["album_id"] for a in result] == ["a3", "a2"]
    mock_dynamo_table.query.assert_called_once()


async def test_list_most_viewed_albums_fewer_than_limit(mock_dynamo_table):
    mock_dynamo_table.query.return_value = {"Items": [_album("a", 1, 1)]}

    result = await albums.list_most_viewed_albums(5)

    assert [a["album_id"] for a in result] == ["a"]


def _client_error(code, message):
    return ClientError({"Error": {"Code": code, "Message": message}}, "Query")


async def test_list_most_viewed_albums_backfilling_raises_index_not_ready(
    mock_dynamo_table,
):
    mock_dynamo_table.query.side_effect = _client_error(
        "ValidationException",
        "Cannot read from backfilling global secondary index: ByViewCount",
    )

    with pytest.raises(most_viewed.IndexNotReady):
        await albums.list_most_viewed_albums(5)


async def test_list_most_viewed_albums_other_errors_propagate(mock_dynamo_table):
    mock_dynamo_table.query.side_effect = _client_error(
        "ValidationException", "Some other problem"
    )
    mock_dynamo_table.meta.client.describe_table.return_value = {
        "Table": {
            "GlobalSecondaryIndexes": [
                {"IndexName": "ByViewCount", "IndexStatus": "ACTIVE"}
            ]
        }
    }

    with pytest.raises(ClientError):
        await albums.list_most_viewed_albums(5)


async def test_list_most_viewed_albums_zero_limit(mock_dynamo_table):
    result = await albums.list_most_viewed_albums(0)

    assert result == []
    mock_dynamo_table.query.assert_not_called()


async def test_batch_get_albums_returns_mapping(mock_dynamo_table, dynamo):
    dynamo.batch_get_item.return_value = {
        "Responses": {
            "test-albums-table": [
                {"album_id": "a1"},
                {"album_id": "a2"},
            ]
        }
    }

    result = await albums.batch_get_albums(["a1", "a2"])

    assert result == {"a1": {"album_id": "a1"}, "a2": {"album_id": "a2"}}
    dynamo.batch_get_item.assert_called_once_with(
        RequestItems={
            "test-albums-table": {
                "Keys": [{"album_id": "a1"}, {"album_id": "a2"}]
            }
        }
    )


async def test_batch_get_albums_empty_input(mock_dynamo_table, dynamo):
    result = await albums.batch_get_albums([])

    assert result == {}
    dynamo.batch_get_item.assert_not_called()


async def test_batch_get_albums_retries_unprocessed_keys(mock_dynamo_table, dynamo):
    first = {
        "Responses": {"test-albums-table": [{"album_id": "a1"}]},
        "UnprocessedKeys": {
            "test-albums-table": {"Keys": [{"album_id": "a2"}]}
        },
    }
    second = {"Responses": {"test-albums-table": [{"album_id": "a2"}]}}
    dynamo.batch_get_item.side_effect = [first, second]

    result = await albums.batch_get_albums(["a1", "a2"])

    assert result == {"a1": {"album_id": "a1"}, "a2": {"album_id": "a2"}}
    assert dynamo.batch_get_item.call_count == 2


async def test_set_cover(mock_dynamo_table):
    await albums.set_cover("a1", "p1")

    mock_dynamo_table.update_item.assert_called_once_with(
        Key={"album_id": "a1"},
        UpdateExpression="SET cover_photo_id = :cpid",
        ExpressionAttributeValues={":cpid": "p1"},
    )


async def test_remove_cover(mock_dynamo_table):
    await albums.remove_cover("a1")

    mock_dynamo_table.update_item.assert_called_once_with(
        Key={"album_id": "a1"},
        UpdateExpression="REMOVE cover_photo_id",
    )


async def test_set_title_lowercases_search_field(mock_dynamo_table):
    await albums.set_title("a1", "Summer TRIP")

    mock_dynamo_table.update_item.assert_called_once_with(
        Key={"album_id": "a1"},
        UpdateExpression="SET title = :t, title_lower = :tl",
        ExpressionAttributeValues={":t": "Summer TRIP", ":tl": "summer trip"},
    )


async def test_set_subjects(mock_dynamo_table):
    await albums.set_subjects("a1", ["alice", "bob"])

    mock_dynamo_table.update_item.assert_called_once_with(
        Key={"album_id": "a1"},
        UpdateExpression="SET subjects = :s",
        ExpressionAttributeValues={":s": ["alice", "bob"]},
    )


async def test_set_event_date(mock_dynamo_table):
    await albums.set_event_date("a1", 1720000000)

    mock_dynamo_table.update_item.assert_called_once_with(
        Key={"album_id": "a1"},
        UpdateExpression="SET event_date = :d",
        ExpressionAttributeValues={":d": 1720000000},
    )


async def test_remove_event_date(mock_dynamo_table):
    await albums.remove_event_date("a1")

    mock_dynamo_table.update_item.assert_called_once_with(
        Key={"album_id": "a1"},
        UpdateExpression="REMOVE event_date",
    )


async def test_set_sort_order(mock_dynamo_table):
    await albums.set_sort_order("a1", "desc")

    mock_dynamo_table.update_item.assert_called_once_with(
        Key={"album_id": "a1"},
        UpdateExpression="SET sort_order = :s",
        ExpressionAttributeValues={":s": "desc"},
    )


async def test_reset_counts(mock_dynamo_table):
    await albums.reset_counts("a1")

    mock_dynamo_table.update_item.assert_called_once_with(
        Key={"album_id": "a1"},
        UpdateExpression="SET view_count = :zero, download_count = :zero",
        ExpressionAttributeValues={":zero": 0},
    )


async def test_increment_view_count(mock_dynamo_table):
    await albums.increment_view_count("a1")

    mock_dynamo_table.update_item.assert_called_once_with(
        Key={"album_id": "a1"},
        UpdateExpression="ADD view_count :one",
        ExpressionAttributeValues={":one": 1},
    )


async def test_increment_download_count(mock_dynamo_table):
    await albums.increment_download_count("a1")

    mock_dynamo_table.update_item.assert_called_once_with(
        Key={"album_id": "a1"},
        UpdateExpression="ADD download_count :one",
        ExpressionAttributeValues={":one": 1},
    )


def _patch_batch_get(records):
    async def fake(album_ids):
        return {aid: records[aid] for aid in album_ids if aid in records}

    return patch.object(albums, "batch_get_albums", side_effect=fake)


async def test_top_albums_by_views_ranks_and_drops_zero_and_missing():
    # All-time view_count deliberately disagrees with the counts passed in.
    records = {
        "a": _album("a", 1, 10),
        "b": _album("b", 999, 20),
        "zero": _album("zero", 50, 30),
    }
    with _patch_batch_get(records) as mock_get:
        result = await albums.top_albums_by_views(
            {"b": 2, "a": 5, "zero": 0, "deleted": 9}, 12
        )

    assert [a["album_id"] for a in result] == ["a", "b"]
    mock_get.assert_called_once_with(["deleted", "a", "b"])


async def test_top_albums_by_views_ties_go_to_oldest():
    records = {
        "a": _album("a", 0, 300),
        "b": _album("b", 0, 100),
        "c": _album("c", 0, 200),
        "top": _album("top", 0, 900),
    }
    with _patch_batch_get(records):
        result = await albums.top_albums_by_views(
            {"a": 1, "b": 1, "c": 1, "top": 2}, 3
        )

    assert [a["album_id"] for a in result] == ["top", "b", "c"]


async def test_top_albums_by_views_reads_only_as_far_as_the_cutoff_tie(monkeypatch):
    monkeypatch.setattr(albums, "_BATCH_GET_CHUNK", 2)
    records = {k: _album(k, 0, 100 - i) for i, k in enumerate("abcdef")}
    views = {"a": 9, "b": 4, "c": 4, "d": 3, "e": 2, "f": 1}
    with _patch_batch_get(records) as mock_get:
        result = await albums.top_albums_by_views(views, 2)

    # "c" ties "b" and is older; "e"/"f" can't make the list, so aren't read.
    assert [a["album_id"] for a in result] == ["a", "c"]
    assert [c.args[0] for c in mock_get.call_args_list] == [["a", "b"], ["c", "d"]]


async def test_top_albums_by_views_reads_past_deleted_albums(monkeypatch):
    monkeypatch.setattr(albums, "_BATCH_GET_CHUNK", 2)
    with _patch_batch_get({"c": _album("c", 0, 1)}):
        result = await albums.top_albums_by_views({"x": 9, "y": 8, "c": 1}, 1)

    assert [a["album_id"] for a in result] == ["c"]


async def test_top_albums_by_views_caps_scan():
    records = {k: _album(k, 0, 1) for k in "abcd"}
    with _patch_batch_get(records) as mock_get:
        await albums.top_albums_by_views({k: 1 for k in "abcd"}, 1, max_scan=3)

    mock_get.assert_called_once_with(["a", "b", "c"])


async def test_top_albums_by_views_no_views_reads_nothing():
    with _patch_batch_get({}) as mock_get:
        assert await albums.top_albums_by_views({}, 12) == []

    mock_get.assert_not_called()


def _condition_failed():
    return ClientError(
        {"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem"
    )


async def test_mark_published_keeps_existing_value(mock_dynamo_table):
    assert await albums.mark_published("a1", 1000) is True

    mock_dynamo_table.update_item.assert_called_once_with(
        Key={"album_id": "a1"},
        UpdateExpression="SET published_at = if_not_exists(published_at, :p)",
        ConditionExpression="attribute_exists(album_id)",
        ExpressionAttributeValues={":p": 1000},
    )


@pytest.mark.parametrize("value", [True, False])
async def test_set_public(mock_dynamo_table, value):
    assert await albums.set_public("a1", value) is True

    mock_dynamo_table.update_item.assert_called_once_with(
        Key={"album_id": "a1"},
        UpdateExpression="SET is_public = :p",
        ConditionExpression="attribute_exists(album_id)",
        ExpressionAttributeValues={":p": value},
    )


async def test_backfill_published_at_overwrites(mock_dynamo_table):
    assert await albums.backfill_published_at("a1", 1000) is True

    mock_dynamo_table.update_item.assert_called_once_with(
        Key={"album_id": "a1"},
        UpdateExpression="SET published_at = :p",
        ConditionExpression="attribute_exists(album_id)",
        ExpressionAttributeValues={":p": 1000},
    )


async def test_backfill_is_public_only_when_missing(mock_dynamo_table):
    assert await albums.backfill_is_public("a1", True) is True

    mock_dynamo_table.update_item.assert_called_once_with(
        Key={"album_id": "a1"},
        UpdateExpression="SET is_public = :p",
        ConditionExpression=(
            "attribute_exists(album_id) AND attribute_not_exists(is_public)"
        ),
        ExpressionAttributeValues={":p": True},
    )


@pytest.mark.parametrize(
    "func, value",
    [
        (albums.mark_published, 1),
        (albums.set_public, True),
        (albums.backfill_published_at, 1),
        (albums.backfill_is_public, True),
    ],
)
async def test_status_writes_return_false_when_condition_fails(
    mock_dynamo_table, func, value
):
    mock_dynamo_table.update_item.side_effect = _condition_failed()

    assert await func("gone", value) is False


async def test_status_write_raises_other_errors(mock_dynamo_table):
    mock_dynamo_table.update_item.side_effect = ClientError(
        {"Error": {"Code": "ThrottlingException"}}, "UpdateItem"
    )

    with pytest.raises(ClientError):
        await albums.mark_published("a1", 1)


async def test_scan_album_statuses_follows_pagination(mock_dynamo_table):
    mock_dynamo_table.scan.side_effect = [
        {"Items": [{"album_id": "a1"}], "LastEvaluatedKey": {"album_id": "a1"}},
        {"Items": [{"album_id": "a2"}]},
    ]

    assert await albums.scan_album_statuses() == [
        {"album_id": "a1"},
        {"album_id": "a2"},
    ]
    assert mock_dynamo_table.scan.call_count == 2
    assert mock_dynamo_table.scan.call_args.kwargs["ExclusiveStartKey"] == {
        "album_id": "a1"
    }
