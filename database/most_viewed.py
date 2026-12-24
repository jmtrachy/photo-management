"""
Shared query behind the dashboard's all-time "most viewed" lists. Each table it
is used on needs a ByViewCount index (partition=entity_type, sort=view_count).
"""
import json
import logging

from boto3.dynamodb.conditions import Key
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger()

INDEX_NAME = "ByViewCount"

# Page size for ByViewCount queries, and the most items read while collecting
# items tied at the cutoff view count.
PAGE_SIZE = 25
MAX_SCAN = 1000


class IndexNotReady(Exception):
    """An index is still being created or backfilled, so it can't be queried yet."""


async def _is_index_not_ready(table, error: ClientError) -> bool:
    """
    Whether a failed ByViewCount query failed because the index isn't usable yet.

    CloudFormation doesn't wait for a new index, so the app can query it at any
    stage of its creation, and the error differs by stage. Rather than rely on
    the wording alone, ask DynamoDB for the index's status. The wording is still
    checked first, in case the index became active right after the query failed.
    """
    err = error.response.get("Error", {})
    if err.get("Code") not in ("ValidationException", "ResourceNotFoundException"):
        return False
    message = err.get("Message", "").lower()
    if "backfilling" in message or "does not have the specified index" in message:
        return True
    try:
        description = table.meta.client.describe_table(TableName=table.name)
    except (BotoCoreError, ClientError):
        return False
    indexes = description["Table"].get("GlobalSecondaryIndexes", [])
    status = {i["IndexName"]: i.get("IndexStatus") for i in indexes}
    return status.get(INDEX_NAME) != "ACTIVE"


async def query_most_viewed(
    table,
    *,
    entity_type: str,
    id_key: str,
    age_key: str,
    limit: int,
    max_scan: int = MAX_SCAN,
) -> list[dict]:
    """
    Return up to ``limit`` items with the highest ``view_count`` (all time),
    most viewed first. Items that have never been viewed are excluded.

    Ties go to the **oldest** item (lowest ``age_key``). The index only sorts by
    ``view_count``, so the query keeps reading past the ``limit``-th item until
    it has every item tied at that cutoff count, then orders the ties in memory.
    Reading stops after ``max_scan`` items to bound the cost of a pathological
    tie.

    :param table: The table to query
    :param entity_type: The index partition, e.g. "ALBUM"
    :param id_key: The item's id attribute, the final tie-breaker
    :param age_key: The epoch-seconds attribute that says how old an item is
    :raises IndexNotReady: While DynamoDB is still building the index
    """
    if limit <= 0:
        return []
    collected: list[dict] = []
    cutoff: int | None = None
    query_kwargs: dict = {
        "IndexName": INDEX_NAME,
        "KeyConditionExpression": Key("entity_type").eq(entity_type)
        & Key("view_count").gt(0),
        "ScanIndexForward": False,
        "Limit": PAGE_SIZE,
    }
    done = False
    while not done:
        try:
            resp = table.query(**query_kwargs)
        except ClientError as e:
            if await _is_index_not_ready(table, e):
                logger.info(
                    json.dumps(
                        {
                            "event": "most_viewed_index_not_ready",
                            "entity_type": entity_type,
                            "error": str(e),
                        }
                    )
                )
                raise IndexNotReady(INDEX_NAME) from e
            raise
        for item in resp.get("Items", []):
            view_count = int(item.get("view_count", 0))
            if cutoff is not None and view_count < cutoff:
                done = True
                break
            collected.append(item)
            if len(collected) == limit:
                cutoff = view_count
            if len(collected) >= max_scan:
                done = True
                break
        last_key = resp.get("LastEvaluatedKey")
        if not last_key:
            break
        query_kwargs["ExclusiveStartKey"] = last_key

    collected.sort(
        key=lambda i: (
            -int(i.get("view_count", 0)),
            int(i.get(age_key, 0)),
            i.get(id_key, ""),
        )
    )
    return collected[:limit]
