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
| `../.github/workflows/cast.yml` | publishes every roster every 3 hours |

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
manifest describe the uncompressed JSON. `cast/<app>/state.json` tracks feed failures and retired files.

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
  `allowScripts` below for the one exception).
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
`appleId` (positive integer): the Apple Podcasts collectionId, matched by feed URL; never shipped.
`artUrlPublisher` (https or empty): the publisher's original cover, kept for reference; never shipped.
`artUrl` is the Apple artwork (`.../600x600bb.jpg`, the app requests 200, 400 or 600 px) when `appleId` is set, else the publisher cover.
`allowScripts` (optional, top level, e.g. `["Devanagari"]` for Bollywood Today; `Devanagari` is the
only valid value): the cleaner keeps and the gate accepts that script's letters, marks, digits and
punctuation (U+0900 to U+097F, U+A8E0 to U+A8FF, U+1CD0 to U+1CFF) in episode `t`, episode `d` and
show `desc`. Show `title` and `publisher` stay Latin-only always (romanize, keep the original in
`titleOriginal`). Without the field the Latin-only rule is unchanged.

## Takedown (a publisher asks, or a show turns explicit or off topic)

1. Add the show id to `disabledShows` for the app in `cast/killswitch.json`, commit, and run the
   workflow (`gh workflow run cast.yml`). The new manifest lists the id, the apps hide the show at
   their next manifest read, and the rebuilt data files no longer contain it.
2. Remove the show from the canonical roster (`source-roster/canonical/<slug>.cast.json`, both from
   `shows` and every `langs` list), run `python cast/sync_rosters.py`, rebuild the app seed with
   `--seed-dir` at the next release, then drop the id from `disabledShows`.

To hide the whole feature: set `enabled` to false (or raise `minVersionCode` for a flavor) and run
the workflow.
