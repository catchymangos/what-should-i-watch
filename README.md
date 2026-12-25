# what should i watch?

A watch tracker and suggestion engine tuned for lesser-known detective, procedural and mystery shows.

- **Tonight**: rows that each have their own reason, such as the show you just finished, a writer you follow, stories done in six episodes, or a micro-genre you love. A show sits in one row at a time, and the rows change daily. "New and on the way" holds shows that just started, start soon or have been announced, picked by premise and makers because nobody has rated them yet. It disappears when nothing fits.
- **Browse**: a wall of posters, every unseen show in the genre, reshuffled daily.
- **Tracker**: what's in progress, how far along you are, and your whole library.
- **Taste**: your detective fingerprint across six micro-genre axes, learned from how far you got into each show.

## How it runs

`sync/sync.py` runs nightly in GitHub Actions. It pulls history from PMDB, metadata and credits from TMDB, and ratings from IMDb's public dataset, then writes `site/data.json`. It also saves audience reviews to `site/reviews.json`, from TMDB and, when a `TRAKT_CLIENT_ID` repo secret exists, from Trakt (comments marked as spoilers are left out). Critics' verdicts are one or two quoted lines, with credit and a link, from [The Killing Times](https://thekillingtimestv.wordpress.com/), read through WordPress.com's public API. The static page in `site/` reads that file. API keys live only in repo secrets.

| File | What it is |
| --- | --- |
| `data/traits.json` | Hand-checked micro-genre traits for anchor shows. Edit these to correct the engine. |
| `data/curated.json` | Lesser-known shows matched by hand to ones already finished, each with a one-line reason. These lead Tonight. |
| `data/seed_pool.json` | Hand-picked candidates with loglines and reasons. |
| `data/canon.json` | Well-known shows held back unless "Include well-known" is on. |
| `data/also_seen.json` | Shows watched before PMDB tracking, never suggested. |

Rating data courtesy of IMDb (https://www.imdb.com), used under its non-commercial dataset terms. This product uses the TMDB API but is not endorsed or certified by TMDB. It uses Trakt but is not endorsed or certified by Trakt.
