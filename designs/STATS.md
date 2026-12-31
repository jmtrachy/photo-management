# Stats: what the site tracks today

The site tracks views and downloads at two levels: **albums** and **photos**. Albums get both a running
total and a timestamped event log, which drives the views chart. Photos get only a running total.

All counting happens on the **public** (share-link) side. Admin activity in the console (opening an album,
downloading an original from `/api/photos/{id}/download`) is never counted.

---

## Albums: the big picture

Each album shows two numbers in the admin console: **views** and **downloads**.

- **A view** is one load of the public album page (`/a/{share_id}`). Every page load counts: there's no
  per-visitor dedup, so a refresh counts again, and so does you opening your own share link.
- **A download** is one successful "Download all" of the album zip. Clicks that only start or wait on a zip
  build don't count. The count goes up once, when the zip is ready and the visitor gets the download link.

Where the numbers show up:

- **Albums list** (`albums.html`) and **collection detail** (`collection.html`): views and downloads on each
  album card, with a "most viewed" sort.
- **Album detail** (`album.html`): view and download totals in the header. The view count is a link that
  opens a **views chart** with three windows:
  - **24h**: 24 hourly bars
  - **7d**: 28 six-hour bars
  - **30d**: 30 daily bars
  All three are rolling windows that end "now", not calendar days. The chart shows views only; downloads
  aren't charted.
- **Dashboard** (`dashboard.html` at `/dashboard`, where sign-in lands): a "Top 12 viewed albums" grid
  of small cover thumbnails, each with its shoot date and views/downloads, most viewed first. A dropdown
  switches between **Past week** (the default: a rolling 7 days ending now, with views and downloads counted
  within those 7 days) and **All time** (running totals). Albums with zero views in the chosen period are
  left out. **Ties go to the oldest album** (earliest `created_at`), so a newer
  album has to overtake the leader, not just match it.
- **All Photos** (`all_photos.html` at `/all_photos`): album view counts in the "Add to album" picker.

**Reset counts** (album detail) sets the album's view/download totals back to zero, along with the totals
of every photo in the album, and deletes all of the album's events from the stats table, so the views
chart starts empty too. It's meant for clearing out test views before an album is shared publicly.

## Albums: how it works

Each album event is written to two places, one after the other in the same request handler:

### 1. Running totals on the album item

`view_count` and `download_count` attributes on the album's row in the albums table, bumped atomically with
`UpdateItem ADD … :one` (`database/albums.py`: `increment_view_count`, `increment_download_count`). This
is what every list and header reads, so showing a total never needs aggregation. `reset_counts` `SET`s
both back to 0.

The **`ByViewCount` GSI** on the albums table (partition `entity_type = "ALBUM"`, sort `view_count`) serves
the dashboard's all-time top list (`GET /api/dashboard/top-albums?window=all` → `albums.list_most_viewed_albums`). It queries
in descending order with `view_count > 0`. The index can't sort by `created_at` within a tie, so the query
keeps reading past the Nth album until it has every album tied at the cutoff count, then orders by
`(-view_count, created_at)` in memory. Reading is capped at 1,000 items so a huge tie can't turn into a full
read. Because `view_count` is the index's sort key, every album view also writes to this index.

CloudFormation doesn't wait for a new index to be built, so queries can fail for a while after the deploy that
adds one. `database/most_viewed.py` then checks the index's status and raises `IndexNotReady`, and the endpoint
returns a 503 that the dashboard shows as "still being indexed".

The reset endpoint (`POST /api/albums/{album_id}/reset-counts`) also calls
`album_stats.delete_album_events`, which pages through the album's events on the `ByAlbum` GSI and deletes
each one by its base-table key (`pk`, `sk`) with a `batch_writer`. The number deleted is logged as
`events_deleted` on the `album_counts_reset` log line.

### 2. Event log in the album stats table

One item per event, stored in `AlbumStatsTableV2` (`database/album_stats.py`, env `ALBUM_STATS_TABLE`):

| Attribute    | Example                                        | Notes                                                    |
|--------------|------------------------------------------------|----------------------------------------------------------|
| `pk`         | `DATE#2026-12-23`                              | UTC day of the event                                     |
| `sk`         | `TS#1766491200#a1b2c3d4e5f6a7b8#view#9f3e21ab` | epoch, album, event type, 4 random bytes                 |
| `album_id`   | `a1b2c3d4e5f6a7b8`                             | GSI partition key                                        |
| `event_type` | `view` / `download`                            |                                                          |
| `ts`         | `1766491200`                                   | epoch seconds (number), GSI sort key                     |

