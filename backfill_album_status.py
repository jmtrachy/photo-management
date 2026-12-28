"""One-time backfill of album status (issue #76).

Sets two fields on existing albums:

- published_at: the creation time of the album's oldest share link. Albums
  without a link are left as Drafts.
- is_public: true if the album is listed in at least one collection, otherwise
  false. Albums that already have a value keep it.

Deploy the app version that writes these fields before running this. It is safe
to run more than once. By default it only prints the proposed changes; pass
--apply to save them. With AWS credentials and a region configured:

    ALBUMS_TABLE=... SHARES_TABLE=... COLLECTION_ALBUMS_TABLE=... \\
        python backfill_album_status.py [--apply]

The table names are in the PhotoManagementStack outputs.
"""
import argparse
import asyncio

from database import albums, collection_albums, shares


def plan_changes(
    album_items: list[dict], oldest_share: dict[str, int], listed_ids: set[str]
) -> list[dict]:
    """
    Work out what the backfill would change. Each entry has the ``album_id``,
    ``title`` and only the fields that need writing.
    """
    changes = []
    for album in album_items:
        album_id = album["album_id"]
        fields: dict = {}
        shared_at = oldest_share.get(album_id)
        if shared_at is not None and album.get("published_at") != shared_at:
            fields["published_at"] = shared_at
        if "is_public" not in album:
            fields["is_public"] = album_id in listed_ids
        if fields:
            changes.append(
                {"album_id": album_id, "title": album.get("title", ""), **fields}
            )
    return changes


async def run(apply: bool) -> list[dict]:
    """Print the proposed changes, and save them if ``apply`` is set."""
    album_items = await albums.scan_album_statuses()
    changes = plan_changes(
        album_items,
        await shares.oldest_album_share_times(),
        await collection_albums.all_listed_album_ids(),
    )
    for change in changes:
        fields = ", ".join(
            f"{name}={change[name]}"
            for name in ("published_at", "is_public")
            if name in change
        )
        print(f"{change['album_id']}  {change['title']!r}: {fields}")
        if not apply:
            continue
        if "published_at" in change:
            if not await albums.backfill_published_at(
                change["album_id"], change["published_at"]
            ):
                print("  skipped published_at: album no longer exists")
        if "is_public" in change:
            if not await albums.backfill_is_public(
                change["album_id"], change["is_public"]
            ):
                print("  skipped is_public: album deleted or value already set")

    print(f"{len(changes)} of {len(album_items)} albums need changes.")
    print("Changes applied." if apply else "Dry run: nothing saved. Use --apply.")
    return changes


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Backfill album status fields.")
    parser.add_argument("--apply", action="store_true", help="save the changes")
    asyncio.run(run(parser.parse_args().apply))
