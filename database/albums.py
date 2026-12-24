import os

from . import dynamodb
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

albums_table = dynamodb.Table(os.environ["ALBUMS_TABLE"])

_BATCH_GET_CHUNK = 100

# Page size for ByViewCount queries, and the most items list_most_viewed_albums
# or top_albums_by_views will read while collecting albums tied at the cutoff
# view count.
_MOST_VIEWED_PAGE_SIZE = 25
_MOST_VIEWED_MAX_SCAN = 1000


class IndexNotReady(Exception):
    """A GSI exists but DynamoDB is still backfilling it, so it can't be queried yet."""


def _is_index_backfilling(e: ClientError) -> bool:
    err = e.response.get("Error", {})
    return (
        err.get("Code") == "ValidationException"
        and "backfilling" in err.get("Message", "").lower()
    )

# NOTE: these functions are declared ``async`` so callers can ``await`` them and
# the app is ready for a future long-running server, but the boto3 calls inside
# are synchronous and block the event loop. That is fine while we run on Lambda
# (one request per execution environment). If this ever moves to a long-running
# ASGI server, wrap the blocking calls in ``run_in_executor`` (or switch to an
# async AWS client) so they no longer stall the loop.


async def get_album(album_id: str) -> dict | None:
    """Retrieve a single album by its id, or None if it does not exist."""
    return albums_table.get_item(Key={"album_id": album_id}).get("Item")


async def create_album(item: dict) -> None:
    """Persist a fully-formed album record."""
    albums_table.put_item(Item=item)


async def delete_album(album_id: str) -> None:
    """
    Delete an album record. Does not touch its photos, memberships, shares,
    or collection memberships — the caller is responsible for that cleanup.
    """
    albums_table.delete_item(Key={"album_id": album_id})


async def list_recent_albums(limit: int) -> list[dict]:
    """
    Return the most recently created albums (newest first) via the ByCreatedAt
    index, up to ``limit``.
    """
    resp = albums_table.query(
        IndexName="ByCreatedAt",
        KeyConditionExpression=Key("entity_type").eq("ALBUM"),
        ScanIndexForward=False,
        Limit=limit,
    )
    return resp.get("Items", [])


async def list_most_viewed_albums(
    limit: int, max_scan: int = _MOST_VIEWED_MAX_SCAN
) -> list[dict]:
    """
    Return up to ``limit`` albums with the highest ``view_count`` (all time),
    most viewed first, via the ByViewCount index. Albums that have never been
    viewed (``view_count`` 0) are excluded.

    Ties go to the **oldest** album (earliest ``created_at``): a newer album
    has to overtake the current leader, not merely match it. The index only
    sorts by ``view_count``, so the query keeps reading past the ``limit``-th
    album until it has every album tied at that cutoff count, then orders by
    ``(-view_count, created_at)`` in memory. Reading stops after ``max_scan``
    items to bound the cost of a pathological tie.
    """
    if limit <= 0:
        return []
    collected: list[dict] = []
    cutoff: int | None = None
    query_kwargs: dict = {
        "IndexName": "ByViewCount",
        "KeyConditionExpression": Key("entity_type").eq("ALBUM")
        & Key("view_count").gt(0),
        "ScanIndexForward": False,
        "Limit": _MOST_VIEWED_PAGE_SIZE,
    }
    done = False
    while not done:
        try:
            resp = albums_table.query(**query_kwargs)
        except ClientError as e:
            if _is_index_backfilling(e):
                raise IndexNotReady("ByViewCount") from e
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
        key=lambda a: (
            -int(a.get("view_count", 0)),
            int(a.get("created_at", 0)),
            a.get("album_id", ""),
        )
    )
    return collected[:limit]


