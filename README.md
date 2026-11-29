# what should i watch?

A watch tracker and suggestion engine tuned for lesser-known detective, procedural and mystery shows.

- **Tonight**: three picks for the kind of case you're craving (cold case, Nordic noir, partner duo…), each tied to a show you've watched by a shared writer, actor or story thread.
- **Tracker**: what's in progress, how far along you are, and your whole library.
- **Taste**: your detective fingerprint across six micro-genre axes, learned from how far you got into each show.

## How it runs

`sync/sync.py` runs nightly in GitHub Actions. It pulls history from PMDB, metadata and credits from TMDB, and ratings from IMDb's public dataset, then writes `site/data.json`. The static page in `site/` reads that file. API keys live only in repo secrets.

| File | What it is |
| --- | --- |
| `data/traits.json` | Hand-checked micro-genre traits for anchor shows. Edit these to correct the engine. |
| `data/seed_pool.json` | Hand-picked candidates with loglines and reasons. |
| `data/canon.json` | Well-known shows held back unless "Include well-known" is on. |
| `data/also_seen.json` | Shows watched before PMDB tracking, never suggested. |

Rating data courtesy of IMDb (https://www.imdb.com), used under its non-commercial dataset terms. This product uses the TMDB API but is not endorsed or certified by TMDB.
