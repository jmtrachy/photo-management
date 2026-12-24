from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from database import most_viewed

pytestmark = pytest.mark.asyncio


def _error(code, message="Some message", operation="Query"):
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


def _table(error, indexes=None):
    table = MagicMock()
    table.name = "test-table"
    table.query.side_effect = error
    table.meta.client.describe_table.return_value = {
        "Table": {"GlobalSecondaryIndexes": indexes or []}
    }
    return table


async def _query(table):
    return await most_viewed.query_most_viewed(
        table, entity_type="PHOTO", id_key="photo_id", age_key="taken_at", limit=12
    )


@pytest.mark.parametrize("code", ["ValidationException", "ResourceNotFoundException"])
async def test_index_still_creating_raises_not_ready_whatever_the_message(code):
    table = _table(
        _error(code), [{"IndexName": "ByViewCount", "IndexStatus": "CREATING"}]
    )

    with pytest.raises(most_viewed.IndexNotReady):
        await _query(table)

    table.meta.client.describe_table.assert_called_once_with(TableName="test-table")


async def test_missing_index_raises_not_ready():
    table = _table(
        _error("ValidationException"),
        [{"IndexName": "ByTakenAt", "IndexStatus": "ACTIVE"}],
    )

    with pytest.raises(most_viewed.IndexNotReady):
        await _query(table)


@pytest.mark.parametrize(
    "message",
    [
        "Cannot read from backfilling global secondary index: ByViewCount",
        "The table does not have the specified index: ByViewCount",
    ],
)
async def test_known_messages_raise_not_ready_even_if_index_is_now_active(message):
    table = _table(
        _error("ValidationException", message),
        [{"IndexName": "ByViewCount", "IndexStatus": "ACTIVE"}],
    )

    with pytest.raises(most_viewed.IndexNotReady):
        await _query(table)


async def test_error_with_active_index_propagates():
    table = _table(
        _error("ValidationException"),
        [{"IndexName": "ByViewCount", "IndexStatus": "ACTIVE"}],
    )

    with pytest.raises(ClientError):
        await _query(table)


async def test_unrelated_error_propagates_without_describing_table():
    table = _table(_error("AccessDeniedException"))

    with pytest.raises(ClientError):
        await _query(table)

    table.meta.client.describe_table.assert_not_called()


async def test_original_error_propagates_when_describe_fails():
    table = _table(_error("ValidationException", "original"))
    table.meta.client.describe_table.side_effect = _error(
        "AccessDeniedException", operation="DescribeTable"
    )

    with pytest.raises(ClientError, match="original"):
        await _query(table)