Design points:

- **Raw events, not pre-aggregated counters.** Bucketing happens when the data is read, so any window
  (hourly, 6-hourly, daily, in any timezone) can be sliced from the same data without deciding up front.
- **Date-first primary key.** `pk=DATE#…` means "everything that happened across every album on day X" is a
  single `Query`, however many albums exist. `count_events_by_album` uses this for the
  dashboard's past-week list (see below). `get_stats_for_date` returns one day's raw events; nothing in the
  app calls it yet (only tests do).
- **`ByAlbum` GSI** (`album_id` + numeric `ts`) gives the inverse lookup: one album's events in time order,
  with an optional `between(start_ts, end_ts)` range. `get_history` uses this.
- **The random suffix on `sk` matters.** Without it, two events for the same album and type in the same
  second would have identical keys, and the second `put_item` would silently overwrite the first.
- **Why "V2".** The table's logical ID was bumped so CloudFormation would replace the table outright instead
  of swapping a GSI in place. The old design stored per-(date, album) counter rows, and those were
  low-volume enough to throw away rather than migrate.

### Chart request flow

`GET /api/albums/{album_id}/stats?window=24h|7d|30d` (admin only, `app.py`: `get_album_stats`):

1. Look up `(num_buckets, bucket_seconds)` for the window: `24h → (24, 3600)`, `7d → (28, 21600)`,
   `30d → (30, 86400)`.
2. `end = now`, `start = end - num_buckets * bucket_seconds`.
3. `album_stats.get_history(album_id, start_ts=start, end_ts=end)`, following pagination to the end.
4. `_bucket_views` drops non-`view` events and counts each remaining event into bucket
   `(ts - start) // bucket_seconds`.
5. Return `[{start, views}, …]` with epoch-second bucket starts. The browser formats the labels in its own
   timezone.

### Past-week top albums request flow

`GET /api/dashboard/top-albums?window=7d` (admin only, and the default window; `app.py`:
`dashboard_top_albums`):

1. `end = now`, `start = end - 7 days`.
2. `album_stats.count_events_by_album(start, end)` queries each `DATE#` partition the range touches (8 at
   most), limited to the range by `sk`, and tallies events per album and type.
3. `albums.top_albums_by_views` ranks the albums by that view count and batch-fetches records from the top
   until it has 12 albums plus everything tied with the 12th (at most 1,000 ids). Ties go to the oldest
   album. Events left behind by deleted albums are skipped.
4. The response's `view_count` and `download_count` are the counts within the window.

The cost follows the number of events in the week, not the number of albums. If weekly traffic ever reaches
hundreds of thousands of events, this read gets slow, and per-day counters per album would be the next step.

### Write call sites

| Trigger | Endpoint | Writes |
|---|---|---|
| Public album page loads its data (`viewBeacon()` in `public_album.html`, fired once after the album JSON loads) | `POST /api/public/shares/{share_id}/view` | `albums.increment_view_count` + `album_stats.increment_view_count` |
| Public "Download all" once the zip is ready | `GET /api/public/shares/{share_id}/download` (only on the `ready` path, not on `202 pending`) | `albums.increment_download_count` + `album_stats.increment_download_count` |

Album pages opened from a collection go through the album's own share link, so they count as album views
like any other.

### Known gaps and quirks

- **The two writes aren't transactional.** If the second one fails, the running total and the event log
  can drift apart.
- **Reset is O(events for the album).** It reads every event for the album and deletes them in batches of
  25. That's fine for the intended once-per-album use, but it isn't something to run often on a busy album.
- **Deleting an album leaves its events behind.** `delete_album` removes shares, memberships and the album
  row but not its rows in the stats table, so they become orphans.
- **No bot or dedup filtering.** Every beacon counts.

---

## Photos: the big picture

Each photo shows **views** and **downloads** as running totals only. There's no history and no chart.

- **A photo view** is one display of that photo in the public single-photo viewer (`/a/{share_id}/{photo_id}`).
  That covers opening the viewer and moving to the photo with prev/next. Thumbnails on the album grid
  **don't** count as photo views.
