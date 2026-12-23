import pytest
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from database import albums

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
        Limit=albums._MOST_VIEWED_PAGE_SIZE,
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

    with pytest.raises(albums.IndexNotReady):
        await albums.list_most_viewed_albums(5)


async def test_list_most_viewed_albums_other_errors_propagate(mock_dynamo_table):
    mock_dynamo_table.query.side_effect = _client_error(
        "ValidationException", "Some other problem"
    )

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
