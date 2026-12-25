# Architecture review and refactor plan

A review of the whole codebase at `a67b879` (2026-12-25), looking for anti-patterns, weak security and bad
code. It is judged against the target scale of 10k albums / 500k photos and the planned multi-tenancy
([MULTITENANT.md](MULTITENANT.md)), not today's footprint. Nothing here has been changed yet.

**How sure each finding is:**

- **Reproduced**: triggered by running the app locally with AWS mocked
- **By reading**: follows from the code, not executed
- Nothing was checked against the deployed site or the AWS account. If settings were changed by hand in the
  console (backups, for example), this document doesn't know about it.

## Verdict

The foundations are good. The `database/` layer is a real boundary, sign-in is sensibly built, and there is no
sign of injection or cross-site scripting. No finding lets a stranger sign in or read private albums.

The problems fall into three groups:

1. **Data safety.** Every table is set to be deleted with the stack, with no backups configured.
2. **The share-zip lifecycle.** It has several correctness bugs, one of which keeps deleted photos downloadable.
3. **`app.py` is a 2,367-line file doing five jobs.** That is why bugs like the zip one happen: rules such as
   "membership changed, so mark zips stale" live in individual route handlers, and one handler forgot.

Recommendation: fix groups 1 and 2 now as small PRs, then split `app.py` before starting multi-tenancy. Don't
rewrite anything.

## Findings at a glance

| # | Finding | Area | Priority | Effort | Confidence |
|---|---|---|---|---|---|
| 1 | Production tables have no backups and are deleted with the stack | Data | **P0** | S | By reading |
| 2 | Permanently deleted photos stay in album zips | Privacy | **P0** | S | Reproduced |
| 3 | A zip build that dies leaves the share "pending" forever | Bug | **P1** | M | By reading |
| 4 | Photos added during a zip build are left out of the zip | Bug | **P1** | M | By reading |
| 5 | A repeated S3 event resets a photo's counts to zero | Bug | **P1** | S | By reading |
| 6 | Uploads that process slowly are silently left out of the album | Bug | **P1** | S | By reading |
| 7 | Site is served over plain HTTP; no security headers | Security | **P1** | S | HTTP by reading, headers reproduced |
| 8 | Lambda may invoke any function in the account | Security | **P1** | S | By reading |
| 9 | Staging and production share one session-signing secret | Security | **P1** | S | By reading |
| 10 | No rate limiting on sign-in or public endpoints | Security | **P1** | M | By reading |
| 11 | Magic links: non-atomic redemption, tokens stored raw and logged | Security | P2 | S | Partly reproduced |
| 12 | Sessions can't be revoked | Security | P2 | M | By reading |
| 13 | API docs and schema are public | Security | P2 | S | Reproduced |
| 14 | Shares are found by scanning the whole table | Scale | **P1** | M | By reading |
| 15 | Lists stop at 100 albums / 200 photos with no next page | Scale | **P1** | M | By reading |
| 16 | A public GET creates shares and starts zip builds | Design | P2 | S | By reading |
| 17 | `app.py` mixes routing, business rules, AWS calls and rendering | Design | **P1** | L | By reading |
| 18 | Updates can recreate deleted records | Bug | P2 | S | By reading |
| 19 | Unhandled inputs return 500 | Bug | P2 | S | Partly reproduced |
| 20 | Duplicated CSS and JS across 14 HTML files | Code | P2 | M | By reading |
| 21 | No CI; most endpoints and all of `derivatives.py` untested | Process | **P1** | M | By reading |
| 22 | Dependencies, dead code and stale docs | Code | P3 | S | By reading |

Effort: **S** is one small PR, **M** is one substantial PR, **L** is several PRs.

---

## 1. Data safety

### #1: Production tables have no backups and are deleted with the stack (P0)

All eight tables in `photo_management_stack.py` use `RemovalPolicy.DESTROY`. None enables point-in-time
recovery or deletion protection. `CLAUDE.md` describes `DESTROY` as the convention for *dev* resources, but the
same stack class now builds production.

The S3 bucket is retained, so a bad `cdk destroy`, a changed logical ID or a buggy script would leave the
originals but lose every album, title, membership, count and **share link**. Links already sent out could not be
restored.

