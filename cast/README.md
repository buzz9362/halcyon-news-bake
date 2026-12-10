# cast: podcast snapshots for the news apps' cast tabs

The news apps (lead: KPop Today, tab "K-Cast") list a fixed roster of topic podcasts. So the tab,
search and car browse nodes answer instantly, the app reads a pre-built JSON snapshot: every roster
show with its newest episodes (20 for the first 30 shows of a language list, 10 after that), one
file per app language. The audio itself streams from each
publisher's own host; nothing is rehosted.

Contract: `App Market Submission/_catalog_state/round_2026-12-09_cast/DESIGN.md`, sections 3.1 to 3.3,
and section 8 (owner rulings Dec 10: K-entertainment topic, explicit kept and marked, tiered counts).

## Files

| Path | What |
|---|---|
| `cast_snapshot.py` | the builder (fetch, parse, clean, gate, write or publish) |
| `rosters/<slug>.cast.json` | GENERATED copies of `source-roster/canonical/<slug>.cast.json`; do not edit here |
| `sync_rosters.py` | copies the canonical rosters in, refusing schema errors and contested-region entries |
| `killswitch.json` | per app: `enabled`, `minVersionCode` (play / playAaos / appning), `disabledShows` |
| `../tests/test_cast_snapshot.py` | unit tests (no network) |
| `../.github/workflows/cast.yml` | publishes every roster every 3 hours (see Schedule) |

## Run

```
python cast/sync_rosters.py                                   # after editing a canonical roster
python cast/cast_snapshot.py --roster cast/rosters/kpop-today.cast.json --out out/kpop-today
python cast/cast_snapshot.py --roster cast/rosters/kpop-today.cast.json --out out/kpop-today \
    --seed-dir "../App Market Submission/kpop-today-app/app/src/main/assets/cast"   # app seed
python cast/cast_snapshot.py --roster cast/rosters/kpop-today.cast.json --publish   # R2 (needs the R2_* env)
python cast/cast_snapshot.py --roster ... --episodes 20 --episodes-tail 10 --top 30     # the defaults
python cast/cast_snapshot.py --selftest
python -m pytest tests/test_cast_snapshot.py -q
```

Published layout (bucket `halcyon-news-tts`): `cast/<app>/manifest.json` (max-age 300) and
`cast/<app>/<lang>.<sha256[:12]>.json` (immutable), both gzip-encoded; `sha256` and `bytes` in the
manifest describe the uncompressed JSON. `cast/<app>/state.json` tracks feed failures, retired files
and the cover-art cache (`art`, below). With `--out`, `state.json` sits next to the local outputs.

What the builder guarantees per language file (the gate; a failing file is not written and the
previous one stays live, exit code 1):
- valid JSON, schema keys exactly as the contract, newest first; at most `--episodes` (20) per show
  for the first `--top` (30) shows of the file and `--episodes-tail` (10) after that;
- the file is at most 1,500,000 bytes uncompressed;
- no em dash, en dash or horizontal bar anywhere (the builder folds them: between words ", ",
  between digits "-", at either end removed);
- every feed, audio, art and link URL https (http audio is upgraded, unfixable rows dropped);
- explicit content is kept and marked: a channel flagged `itunes:explicit` gives the show
  `"explicit": true`, a flagged item gives that episode `"explicit": true`; the key is absent
  when false and, when present, must be JSON `true`. The flag is read from the feed on every run,
  never stored in the roster;
- ids unique, all in the roster, none disabled; at least 60 percent of the language's roster shows;
- at least one episode per show;
- no email, phone, @handle or link in any title or description; no non-Latin letters (see
  `allowScripts` below for the one exception). In titles and names (episode `t`, show `title`,
  `publisher`) a social handle keeps the name and loses the `@` ("ft. @artist" and "ft.@artist" become
  "ft. artist"); in descriptions handles, emails, phones and links are removed;
- zero hits from the OEM release gate's PII scan over the whole file, read as utf-8 and utf-16le. The
  patterns are vendored from `App Market Submission/_catalog_state/tools/pii_lib.py` and
  `gate_appning_aug17.py` (a test checks they stay identical when those files are present); the
  gate's owner-name needles are personal data, so they are carried as digests (`REL_NEEDLES`) and
  matched by prefix, length and sha256 (the needle "OneDrive" also hits product mentions). An
  episode row that still hits is dropped (a guid that hits becomes a stable `h:` hash instead), a show
  whose own fields hit is logged and dropped;
- at most 10 percent of the file's shows with an empty `artUrl` (see Cover art).
- each show carries `desc`: the channel description (description, else itunes:summary, else
  itunes:subtitle), cleaned the same way, at most 300 chars, `""` when missing or under 20 chars.
  A roster show may set its own `desc`, which wins over the feed.

When a removed email, link or handle ended a sentence ("Mail us at ..."), that sentence is dropped
too, unless the text would fall under 20 characters.

A show whose feed fails keeps its last published episodes for up to 14 days, then drops out until
the feed answers again. Data files that left the manifest are deleted 2 days later.

