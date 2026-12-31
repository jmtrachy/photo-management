import os

from . import dynamodb
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

memberships_table = dynamodb.Table(os.environ["MEMBERSHIPS_TABLE"])

_BATCH_GET_CHUNK = 100

# NOTE: these functions are declared ``async`` so callers can ``await`` them and
# the app is ready for a future long-running server, but the boto3 calls inside
# are synchronous and block the event loop. That is fine while we run on Lambda
# (one request per execution environment). If this ever moves to a long-running
# ASGI server, wrap the blocking calls in ``run_in_executor`` (or switch to an
# async AWS client) so they no longer stall the loop.
#
# The table stores album<->photo membership as items keyed pk=ALBUM#<album_id>,
# sk=PHOTO#<photo_id>. Callers deal in plain album_id / photo_id values; this
# module owns the ALBUM#/PHOTO# key encoding.
#
# Rows also carry optional view_count / download_count: the photo's public views
# and downloads through this album only. Missing means zero. See designs/STATS.md.


async def list_album_photo_ids(album_id: str, *, reverse: bool = True) -> list[str]:
    """
    Return every photo_id in an album, ordered by taken_at.

    Follows pagination to completion.

    :param album_id: The album to list
    :param reverse: True for newest-first (the historical default, used by
        callers like cover-selection that always want "the newest photo"
        regardless of an album's own display-order preference), False for
        oldest-first. Callers rendering an album's display order should pass
        the album's stored preference explicitly rather than rely on this
        default.
    :return: Ordered list of photo ids
    """
    memberships: list[dict] = []
    last_key = None
    while True:
        kw: dict = {"KeyConditionExpression": Key("pk").eq(f"ALBUM#{album_id}")}
        if last_key:
            kw["ExclusiveStartKey"] = last_key
        resp = memberships_table.query(**kw)
        memberships.extend(resp.get("Items", []))
        last_key = resp.get("LastEvaluatedKey")
        if not last_key:
            break
    memberships.sort(key=lambda m: int(m.get("taken_at", 0)), reverse=reverse)
    return [m["sk"].split("#", 1)[1] for m in memberships]


async def list_photo_album_ids(photo_id: str) -> list[str]:
    """
    Return every album_id a photo belongs to, via the ByPhoto index.

    Follows pagination to completion.

    :param photo_id: The photo to look up
    :return: The album ids the photo is a member of (unordered)
    """
    album_ids: list[str] = []
    last_key = None
    while True:
        kw: dict = {
            "IndexName": "ByPhoto",
            "KeyConditionExpression": Key("sk").eq(f"PHOTO#{photo_id}"),
        }
        if last_key:
            kw["ExclusiveStartKey"] = last_key
        resp = memberships_table.query(**kw)
        for m in resp.get("Items", []):
            pk = m["pk"]
            if pk.startswith("ALBUM#"):
                album_ids.append(pk.split("#", 1)[1])
        last_key = resp.get("LastEvaluatedKey")
        if not last_key:
            break
    return album_ids


async def get_membership(album_id: str, photo_id: str) -> dict | None:
    """
    Return the membership record tying a photo to an album, or None if the photo
    is not in that album.
    """
    return memberships_table.get_item(
        Key={"pk": f"ALBUM#{album_id}", "sk": f"PHOTO#{photo_id}"}
    ).get("Item")


async def find_existing_memberships(
    pairs: list[tuple[str, str]]
) -> set[tuple[str, str]]:
    """
    Given (album_id, photo_id) pairs, return the subset that already exist.

    Used to make membership writes idempotent. Keys are fetched in chunks of 100
    (the DynamoDB BatchGetItem limit) and any UnprocessedKeys are retried.

    :param pairs: (album_id, photo_id) pairs to check
    :return: The pairs that already have a membership record
    """
    table_name = memberships_table.name
    existing: set[tuple[str, str]] = set()

    for i in range(0, len(pairs), _BATCH_GET_CHUNK):
        chunk = pairs[i : i + _BATCH_GET_CHUNK]
        keys = [
            {"pk": f"ALBUM#{aid}", "sk": f"PHOTO#{pid}"} for aid, pid in chunk
        ]
        request_items = {
            table_name: {"Keys": keys, "ProjectionExpression": "pk, sk"}
        }
        while request_items:
            resp = dynamodb.batch_get_item(RequestItems=request_items)
            for item in resp.get("Responses", {}).get(table_name, []):
                aid = item["pk"].split("#", 1)[1]
                pid = item["sk"].split("#", 1)[1]
                existing.add((aid, pid))
            request_items = resp.get("UnprocessedKeys") or {}
    return existing