**Do:**

- Enable point-in-time recovery and deletion protection on every production table except `LoginTokensTable`.
- Use `RemovalPolicy.RETAIN` in production. Pass it as a stack parameter so staging keeps `DESTROY`.
- Check `cdk diff` shows in-place updates only. No logical ID may change.

`README.md` documents the current teardown behaviour and needs updating with it.

---

## 2. Correctness bugs

### #2: Permanently deleted photos stay in album zips (P0)

`remove_photos_from_album` (`app.py:825`) marks the album's zips stale. `delete_photos` (`app.py:2187`) removes
the same memberships but doesn't. The old zip still counts as ready, so visitors keep downloading the deleted
photo until something else changes the album or the zip expires (180 days).

Two related gaps in the same function:

- Derivatives may stay cached at CloudFront after deletion, for about a day by default.
- The docstring says "Unrecoverable", but the bucket is versioned, so originals survive for 30 days. That's a
  useful safety net; the docstring should say so.

**Do:** call `shares.mark_album_zips_stale` for every affected album, with a regression test. Then invalidate
`/d/{photo_id}/*` on delete. Finding #17 is the structural fix.

### #3: A zip build that dies leaves the share "pending" forever (P1)

`download_public_album` (`app.py:1915`) returns "pending" whenever `zip_status == "pending"`. Only the build
itself moves a share out of that state, and it records failure only if Python raises. A timeout (5 minutes), an
out-of-memory kill or a failed invoke leaves the share pending with no way out through the app: visitors poll
for 10 minutes, get an error, and the next visit does the same.

The biggest albums are the most exposed. The zip is built on local disk, capped at 4 GB, inside the 5 minutes.

A smaller variant: an empty album uploads no zip but is marked ready, so each download call starts another build
(reproduced). The page hides the button for empty albums, so only direct API calls reach this.

**Do:** store `zip_started_at` and treat a pending build older than the timeout as failed. Claim a build with a
conditional write so only one runs. Return a clear error for empty albums. Later, stream the zip to S3 with a
multipart upload to remove the disk limit.

### #4: Photos added during a zip build are left out (P1)

`mark_album_zips_stale` (`database/shares.py:138`) skips pending shares, on the reasoning that they will build
against current membership. That isn't true for a build that has already read the photo list. It finishes, calls
`mark_zip_ready`, and an incomplete zip is served as current. Creating a share and then adding photos straight
away is enough to hit it.

**Do:** keep a `content_version` number on the album, incremented on membership changes. Record the version a
zip was built from, and treat the zip as current only if the two match. This replaces the stale flag and fixes
#2 and #4 by design.

### #5: A repeated S3 event resets a photo's counts (P1)

`derivatives.py` finishes with an unconditional `put_item` that sets `view_count` and `download_count` to 0. S3
delivers events *at least* once, so a duplicate, or a manual re-run, wipes the photo's counts and changes
`uploaded_at`.

There is also no failure destination. If processing fails after Lambda's retries, the original sits in S3 with
no record and nothing reports it.

**Do:** use `update_item` with `if_not_exists` for the counts and `uploaded_at`. Add an SQS failure destination
with an alarm.

### #6: Slow uploads are silently left out of the album (P1)

`waitForProcessing` in `uploads.js` gives up after 60 seconds and returns whatever has finished. `uploadFiles`
adds only those to the album and reports success. The rest reach the library but not the album, and the user
isn't told.

Batches over 1,000 new photos fare worse: `/api/photos/exists` rejects more than 1,000 ids, the error is
swallowed, and *nothing* gets added. All files are also hashed at once, holding every one in memory.

**Do:** report the shortfall and offer a retry, poll in chunks, and hash through the existing `runPool`.
Longer term, store the target album with the upload and let the derivatives Lambda add the membership.

### #18: Updates can recreate deleted records (P2)

DynamoDB's `update_item` creates the item if it's missing. No setter or counter in `database/` guards against
that, so a view arriving as an album or photo is deleted can leave a ghost record holding only a count. The
handlers' "get, then update" check leaves the same gap.

**Do:** add `ConditionExpression="attribute_exists(...)"` to updates and turn the failure into a 404. This also
saves a read per request.

### #19: Unhandled inputs return 500 (P2)

