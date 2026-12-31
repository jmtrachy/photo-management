"""One-time backfill of per-album photo counts (issue #85).

Adds up each photo's past views and downloads within each album from the web
app's CloudWatch logs, and adds them to view_count and download_count on the
album-photo membership rows. It leaves out:

- events from before the album's most recent "Reset counts"
- events from the cutoff onwards, which the app has already counted
- photos that are no longer in the album

Deploy the app version that writes these counts first. The cutoff is the time
that version went live: right after the deploy, it's the web Lambda function's
LastModified time. Don't use "Reset counts" while this is running.

It is safe to run more than once: rows that were already backfilled are skipped.
By default it only prints the proposed changes; pass --apply to save them. With
AWS credentials and a region configured:

    MEMBERSHIPS_TABLE=... python backfill_photo_album_counts.py \\
        --log-group /aws/lambda/... --cutoff 2026-12-31T18:30:00+00:00 [--apply]

The table name is in the PhotoManagementStack outputs.
"""
import argparse
import asyncio
import json
from collections.abc import Iterable, Iterator
from datetime import datetime, timezone

import boto3

from database import memberships

VIEWED = "public_photo_viewed"
DOWNLOADED = "public_photo_downloaded"
RESET = "album_counts_reset"


def parse_cutoff(value: str) -> int:
    """Convert an ISO 8601 time with a UTC offset to epoch milliseconds."""
    try:
        cutoff = datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an ISO 8601 time: {value}")
    if cutoff.tzinfo is None:
        raise argparse.ArgumentTypeError("needs a UTC offset, such as +00:00")
    if cutoff > datetime.now(timezone.utc):
        raise argparse.ArgumentTypeError("must not be in the future")
    return int(cutoff.timestamp() * 1000)


def read_log_events(log_group: str) -> Iterator[tuple[int, dict]]:
    """
    Yield (epoch milliseconds, entry) for every photo view, photo download and
    album reset in the log group. Raises ValueError on a matching line that
    isn't a readable entry, rather than silently undercounting.
    """
    pages = boto3.client("logs").get_paginator("filter_log_events").paginate(
        logGroupName=log_group,
        filterPattern=f'?"{VIEWED}" ?"{DOWNLOADED}" ?"{RESET}"',
    )
    for page in pages:
        for event in page["events"]:
            # Lambda puts a level, timestamp and request id before the JSON.
            message = event["message"]
            start = message.find("{")
            try:
                entry = json.loads(message[start:]) if start >= 0 else None
            except json.JSONDecodeError:
                entry = None
            if not isinstance(entry, dict) or "event" not in entry:
                raise ValueError(f"Unreadable log entry: {message!r}")
            yield event["timestamp"], entry


def tally(
    events: Iterable[tuple[int, dict]], cutoff_ms: int
) -> dict[tuple[str, str], tuple[int, int]]:
    """
    Add up (views, downloads) per (album_id, photo_id), leaving out events from
    the cutoff onwards or from before the album's last reset. Resets count even
    if they came after the cutoff. Events can be in any order.
    """
    last_reset: dict[str, int] = {}
    photo_events: list[tuple[int, str, str, str]] = []
    for ts, entry in events:
        name = entry["event"]
        if name == RESET:
            album_id = entry["album_id"]
            last_reset[album_id] = max(ts, last_reset.get(album_id, ts))
        elif name in (VIEWED, DOWNLOADED) and ts < cutoff_ms:
            photo_events.append((ts, name, entry["album_id"], entry["photo_id"]))

    totals: dict[tuple[str, str], tuple[int, int]] = {}
    for ts, name, album_id, photo_id in photo_events:
        if album_id in last_reset and ts <= last_reset[album_id]:
            continue
        views, downloads = totals.get((album_id, photo_id), (0, 0))
        if name == VIEWED:
            views += 1
        else:
            downloads += 1
        totals[(album_id, photo_id)] = (views, downloads)
    return totals


async def run(log_group: str, cutoff_ms: int, apply: bool) -> None:
    """Print the proposed changes, and save them if ``apply`` is set."""
    totals = tally(read_log_events(log_group), cutoff_ms)
    changed = removed = done = views_added = downloads_added = 0
    for (album_id, photo_id), (views, downloads) in sorted(totals.items()):
        row = await memberships.get_membership(album_id, photo_id)
        if row is None:
            removed += 1
            continue
        if row.get("counts_backfilled"):
            done += 1
            continue
        print(f"{album_id}  {photo_id}: +{views} views, +{downloads} downloads")
        if apply and not await memberships.backfill_counts(
            album_id, photo_id, views, downloads
        ):
            print("  skipped: just removed from the album or already backfilled")
            continue
        changed += 1
        views_added += views
        downloads_added += downloads

    print(
        f"{changed} album photos: +{views_added} views, "
        f"+{downloads_added} downloads."
    )
    print(f"Skipped {removed} no longer in the album, {done} already backfilled.")
    print("Changes applied." if apply else "Dry run: nothing saved. Use --apply.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Backfill per-album photo counts.")
    parser.add_argument("--log-group", required=True, help="the web Lambda's log group")
    parser.add_argument(
        "--cutoff",
        required=True,
        type=parse_cutoff,
        help="when the new counting code went live, in ISO 8601 with a UTC offset",
    )
    parser.add_argument("--apply", action="store_true", help="save the changes")
    args = parser.parse_args()
    asyncio.run(run(args.log_group, args.cutoff, args.apply))
