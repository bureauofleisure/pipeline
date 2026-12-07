# Bureau of Leisure pipeline

An Instagram index of beautifully designed places, run almost entirely by machines. One person approves.

## The loop, every week
1. **Sunday 2:17am NY, GitHub Actions: `Check sources`.** (Sunday since 2026-12-01: GitHub started the Monday crons 12 to 13 hours late.) Pings all 98 sources, writes `discovery/feed_report.json`.
2. **Sunday 3:23am NY, GitHub Actions: `Harvest sources`.** Often starts hours late; the review dispatches one if none is recent. Pulls every feed, keeps hospitality items, fetches each article,
   extracts the article's own photos (largest versions), credits and render warnings. Writes `discovery/harvest/<date>.json`.
3. **Monday 9:10am NY, Claude scheduled task: `Bureau of Leisure weekly review`.** Reads `discovery/LENS.md`, scores the
   harvest, shortlists, re-harvests the shortlist (full galleries + credits), writes `discovery/picks/<week>.json` with the
   cards, runs `discovery/make_batch.py`, pushes `batches/<week>.json`, waits for the build, emails Lewie the result.
4. **On push, GitHub Actions: `Build posts`.** Fetches photos, quality gate (no enlarging, min 1080x1350 after crop, sharpness,
   blockiness), near-duplicate drop, Grade v1.0, set matching, carousel v2 layout, publishes slides + `manifest.json` to the
   `gh-pages` branch. Prunes posts older than 120 days.
5. **Every 6 hours, Apps Script `importBatch`.** Reads the manifest, adds new posts to the Posts tab as DRAFT with every column
   filled, refreshes DRAFT rows if a rebuild changed them, lists benched posts in Candidates, emails when new rows arrive.
6. **Lewie** opens the review page (Apps Script web app: slides, caption, Approve / Edits / Kill). That is the only
   human step. Edits go back through the daily edits job and return as DRAFT marked "Edited".
7. **Daily 7am, Apps Script `dailyCheck`.** Gives approved rows the next free slot, alerts if the queue is thin or stalled.
8. **Hourly, Apps Script `publishDue`.** Posts the next approved carousel through the Instagram API. Weekly token refresh.

## Sourcing without outreach
- `discovery/grow_sources.py` turns every photographer and studio credited in the harvest into a verified tier-1 source
  (portfolio domain found, name confirmed on the page, parked domains rejected). Unresolved names wait in `roster.json`.
- `harvest.py` crawls those portfolio sites weekly (new project pages only) and rewrites thumbnails to each platform's
  largest rendition (Squarespace 2500w, WordPress originals, Wix 2500, Format 2500).
- `discovery/watch.py` keeps a watch list of posts benched for photo reasons and re-checks their venue, studio and
  photographer pages every Monday. READY means four or more full-size candidates appeared.
- `discovery/archive_search.py` pulls public-domain archive photographs from professional Library of Congress
  collections only (Gottscho-Schleisner, Carol M. Highsmith, HABS) for the places in `archive_targets.json`.
  Wikimedia Commons and open Flickr were dropped 2026-10-21: phone snapshots, every post from them was killed.

## The originals archive
Every photograph that passes the gate is stored untouched, at source resolution, in an S3-compatible bucket
(`build/archive.py`; Cloudflare R2 recommended). Layout: `originals/<index>/<index>-<nn>.<ext>` plus a sidecar
`<index>.json` (place, source, credit, licence, per-photo size, sha1, used as slide or not) and a running
`originals/index.jsonl`. The 4:5 slides are derivatives; books, PDFs and prints are made from the originals.
Exception (Lewie, 2026-11-02): Library of Congress master TIFFs (20 to 90 MB) are stored as full-resolution JPEG at
quality 95; the untouched master stays at its loc.gov address, recorded as the photo's source.
Secrets: ARCHIVE_ENDPOINT, ARCHIVE_BUCKET, ARCHIVE_KEY_ID, ARCHIVE_SECRET. Without them the build records
`archive: not configured` on each post. The sheet writes `discovery/statuses.json` back (publisher `syncStatuses`,
needs Script Property GH_TOKEN); the monthly janitor removes originals of posts KILLED more than 60 days ago.
Budget: roughly 300 MB a week at 8 posts, 15 GB a year, about $0.25 a month on R2 after the free 10 GB.

## Where things live
- `discovery/sources.json` the source list (tiers, categories, feeds). `disabled: true` keeps a dead one on record.
- `discovery/LENS.md` the rulebook the weekly review applies.
- `discovery/harvest.py`, `check_feeds.py`, `probe.py` the Actions scripts.
- `discovery/picks/` what the review chose and why. `batches/` what the build consumes.
- `build/` the build, carousel layout, word bank, BRING bank, the public link page (`site/`).
- `grade/` Grade v1.0, locked.
- `brand/` the profile seal (`avatar.py`).
- `publisher.gs` the Apps Script bound to the Google Sheet (loaded hourly from main by `apps_script/Loader.gs`).
- `.github/save.sh` how every workflow commits: rebase, replay its own files over main on a conflict, exit 1 if the push never lands.
- `discovery/health.py` and `discovery/health/<job>.json` what each job produced on its last run, with any problems in plain words.

## Knowing it works (2026-11-09)
A green run is not proof of output. Three things make a failure visible:
- Each job writes a health record; the harvest run goes red after saving when its output is too thin to use
  (few items, feeds unreadable, article text or galleries not coming through for a source).
- The build prints each download as it happens, limits every file's total time, stops starting downloads after
  18 minutes, publishes what it has and runs itself again for the rest (`pending` in the manifest; red after three runs).
- The publisher emails a heartbeat every morning at 7 New York: expected against actual for every job, the
  launch bank or queue, and drafts waiting for review. No email by 8 means the publisher itself has stopped.

## Launch and cadence (2026-11-09)
- Script Property `LAUNCH_BANK` (default 30): QUIET or LIVE does not start until that many posts are approved
  or held from a dry run. 0 launches regardless.
- Script Property `POST_DAYS` (default `0,1,3,5`: Sunday, Monday, Wednesday, Friday): the days that carry a
  post once publishing is on. `ALL` is daily. Dry runs are always daily.
- Script Property `HEARTBEAT` = `PROBLEMS` sends the morning email only when something needs a look.

## Settings that must be true
- GitHub Pages: source branch `gh-pages`, folder `/ (root)`.
- Apps Script: timezone America/New_York; Script Properties IG_USER_ID, IG_TOKEN, GRAPH_HOST, optional POST_HOUR, ALERT_EMAIL, MANIFEST_URL.
- Instagram: professional account, app with instagram_business_basic + instagram_business_content_publish.