- Three public album endpoints return 500 when given a *collection* share id, because they read
  `share["album_id"]` without checking the type (reproduced): the zip download, photo view and photo download.
- Duplicate ids in a request reach DynamoDB batch calls, which reject duplicates. This affects adding photos to
  an album and `/api/photos/exists`. The duplicates do reach the call (reproduced); the rejection is documented
  DynamoDB behaviour.
- Adding an album to a collection it's already in overwrites the row, losing its `share_id` and `created_at`
  and possibly flipping its visibility.

**Do:** resolve album shares in one shared dependency, as `_resolve_collection_share` already does for
collections. De-duplicate ids at the edge. Make adding to a collection skip existing rows.

---

## 3. Security

### What's already right

- Magic-link tokens are random, expire in 15 minutes and are checked against the allowlist again on use.
- Session cookies are signed, `HttpOnly`, `Secure` and `SameSite=Lax`. The allowlist is checked on every request.
- The sign-in page shows the same page whether or not an email is an admin, though only admin addresses wait on
  an email being sent, so response time can differ.
- The bucket blocks public access and downloads use short-lived presigned URLs.
- Page titles are escaped on the server, and the pages build content with `textContent`. Every `innerHTML` use
  is a constant or an empty string.
- The secret lives in SSM. A pattern search found no credentials in the current tree. Git history wasn't fully
  scanned.

### #7: Plain HTTP and missing security headers (P1)

The default CloudFront behaviour doesn't set `viewer_protocol_policy`, and CDK's default is `ALLOW_ALL`. Only
`/d/*` redirects to HTTPS. Sign-in and public pages can therefore load over plain HTTP, where a network
attacker could alter them.

The app sends no `Strict-Transport-Security`, `Content-Security-Policy`, `X-Content-Type-Options`,
`Referrer-Policy` or framing protection.

**Do:** set `REDIRECT_TO_HTTPS` and attach a CloudFront `ResponseHeadersPolicy`. Start the content policy in
report-only mode, since the pages use inline scripts until #20 is done.

### #8: Lambda permissions are too broad (P1)

The web function may call `lambda:InvokeFunction` on `function:*`, which is every function in the account,
including the sibling apps. It only invokes itself. `ses:SendEmail` is likewise allowed for every identity.

**Do:** limit the invoke permission to this stack's function. Granting a function permission on its own ARN can
create a circular dependency in CDK, so use a separate `iam.Policy` or an explicit function name. The planned
background-job Lambda removes the self-invoke entirely. Limit SES to the domain identity.

### #9: Staging and production share a signing secret (P1)

[STAGING.md](STAGING.md) accepts this because browsers don't send one host's cookie to the other. That's true,
but the signature is what production trusts. A cookie issued by staging is valid in production if replayed, and
anything that leaks staging's secret compromises production. It also conflicts with that document's own goal
that staging can never affect production.

**Do:** give each stage its own SSM parameter. Everyone on the changed stage signs in again once.

### #10: No rate limiting (P1)

There is no API throttle, WAF rule or concurrency limit in the stack. Sign-in requests for an admin address each
send an email. The public view and download endpoints write to DynamoDB on every call, so counts can be inflated
and costs run up. View counts drive the dashboard, so they are only as good as this.

**Do:** set stage-level API Gateway throttling first, since it's free. Add a per-address cooldown on sign-in
emails in the tokens table. Consider a WAF rate rule only if abuse appears, because it has a monthly cost. Add
an AWS Budgets alert either way.

### #11: Magic-link handling (P2)

- **Redemption isn't atomic.** `consume_token` (`database/tokens.py:35`) reads, then deletes, so two
  simultaneous requests can both succeed (reproduced). Use one conditional delete with
  `ReturnValues="ALL_OLD"`.
- **Tokens are stored as is.** Store a SHA-256 hash instead, so read access to the table isn't enough to sign in.
- **Tokens reach the logs.** The request logger (`app.py:196`) records full query strings, including
  `/login/verify?token=...`. The token is normally used up by then, so the risk is low, but redact it. Sign-in
  attempts also log the raw email address.

### #12: Sessions can't be revoked (P2)