Roster fields beyond the contract: `tier` (1 K-pop, 2 mixed K-pop and K-drama, 3 K-drama and film,
4 archived), `dormant: true` for archived shows, `titleOriginal` (the non-Latin title of a
romanized show; never shipped). Each `langs` list is in relevance order; that order sets the
episode tier.
`appleId` (optional positive integer): the Apple Podcasts collectionId, matched by feed URL; never shipped.
`artUrlPublisher` (optional, https or empty): the publisher's original cover; a fallback, never shipped.
`artUrl` (optional, https or empty): a fallback cover. The shipped `artUrl` is resolved on every run
(see Cover art), so none of the three needs hand editing.
`allowScripts` (optional, top level, e.g. `["Devanagari"]` for Bollywood Today; `Devanagari` is the
only valid value): the cleaner keeps and the gate accepts that script's letters, marks, digits and
punctuation (U+0900 to U+097F, U+A8E0 to U+A8FF, U+1CD0 to U+1CFF) in episode `t`, episode `d` and
show `desc`. Show `title` and `publisher` stay Latin-only always (romanize, keep the original in
`titleOriginal`). Without the field the Latin-only rule is unchanged.

## Adding a show

1. Add the entry to `source-roster/canonical/<slug>.cast.json` with the mandatory fields only:
   `id`, `title`, `publisher`, `lang`, `feedUrl` (https), `tier`, `topicNote`, `verified`, `addedBy`,
   and put the id in each `langs` list where it belongs. Leave out `artUrl`, `artUrlPublisher` and
   `appleId` unless you already have them.
2. `python cast/sync_rosters.py`
3. Dry build: `python -I cast/cast_snapshot.py --roster cast/rosters/<slug>.cast.json --out <scratch>/<slug>`
   and read the `art <lang>:` lines and any `ART MISSING <id>`. Artwork resolves itself; the scheduled
   publish picks the show up on its next run.

## Cover art

Every run resolves each show's cover; the first candidate that passes the check is used:

1. Apple: one batched lookup per run (`itunes.apple.com/lookup`, 100 ids per call, 1.5 s apart,
   20 s timeout, 2 attempts) for every show with an `appleId`; `artworkUrl600` is normalized to
   `.../600x600bb.jpg`, so a changed Apple cover lands on the next run. A show without `appleId` is
   searched once by title in the US storefront and accepted only when Apple's `feedUrl` equals the
   roster feed (host lower-case, scheme, query and trailing slash ignored); the hit is kept in state,
   a miss is retried after 7 days (at most 30 searches per run). On 403, 429 or any failure Apple is
   skipped for the rest of the run and each show keeps its last known Apple cover.
2. The feed's own cover from this run's parse: `itunes:image href`, else `image/url` (http upgraded to https).
3. The roster's `artUrl`, then `artUrlPublisher`.
4. The cover the show had in the previously published file.

Check: a GET answered 200 (or 206) with `image/*` or octet-stream content and a non-empty body; for
mzstatic the `200x200bb.jpg` variant, elsewhere `Range: bytes=0-2047`. At most 6 checks run in
parallel. A verified URL is cached in `state.json` (`art.<showId>`: `url`, `verifiedAt`, `source`,
`appleId`, `appleSearchedAt`, plus `appleUrl` and `bad` for failed candidates) and re-checked after 6
to 7 days (spread by URL so the re-checks do not land in one run); a failed candidate is retried after
a day. A missing or corrupt state file only means everything is checked again.

Apple's generic grey placeholder never counts as a cover (Dec 10, hype-id `ngobrol-sinema`): an
mzstatic URL in the `Features` thumb family is refused as a candidate from any source (Apple, feed,
roster, carry, cache), and the mzstatic check reads the whole 200 px variant and refuses the pinned
placeholder image hashes (`ART_PLACEHOLDER_SHA256`). The next candidate is used instead.

A show is never dropped for its cover: with no verified candidate it ships `"artUrl": ""` and the
log says `ART MISSING <id>`. A language file fails the gate when more than 10 percent of its shows
have no cover (something systemic broke; the previous file stays live). One line per language:
`art <lang>: N shows, N with art (apple, feed, roster, carry), N missing, N verified this run`, and
one per app: `art requests: apple lookup N, apple search N, image checks N`. The run ends with
`ART MISSING total: N of M shows without a verified cover: <ids>` (in GitHub Actions also a
`::warning` annotation on the run page), or `art: all M shows have a verified cover`.

## Schedule

GitHub delivers schedule events best effort (Dec 9 to 10: none for 10 hours), so `cast.yml` keeps
itself going: a run publishes every roster, sleeps to the next 180-minute mark, publishes again, and
after `loop_minutes` (330) dispatches the next run of itself (the re-arm step, also after a failed
pass). The cron `37 */3 * * *` stays as a second path; while a run is live a schedule event waits as
a pending run and is cancelled by the re-arm dispatch, so cancelled runs in the list are expected.
`gh workflow run cast.yml -f loop_minutes=0` publishes once now and re-arms. To stop the chain,
cancel the running run (or dispatch with `-f rearm=false` and let the pending one finish).

## Takedown (a publisher asks, or a show turns explicit or off topic)

1. Add the show id to `disabledShows` for the app in `cast/killswitch.json`, commit, and run the
   workflow (`gh workflow run cast.yml`). The new manifest lists the id, the apps hide the show at
   their next manifest read, and the rebuilt data files no longer contain it.
2. Remove the show from the canonical roster (`source-roster/canonical/<slug>.cast.json`, both from
   `shows` and every `langs` list), run `python cast/sync_rosters.py`, rebuild the app seed with
   `--seed-dir` at the next release, then drop the id from `disabledShows`.

To hide the whole feature: set `enabled` to false (or raise `minVersionCode` for a flavor) and run
the workflow.
