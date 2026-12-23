import os
import secrets
from datetime import date, datetime, timedelta, timezone

from . import dynamodb
from boto3.dynamodb.conditions import Key

album_stats_table = dynamodb.Table(os.environ["ALBUM_STATS_TABLE"])

# NOTE: these functions are declared ``async`` so callers can ``await`` them and
# the app is ready for a future long-running server, but the boto3 calls inside
# are synchronous and block the event loop. That is fine while we run on Lambda
# (one request per execution environment). If this ever moves to a long-running
# ASGI server, wrap the blocking calls in ``run_in_executor`` (or switch to an
# async AWS client) so they no longer stall the loop.
#
# The table stores one item per view/download *event* (not a pre-aggregated
# counter), keyed pk=DATE#<YYYY-MM-DD> (UTC), sk=TS#<epoch>#<album_id>#<event_type>#<rand>.
# The date-first pk keeps "everything that happened on day X across every
# album" a single Query, independent of how many albums exist. The random
# suffix is load-bearing, not decoration: two events landing in the same
# second would otherwise silently overwrite each other via put_item. The
# ByAlbum GSI (partition=album_id, sort=ts) gives the inverse lookup — one
# album's events across all time, in chronological order, with ts a real
# numeric attribute so any window (last 24h, a calendar day in any timezone,
# etc.) can be sliced at read time instead of being locked in at write time.
# See designs/STATS.md.


def _date_key(epoch: int) -> str:
    """The UTC day (YYYY-MM-DD) an epoch-seconds timestamp falls on."""
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d")


async def _log_event(album_id: str, event_type: str, epoch: int) -> None:
    day = _date_key(epoch)
    rand = secrets.token_hex(4)
    album_stats_table.put_item(
        Item={
            "pk": f"DATE#{day}",
            "sk": f"TS#{epoch}#{album_id}#{event_type}#{rand}",
            "album_id": album_id,
            "event_type": event_type,
            "ts": epoch,
        }
    )


async def increment_view_count(album_id: str, epoch: int) -> None:
    """Record a view event for an album at the given moment (epoch seconds, UTC)."""
    await _log_event(album_id, "view", epoch)


async def increment_download_count(album_id: str, epoch: int) -> None:
    """Record a download event for an album at the given moment (epoch seconds, UTC)."""
    await _log_event(album_id, "download", epoch)


async def get_stats_for_date(date: str) -> list[dict]:
    """
    Return every view/download event across every album on a single UTC day,
    in one query regardless of how many albums exist. Follows pagination to
    completion.

    :param date: The day to fetch, as YYYY-MM-DD (UTC)
    :return: Raw event rows (album_id, event_type, ts, ...), unordered
    """
    rows: list[dict] = []
    last_key = None
    while True:
        kw: dict = {"KeyConditionExpression": Key("pk").eq(f"DATE#{date}")}
        if last_key:
            kw["ExclusiveStartKey"] = last_key
        resp = album_stats_table.query(**kw)
        rows.extend(resp.get("Items", []))
        last_key = resp.get("LastEvaluatedKey")
        if not last_key:
            break
    return rows


async def count_events_by_album(start_ts: int, end_ts: int) -> dict[str, dict[str, int]]:
    """
    Count every album's events between two moments (epoch seconds, both
    inclusive). Runs one paginated Query per UTC day the range touches, so the
    cost follows the number of events in the range, not the number of albums.
    Events are tallied page by page rather than held in memory.

    :param start_ts: Inclusive lower bound
    :param end_ts: Inclusive upper bound
    :return: album_id -> {event_type: count}. Albums without events are absent
    """
    counts: dict[str, dict[str, int]] = {}
    # sk starts with "TS#<epoch>#", so it sorts by time within a day. "$" is the
    # character right after "#", which makes the upper bound cover every event
    # in the end_ts second.
    sk_range = Key("sk").between(f"TS#{start_ts}#", f"TS#{end_ts}$")
    day = date.fromisoformat(_date_key(start_ts))
    last_day = date.fromisoformat(_date_key(end_ts))
    while day <= last_day:
        kw: dict = {
            "KeyConditionExpression": Key("pk").eq(f"DATE#{day.isoformat()}") & sk_range,
            "ProjectionExpression": "album_id, event_type",
        }
        while True:
            resp = album_stats_table.query(**kw)
            for event in resp.get("Items", []):
                by_type = counts.setdefault(event["album_id"], {})
                event_type = event["event_type"]
                by_type[event_type] = by_type.get(event_type, 0) + 1
            last_key = resp.get("LastEvaluatedKey")
            if not last_key:
                break
            kw["ExclusiveStartKey"] = last_key
        day += timedelta(days=1)
    return counts


async def get_history(
    album_id: str, *, start_ts: int | None = None, end_ts: int | None = None
) -> list[dict]:
    """
    Return an album's view/download events, via the ByAlbum index (oldest-
    first, since ts is the GSI's sort key). Follows pagination to completion.

    :param album_id: The album to fetch
    :param start_ts: Optional inclusive lower bound (epoch seconds). Must be
        given together with end_ts.
    :param end_ts: Optional inclusive upper bound (epoch seconds). Must be
        given together with start_ts.
    :return: Raw event rows (album_id, event_type, ts, ...), oldest-first
    """
    key_condition = Key("album_id").eq(album_id)
    if start_ts is not None and end_ts is not None:
        key_condition &= Key("ts").between(start_ts, end_ts)

    rows: list[dict] = []
    last_key = None
    while True:
        kw: dict = {
            "IndexName": "ByAlbum",
            "KeyConditionExpression": key_condition,
        }
        if last_key:
            kw["ExclusiveStartKey"] = last_key
        resp = album_stats_table.query(**kw)
        rows.extend(resp.get("Items", []))
        last_key = resp.get("LastEvaluatedKey")
        if not last_key:
            break
    return rows


async def delete_album_events(album_id: str) -> int:
    """
    Delete every view/download event recorded for an album, found via the
    ByAlbum index and deleted by base-table key (pk, sk). Follows pagination
    to completion. ``batch_writer`` handles the 25-item batching and retries
    unprocessed items.

    :param album_id: The album whose events should be deleted
    :return: The number of events deleted
    """
    deleted = 0
    last_key = None
    with album_stats_table.batch_writer() as batch:
        while True:
            kw: dict = {
                "IndexName": "ByAlbum",
                "KeyConditionExpression": Key("album_id").eq(album_id),
                "ProjectionExpression": "pk, sk",
            }
            if last_key:
                kw["ExclusiveStartKey"] = last_key
            resp = album_stats_table.query(**kw)
            for item in resp.get("Items", []):
                batch.delete_item(Key={"pk": item["pk"], "sk": item["sk"]})
                deleted += 1
            last_key = resp.get("LastEvaluatedKey")
            if not last_key:
                break
    return deleted