`/logout` clears the browser's cookie, but a copied cookie works for the full 30 days. The only remedies are
rotating the secret for everyone or editing the allowlist and redeploying.

**Do:** put a per-user session version in the cookie. This fits naturally into the Users table multi-tenancy
needs, so build it there instead of separately.

### #13: API docs are public (P2)

`FastAPI()` is created with defaults, so `/docs`, `/redoc` and `/openapi.json` need no sign-in and list every
admin endpoint. The endpoints are still protected and the source is public, so this is tidiness more than
exposure.

**Do:** pass `docs_url=None, redoc_url=None, openapi_url=None` in deployed stages.

### Smaller points

- **Admin emails are hardcoded** in the stack and README of a public repo. Move them to SSM.
- **Derivative images are public** to anyone with the photo id. The random ids make them unguessable, but
  removing a photo from an album doesn't revoke its image URL. That is reasonable for this app; it should be a
  recorded decision, and it matters more with several tenants.
- **Share links can't be turned off** short of deleting the album. [FEATURES.md](FEATURES.md) already specs a
  fix. It is worth prioritising as a privacy control.

---

## 4. Architecture and scale

### #17: `app.py` does too much (P1)

One file holds 55 routes, request models, authentication, business rules, S3/SES/Lambda calls, HTML rendering
and the background job. The symptoms:

- **Rules are enforced by memory.** "Membership changed" should always mean stale zips and a valid cover. Each
  handler re-implements it, which is how #2 happened.
- **Long handlers.** `add_photos_to_album` runs for about 130 lines, covering validation, subject routing,
  writes, zip state and covers.
- **Leaking storage details.** `database/collection_albums.py` says it owns the `COLLECTION#`/`ALBUM#` key
  format, yet `app.py` parses those keys in 10 places. That would also make the
  [Postgres migration](POSTGRES.md) harder.
- **Copy-paste.** Album serialisation, title validation, "get album or 404", presigned downloads and two nearly
  identical social-preview renderers.

**Target layout:**

```
app.py              app creation, middleware, router registration, Lambda handler
auth.py             sessions, require_admin, sign-in routes
routes/             albums, collections, photos, dashboard, public (HTTP only)
services/           library (membership rules), shares, zips, uploads (business rules)
storage/            s3, email
database/           unchanged, but returns plain ids instead of raw keys
templates/ static/  HTML, CSS, JS
```

The rule that matters: **only `services/` may change membership.** Zip invalidation and cover choice then
happen in one place.

This is also the cheapest preparation for multi-tenancy. That plan needs an ownership check on almost every
endpoint, which is far safer as one shared `get_owned_album` dependency than as edits to 55 handlers.

### #14: Shares are found by scanning the whole table (P1)

`scan_album_shares` (`database/shares.py:26`) reads every share to find one album's. It runs whenever photos are
added or removed, whenever an album's shares are listed, and when a collection album has no share yet. Its
docstring says the filter runs client-side. It runs in DynamoDB, but the full table is still read and billed.

**Do:** add a `ByAlbum` index (`album_id`, `created_at`). [MULTITENANT.md](MULTITENANT.md) already suggests it;
do it sooner. Existing items already have both attributes, so no data migration is needed. Handle the period
while the index builds, as `IndexNotReady` does today.

### #15: Lists have no next page (P1)

`/api/albums` returns the newest 100, `/api/collections` 100 and `/api/photos` 200. All return
`"cursor": None`. The album page filters only what it was sent, so **from album 101 onward, older albums vanish
from the list and its search**. The repo's notes put the count at 73, so this is close.

**Do:** return a real cursor from `LastEvaluatedKey` and load more on scroll. Search then needs a server-side
answer, because `title_lower` is stored but not indexed. At 10k albums, a cached list of titles is enough.

`list_collections` (`app.py:1200`) also queries each collection's members up to twice, plus its albums, one
after another. Store `album_count` and the resolved cover on the collection, or fetch the members once.

### #16: A public GET has side effects (P2)

`GET /api/public/collections/{share_id}` increments the view count, and for any listed album without a share it
creates one, scans the shares table and starts a zip build. Anonymous reads shouldn't create records or start
jobs, and crawlers can inflate the count.