async def add_memberships(entries: list[dict]) -> None:
    """
    Batch-write album memberships.

    :param entries: Each a dict with keys ``album_id``, ``photo_id`` and
        ``taken_at``
    """
    with memberships_table.batch_writer() as batch:
        for e in entries:
            batch.put_item(
                Item={
                    "pk": f"ALBUM#{e['album_id']}",
                    "sk": f"PHOTO#{e['photo_id']}",
                    "taken_at": e["taken_at"],
                }
            )


async def remove_memberships(pairs: list[tuple[str, str]]) -> None:
    """
    Batch-delete album memberships given (album_id, photo_id) pairs.
    """
    with memberships_table.batch_writer() as batch:
        for aid, pid in pairs:
            batch.delete_item(
                Key={"pk": f"ALBUM#{aid}", "sk": f"PHOTO#{pid}"}
            )


async def _update_if(condition: str, **update) -> bool:
    """Run a conditional update_item. Returns False if the condition fails."""
    try:
        memberships_table.update_item(ConditionExpression=condition, **update)
    except ClientError as e:
        if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        return False
    return True


async def _add_counts(
    album_id: str, photo_id: str, views: int, downloads: int
) -> bool:
    """
    Atomically add to a photo's counts within one album. Returns False, writing
    nothing, if the photo is no longer in the album.
    """
    return await _update_if(
        "attribute_exists(pk)",
        Key={"pk": f"ALBUM#{album_id}", "sk": f"PHOTO#{photo_id}"},
        UpdateExpression="ADD view_count :v, download_count :d",
        ExpressionAttributeValues={":v": views, ":d": downloads},
    )


async def increment_view_count(album_id: str, photo_id: str) -> bool:
    """
    Count one view of a photo within an album. Returns False if the photo is no
    longer in the album.
    """
    return await _add_counts(album_id, photo_id, 1, 0)


async def increment_download_count(album_id: str, photo_id: str) -> bool:
    """
    Count one download of a photo within an album. Returns False if the photo is
    no longer in the album.
    """
    return await _add_counts(album_id, photo_id, 0, 1)


async def reset_counts(album_id: str) -> None:
    """
    Reset the view and download counts of every photo within one album. The same
    photos' counts in other albums are left alone. Only rows that have counts
    are written to.
    """
    kw: dict = {
        "KeyConditionExpression": Key("pk").eq(f"ALBUM#{album_id}"),
        "FilterExpression": Attr("view_count").gt(0) | Attr("download_count").gt(0),
        "ProjectionExpression": "pk, sk",
    }
    while True:
        resp = memberships_table.query(**kw)
        for m in resp.get("Items", []):
            await _update_if(
                "attribute_exists(pk)",
                Key={"pk": m["pk"], "sk": m["sk"]},
                UpdateExpression="SET view_count = :zero, download_count = :zero",
                ExpressionAttributeValues={":zero": 0},
            )
        if not resp.get("LastEvaluatedKey"):
            return
        kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


async def backfill_counts(
    album_id: str, photo_id: str, views: int, downloads: int
) -> bool:
    """
    Add historical counts to a photo within an album, at most once. For the
    one-time count backfill: the ``counts_backfilled`` marker is set in the same
    write, so running it again can't add the counts twice. Returns False if the
    photo is no longer in the album or was already backfilled.
    """
    return await _update_if(
        "attribute_exists(pk) AND attribute_not_exists(counts_backfilled)",
        Key={"pk": f"ALBUM#{album_id}", "sk": f"PHOTO#{photo_id}"},
        UpdateExpression=(
            "SET counts_backfilled = :true ADD view_count :v, download_count :d"
        ),
        ExpressionAttributeValues={":true": True, ":v": views, ":d": downloads},
    )