async def top_albums_by_views(
    views_by_album: dict[str, int], limit: int, max_scan: int = _MOST_VIEWED_MAX_SCAN
) -> list[dict]:
    """
    Return up to ``limit`` album records ranked by the given view counts (for
    example, views in the past week), most viewed first. The records are
    unchanged: their ``view_count`` is still the all-time total.

    Albums with no views, and ids whose album no longer exists, are left out.
    Ties go to the **oldest** album, as in list_most_viewed_albums. Only the
    leading albums are fetched: reading stops once ``limit`` albums and
    everything tied with the last of them are in hand, or after ``max_scan``
    ids.
    """
    if limit <= 0:
        return []
    ranked = sorted(
        (aid for aid, views in views_by_album.items() if views > 0),
        key=lambda aid: (-views_by_album[aid], aid),
    )[:max_scan]
    found: list[dict] = []
    for i in range(0, len(ranked), _BATCH_GET_CHUNK):
        chunk = ranked[i : i + _BATCH_GET_CHUNK]
        if len(found) >= limit:
            cutoff = views_by_album[found[limit - 1]["album_id"]]
            if views_by_album[chunk[0]] < cutoff:
                break
        album_by_id = await batch_get_albums(chunk)
        found.extend(album_by_id[aid] for aid in chunk if aid in album_by_id)

    found.sort(
        key=lambda a: (
            -views_by_album[a["album_id"]],
            int(a.get("created_at", 0)),
            a["album_id"],
        )
    )
    return found[:limit]


async def batch_get_albums(album_ids: list[str]) -> dict[str, dict]:
    """
    Fetch multiple albums by id in batched reads, returning a mapping of
    album_id to record. Ids that don't exist are omitted. Keys are fetched in
    chunks of 100 (the BatchGetItem limit) with UnprocessedKeys retried.
    """
    table_name = albums_table.name
    album_by_id: dict[str, dict] = {}
    for i in range(0, len(album_ids), _BATCH_GET_CHUNK):
        chunk = album_ids[i : i + _BATCH_GET_CHUNK]
        request_items: dict = {
            table_name: {"Keys": [{"album_id": aid} for aid in chunk]}
        }
        while request_items:
            resp = dynamodb.batch_get_item(RequestItems=request_items)
            for a in resp.get("Responses", {}).get(table_name, []):
                album_by_id[a["album_id"]] = a
            request_items = resp.get("UnprocessedKeys") or {}
    return album_by_id


async def set_cover(album_id: str, cover_photo_id: str) -> None:
    """Set an album's cover photo."""
    albums_table.update_item(
        Key={"album_id": album_id},
        UpdateExpression="SET cover_photo_id = :cpid",
        ExpressionAttributeValues={":cpid": cover_photo_id},
    )


async def remove_cover(album_id: str) -> None:
    """Clear an album's cover photo."""
    albums_table.update_item(
        Key={"album_id": album_id},
        UpdateExpression="REMOVE cover_photo_id",
    )


async def set_title(album_id: str, title: str) -> None:
    """Update an album's title (and its lowercased search field)."""
    albums_table.update_item(
        Key={"album_id": album_id},
        UpdateExpression="SET title = :t, title_lower = :tl",
        ExpressionAttributeValues={":t": title, ":tl": title.lower()},
    )


async def set_subjects(album_id: str, subjects: list[str]) -> None:
    """Replace an album's subject list."""
    albums_table.update_item(
        Key={"album_id": album_id},
        UpdateExpression="SET subjects = :s",
        ExpressionAttributeValues={":s": subjects},
    )


async def set_event_date(album_id: str, event_date: int) -> None:
    """Set an album's event date."""
    albums_table.update_item(
        Key={"album_id": album_id},
        UpdateExpression="SET event_date = :d",
        ExpressionAttributeValues={":d": event_date},
    )


async def remove_event_date(album_id: str) -> None:
    """Clear an album's event date."""
    albums_table.update_item(
        Key={"album_id": album_id},
        UpdateExpression="REMOVE event_date",
    )


async def set_sort_order(album_id: str, sort_order: str) -> None:
    """Set an album's default photo display order ("asc" or "desc")."""
    albums_table.update_item(
        Key={"album_id": album_id},
        UpdateExpression="SET sort_order = :s",
        ExpressionAttributeValues={":s": sort_order},
    )


async def reset_counts(album_id: str) -> None:
    """Reset an album's view and download counts to zero."""
    albums_table.update_item(
        Key={"album_id": album_id},
        UpdateExpression="SET view_count = :zero, download_count = :zero",
        ExpressionAttributeValues={":zero": 0},
    )


async def increment_view_count(album_id: str) -> None:
    """Atomically increment an album's view count by one."""
    albums_table.update_item(
        Key={"album_id": album_id},
        UpdateExpression="ADD view_count :one",
        ExpressionAttributeValues={":one": 1},
    )


async def increment_download_count(album_id: str) -> None:
    """Atomically increment an album's download count by one."""
    albums_table.update_item(
        Key={"album_id": album_id},
        UpdateExpression="ADD download_count :one",
        ExpressionAttributeValues={":one": 1},
    )