**Do:** create the share when an album becomes listed; `set_album_visibility` already does, but
`add_albums_to_collection` doesn't. Count views with a POST, as albums do. **Existing public URLs must keep
working**, so backfill any missing shares first.

### Things that look wrong but are fine for now

- **Blocking `boto3` calls inside `async` functions.** This is deliberate, documented, and harmless while each
  Lambda instance handles one request at a time. The `asyncio.gather` in `presign_uploads` gives no parallelism,
  though, so a big batch runs one lookup at a time. Move the note that is copied into eight modules to
  `database/__init__.py`.
- **One Lambda for web and background jobs.** The split is already planned. Zip problems (#3) are the best reason
  to schedule it, since builds need different memory, disk and timeout settings.
- **Constant index partitions** (`entity_type = "ALBUM"`). Fine at the target scale, and multi-tenancy replaces
  them.
- **DynamoDB instead of Postgres.** Nothing here requires moving. The bugs above would survive a migration.

---

## 5. Code quality and process

### #21: No CI and thin coverage (P1)

All 151 tests pass, in under 5 seconds, but nothing runs them automatically. They cover `database/`, the
dashboard and page serving. There are no tests for sign-in, uploads, deletion, sharing, zips, collections or
`derivatives.py`, which are the areas where this review found bugs. The database tests mock `boto3` by hand, so
they can't catch DynamoDB rejecting a request (#19).

**Do:** add a GitHub Actions workflow running `pytest`, `ruff` and `cdk synth` on each PR. Use `moto` for new
service tests. Add tests to each area **before** refactoring it.

### #20: Duplicated front end (P2)

The 14 pages total about 217 KB, each with its own inline CSS and JS. The colour variables are repeated in 11
files, and `album.html` alone is 2,163 lines. The photo viewers in `photo.html` and `public_photo.html` are near
copies.

**Do:** extract one stylesheet and a few plain JS modules (cards, viewer, API helper), served with long cache
times and hashed names. No framework or build step is needed. This also makes a strict content policy possible.

### #22: Housekeeping (P3)

- **Dependencies:** `aws-cdk-lib` and `constructs` are installed into the web Lambda image. `qrcode` and
  `Pillow` are listed for it but unused. `pydantic` and `botocore` aren't pinned, and
  `typing-extensions` is imported at runtime but listed only in the dev requirements. Split
  runtime from CDK requirements and use a lock file.
- **Dead configuration:** `binary_media_types=["*/*"]` was added for a PDF feature that is no longer in the code.
  Confirm nothing else needs it before removing it.
- **Public file whitelist:** each new page must be added to the `Dockerfile` by hand. A test guards this; a
  `templates/` folder removes the problem.
- **Stale docs:** `CLAUDE.md` says "design phase — no code yet" and Python 3.12, but the images use 3.13.
  `README.md` says zips are built synchronously, expire after 30 days (it's 180), and lists a public photo JSON
  route that doesn't exist.

---

## Suggested order

Each step is its own PR. Steps marked † change tables, indexes or stored attributes and need approval under the repo's own rules.

**Now: small and high value**

1. Table backups, deletion protection and retention (#1) †
2. Mark zips stale on photo deletion, with a test (#2)
3. CI running the existing tests (#21)
4. Edge and permission hardening: HTTPS redirect, headers, throttling, narrower IAM, docs off (#7, #8, #10, #13)
5. Separate signing secret per stage (#9)
6. Safe derivatives writes and a failure queue (#5)

**Next: before the library passes 100 albums**

7. Pagination and search (#15)
8. `ByAlbum` index on shares (#14) †
9. Upload shortfall reporting (#6)
10. Zip lifecycle: build claims, timeouts and content versions (#3, #4) †
11. Magic-link fixes, guarded updates and input handling (#11, #18, #19)

**Then: before multi-tenancy**

12. Split `app.py` one router at a time, with tests first and no behaviour changes in the same PR (#17)
13. Remove side effects from the public collection GET (#16)
14. Shared front-end assets and a strict content policy (#20)
15. Session revocation, as part of the Users table (#12)

Housekeeping (#22) can go in with whichever PR touches the file.

**Constraints throughout:** existing `/a/...` and `/c/...` links keep resolving to the same content, no CDK
logical ID changes on a table holding data, and staging gets each infrastructure change first.