- **A photo download** is one hit on the public per-photo download link. The count goes up when the endpoint
  is hit, just before the visitor is redirected to the file.

Where the numbers show up:

- **Album detail** (`album.html`): `N views · N dl` on each photo tile, with sort-by-views and
  sort-by-downloads options.
- **All Photos** (`all_photos.html` at `/all_photos`): the same line on each photo tile.
- **Dashboard** (`dashboard.html` at `/dashboard`): a "Hot Photos" grid under the albums, showing the 12 most
  viewed photos of all time with the date taken and views/downloads. Photos with zero views are left out.
  **Ties go to the oldest photo** (earliest `taken_at`).

A photo's counts belong to the **photo**, not to the photo in a given album. If one photo is in two
albums, views from both albums' share links add to the same numbers. So "Reset counts" on one album also
zeroes those photos' counts as seen from any other album.

Each album-photo pair also has its own counts, covering only the views and downloads made through that album.
They aren't shown anywhere. They exist so photos can be ranked against the others in their album, and so
views from Private albums can be left out (issue #71).

## Photos: how it works

### Running totals on the photo item

`view_count` and `download_count` attributes on the photo's row in the photos table, bumped with
`UpdateItem ADD … :one` (`database/photos.py`: `increment_photo_view_count`,
`increment_photo_download_count`). `reset_photo_counts` `SET`s both back to 0. It's called once per member
photo by the album reset endpoint (`POST /api/albums/{album_id}/reset-counts`), one `UpdateItem` per
photo.

The **`ByViewCount` GSI** on the photos table (partition `entity_type = "PHOTO"`, sort `view_count`) serves
Hot Photos (`GET /api/dashboard/top-photos` → `photos.list_most_viewed_photos`). It shares its query with the
albums list (`database/most_viewed.py`), including the tie handling and the 1,000-item cap. The index carries
only `taken_at` and `download_count` besides its keys, and every photo view or download also writes to it.

### Per-album counts on the membership row

Optional `view_count` and `download_count` attributes on the album-photo row in the memberships table, where
missing means zero (`database/memberships.py`: `increment_view_count`, `increment_download_count`). The write
only happens if the row still exists, so a view can't bring back a photo that was just removed from the album.
`reset_counts` zeroes the rows of one album that have counts, and leaves the same photos' rows in other albums
alone. Removing a photo from an album and adding it back starts its count for that album again from zero.

`backfill_photo_album_counts.py` fills in the history from before these counts existed, using the CloudWatch
log lines. It skips lines with `album_counted: true`, which the app has already counted, and sets
`counts_backfilled` on each row it writes, which makes it safe to run again. The app never reads that
attribute. A photo removed and re-added before the backfill runs gets its earlier history back.

There is **no photo-level event log**: nothing like `AlbumStatsTableV2` exists for photos, so there's no
way to ask "when" a photo was viewed, only "how many times since the last reset." The structured CloudWatch
log line (`public_photo_viewed`, with `share_id`, `album_id`, `photo_id`) is the only record with a
timestamp.

### Write call sites

| Trigger | Endpoint | Checks | Writes |
|---|---|---|---|
| Viewer shows a photo (`viewBeacon(pid)` in `public_photo.html`, called from `renderAt` on first load and every prev/next) | `POST /api/public/shares/{share_id}/photos/{photo_id}/view` | share exists; photo is a member of the share's album | `photos.increment_photo_view_count` + `memberships.increment_view_count` |
| Public per-photo download | `GET /api/public/shares/{share_id}/photos/{photo_id}/download` | share exists; membership; photo exists | `photos.increment_photo_download_count` + `memberships.increment_download_count`, then presigned-URL redirect |

Photo events **don't** add to the album's counts: a photo view isn't an album view, and a single-photo
download isn't an album download.

### Known gaps and quirks

- **No time dimension.** Photo stats can't be charted or windowed.
- **The counts shown are global per photo.** The per-album counts split them by album, but nothing splits them
  by share. The two writes aren't transactional, so they can drift apart.
- **Reset is O(photos in album)** as sequential `UpdateItem` calls, and it affects that photo everywhere
  it appears. The per-album counts are reset only for that album.
- **No dedup.** Bouncing between two photos with prev/next counts a view each time.

---

*Out of scope here:* collections keep their own `view_count` (incremented on every public collection data
fetch), and share records carry a `view_count` attribute initialized to 0.
