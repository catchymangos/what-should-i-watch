#!/usr/bin/env python3
"""Nightly sync: PMDB history + TMDB metadata + IMDb ratings -> site/data.json.

Env: PMDB_API_KEY (required), TMDB_API_KEY (optional; without it, TV metadata
comes from TVmaze and the candidate pool does not grow).

Inputs in data/:
  traits.json      hand-checked micro-genre traits, keyed "tv:<tmdb_id>" / "movie:<tmdb_id>"
  seed_pool.json   hand-picked candidate shows (from v1/v2), with loglines and anchors
  curated.json     hand-picked shows matched to ones Sameer finished, keyed like traits.json:
                   like (the finished show), subs, why (one line), tier (1 = closest match)
  detectives.json  detectives and franchises: who wrote the books, and which shows belong together
  standalone.json  long series where each story ends in its own episode (or two), so one can be watched alone
  procedural.json  corrections to the "strict procedural" guess: shows that are ("yes") or aren't ("no")
  canon.json       well-known titles held back unless "Include well-known" is on
  cache.json       metadata cache (committed so nightly runs stay fast)
Output: site/data.json, site/reviews.json (audience reviews, loaded when a show is opened)
"""
import csv, gzip, html, io, json, os, re, sys, time, unicodedata, urllib.error, urllib.parse, urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
D = lambda *p: os.path.join(ROOT, "data", *p)
PMDB = "https://publicmetadb.com/api/external"
PMDB_KEY = os.environ.get("PMDB_API_KEY", "")
TMDB_KEY = os.environ.get("TMDB_API_KEY", "")
UA = {"User-Agent": "what-should-i-watch-sync/1.0 (+github.com/catchymangos/what-should-i-watch)"}
REGION = "CA"
CRIME, MYSTERY = 80, 9648
FRESH_BACK, FRESH_AHEAD, FRESH_MAX = 60, 90, 12   # days since / until a premiere to count as new, and how many to send
# animation, kids, sci-fi & fantasy, reality, documentary, soap, talk, news; and film sci-fi/fantasy/family/animation
OFF_GENRES = {16, 10762, 10765, 10764, 99, 10766, 10767, 10763, 878, 14, 10751}
MAKER_JOBS = {"Writer", "Screenplay", "Teleplay", "Story", "Novel", "Creator", "Showrunner", "Director", "Characters"}
DETECTIVE_RX = re.compile(r"detective|police|investigat|murder|inspector|killer|cold case|missing|disappear|crime|forensic|"
                          r"whodunit|mystery|homicide|sergeant|\bdci\b|\bdi\b|sleuth|corrupt|killing", re.I)
# a new show has no track record, so its premise must have a death, a disappearance or a killer in it,
# and none of the things that share the crime shelf without being a case to solve
CASE_RX = re.compile(r"murder|killer|killings?\b|\bkilled\b|\bbody\b|\bbodies\b|human remains|\bdeaths?\b|found dead|homicide|"
                     r"missing (person|child|girl|boy|woman|man|teen)|reported missing|disappear|vanish|cold case", re.I)
NOT_A_CASE = re.compile(r"supernatural|horror|vampire|demon|\bghost|heist|bank robber|terroris|podcast|plot (is )?(tba|unknown|under wraps)|\bTBA\b", re.I)
log = []


def say(*a):
    msg = " ".join(str(x) for x in a)
    log.append(msg); print(msg, file=sys.stderr)


def load(p, default):
    try:
        return json.load(open(p))
    except Exception:
        return default


cache = load(D("cache.json"), {})


def http(url, headers=None, retries=4):
    h = dict(UA, **(headers or {}))
    for i in range(retries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=30) as r:
                body = r.read()
                return json.loads(body) if body[:1] in (b"{", b"[") else body
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 404):
                return None
            time.sleep(3 * (i + 1))
        except Exception:
            time.sleep(2 * (i + 1))
    return None


def pmdb(path):
    return http(f"{PMDB}/{path}", {"Authorization": f"Bearer {PMDB_KEY}"})


def pmdb_pages(path):
    out, p = [], 1
    while True:
        d = pmdb(f"{path}{'&' if '?' in path else '?'}page={p}") or {}
        out += d.get("items", [])
        if p >= (d.get("totalPages") or 1):
            return out
        p += 1


def tmdb(path, **q):
    if not TMDB_KEY:
        return None
    q = urllib.parse.urlencode(q)
    # v4 read tokens are long JWTs; v3 keys are 32 hex chars
    if len(TMDB_KEY) > 40:
        return http(f"https://api.themoviedb.org/3/{path}?{q}", {"Authorization": f"Bearer {TMDB_KEY}"})
    return http(f"https://api.themoviedb.org/3/{path}?api_key={TMDB_KEY}&{q}")


def cached(key, fn, max_age_days=None):
    hit = cache.get(key)
    if hit is not None and (max_age_days is None or time.time() - hit.get("_t", 0) < max_age_days * 86400):
        return hit.get("v")
    v = fn()
    cache[key] = {"v": v, "_t": time.time()}
    return v


# ---------- metadata ----------
def tmdb_title(mt, tid):
    """Normalised record from TMDB (details + credits + keywords + CA providers)."""
    app = "aggregate_credits,keywords,watch/providers,external_ids,recommendations" if mt == "tv" else \
          "credits,keywords,watch/providers,external_ids,recommendations"
    d = tmdb(f"{mt}/{tid}", append_to_response=app)
    if not d:
        return None
    kw = [k["name"] for k in (d.get("keywords") or {}).get("results" if mt == "tv" else "keywords", [])]
    prov = ((d.get("watch/providers") or {}).get("results") or {}).get(REGION) or {}
    people = []
    # whose book it comes from
    credits = (d.get("aggregate_credits" if mt == "tv" else "credits") or {}).get("crew", [])
    authors = list(dict.fromkeys(c["name"] for c in credits
                                 if {"Novel", "Book"} & ({j["job"] for j in c.get("jobs", [])} | {c.get("job")})))
    if mt == "tv":
        for c in d.get("created_by", []):
            people.append({"id": c["id"], "name": c["name"], "job": "Creator"})
        crew = (d.get("aggregate_credits") or {}).get("crew", [])
        for c in sorted(crew, key=lambda c: -c.get("total_episode_count", 0)):
            jobs = {j["job"] for j in c.get("jobs", [])}
            j = next((x for x in ("Writer", "Screenplay", "Showrunner", "Director", "Executive Producer") if x in jobs), None)
            if j and len([p for p in people if p["job"] == j]) < 4:
                people.append({"id": c["id"], "name": c["name"], "job": j})
        cast = (d.get("aggregate_credits") or {}).get("cast", [])[:8]
    else:
        crew = (d.get("credits") or {}).get("crew", [])
        for c in crew:
            if c.get("job") in ("Director", "Screenplay", "Writer", "Novel"):
                people.append({"id": c["id"], "name": c["name"], "job": c["job"]})
        cast = (d.get("credits") or {}).get("cast", [])[:8]
    return {
        "title": d.get("name") or d.get("title"),
        "original_title": d.get("original_name") or d.get("original_title"),
        "year": (d.get("first_air_date") or d.get("release_date") or "")[:4] or None,
        "ended": (d.get("last_air_date") or "")[:4] if d.get("status") in ("Ended", "Canceled") else None,
        "status": d.get("status"),
        "overview": d.get("overview"),
        "genres": [g["id"] for g in d.get("genres", [])],
        "genre_names": [g["name"] for g in d.get("genres", [])],
        "country": (d.get("origin_country") or [c["iso_3166_1"] for c in d.get("production_countries", [])] or [None])[0],
        "language": d.get("original_language"),
        "network": ((d.get("networks") or d.get("production_companies") or [{}])[0]).get("name"),
        "companies": [c["name"] for c in d.get("production_companies", [])[:4]],
        "seasons": d.get("number_of_seasons"),
        "episodes": d.get("number_of_episodes"),
        # many shows leave episode_run_time empty; the latest episode's own length is the next best thing
        "runtime": ((d.get("episode_run_time") or [None])[0] or (d.get("last_episode_to_air") or {}).get("runtime"))
                   if mt == "tv" else d.get("runtime"),
        "authors": authors[:2],
        "tmdb_vote": d.get("vote_average"), "tmdb_votes": d.get("vote_count"), "popularity": d.get("popularity"),
        "poster": f"https://image.tmdb.org/t/p/w342{d['poster_path']}" if d.get("poster_path") else None,
        "backdrop": f"https://image.tmdb.org/t/p/w780{d['backdrop_path']}" if d.get("backdrop_path") else None,
        "keywords": kw[:40],
        "people": people[:14],
        "cast": [{"id": c["id"], "name": c["name"]} for c in cast],
        "imdb_id": (d.get("external_ids") or {}).get("imdb_id"),
        "where": [p["provider_name"] for p in prov.get("flatrate", [])][:4],
        "where_free": [p["provider_name"] for p in prov.get("free", []) + prov.get("ads", [])][:3],
        "recs": [{"id": r["id"], "mt": r.get("media_type", mt)} for r in (d.get("recommendations") or {}).get("results", [])[:12]],
        "seasons_eps": [s.get("episode_count") for s in d.get("seasons", []) if s.get("season_number", 0) > 0] if mt == "tv" else None,
        "seasons_air": {str(s["season_number"]): s.get("air_date") for s in d.get("seasons", []) if s.get("season_number", 0) > 0} if mt == "tv" else None,
        "first_air": d.get("first_air_date") or None,
        "next_ep": (d.get("next_episode_to_air") or {}).get("air_date"),
    }


def fallback_title(mt, tid):
    """No TMDB key: PMDB mapping -> TVmaze (TV) / IMDb suggestion (title, year)."""
    m = (pmdb(f"mappings?tmdb_id={tid}&media_type={mt}") or {}).get("mappings", {})
    ids = {t: (m.get(t) or [{}])[0].get("value") for t in ("imdb", "tvdb")}
    rec = {"imdb_id": ids.get("imdb"), "keywords": [], "people": [], "cast": [], "where": [], "where_free": [], "recs": [], "genres": []}
    tt = ids.get("imdb")
    if mt == "tv":
        show = (tt and http(f"https://api.tvmaze.com/lookup/shows?imdb={tt}")) or \
               (ids.get("tvdb") and http(f"https://api.tvmaze.com/lookup/shows?thetvdb={ids['tvdb']}"))
        if isinstance(show, dict):
            full = http(f"https://api.tvmaze.com/shows/{show['id']}?embed[]=cast&embed[]=crew&embed[]=seasons") or show
            emb = full.get("_embedded", {})
            net = full.get("network") or full.get("webChannel") or {}
            gmap = {"Crime": CRIME, "Mystery": MYSTERY, "Drama": 18, "Comedy": 35, "Thriller": 53}
            rec.update({
                "title": full.get("name"), "year": (full.get("premiered") or "")[:4] or None,
                "ended": (full.get("ended") or "")[:4] or None, "status": full.get("status"),
                "overview": re.sub("<[^>]+>", "", full.get("summary") or ""),
                "genre_names": full.get("genres"), "genres": [gmap[g] for g in full.get("genres", []) if g in gmap],
                "country": (net.get("country") or {}).get("code"), "language": (full.get("language") or "")[:2].lower() or None,
                "network": net.get("name"), "runtime": full.get("averageRuntime") or full.get("runtime"),
                "poster": (full.get("image") or {}).get("medium"),
                "people": [{"id": f"m{c['person']['id']}", "name": c["person"]["name"], "job": c["type"]}
                           for c in emb.get("crew", []) if c["type"] in ("Creator", "Developer", "Writer", "Showrunner")][:10],
                "cast": [{"id": f"m{c['person']['id']}", "name": c["person"]["name"]} for c in emb.get("cast", [])[:8]],
                "seasons_eps": [s.get("episodeOrder") for s in emb.get("seasons", []) if s.get("number", 0) > 0],
            })
            rec["seasons"] = len(rec["seasons_eps"] or []) or None
            rec["episodes"] = sum(x or 0 for x in rec["seasons_eps"] or []) or None
            time.sleep(0.5)
    if not rec.get("title") and tt:
        s = http(f"https://v3.sg.media-imdb.com/suggestion/t/{tt}.json") or {}
        hit = next((x for x in s.get("d", []) if x.get("id") == tt), {})
        rec.update(title=hit.get("l"), year=str(hit.get("y") or "") or None,
                   poster=rec.get("poster") or (hit.get("i") or {}).get("imageUrl"))
    return rec


def meta(mt, tid, max_age_days=14):
    key = f"{'tmdb' if TMDB_KEY else 'fb'}:{mt}:{tid}"
    old = (cache.get(key) or {}).get("v")
    v = cached(key, lambda: tmdb_title(mt, tid) if TMDB_KEY else fallback_title(mt, tid), max_age_days)
    if not v and old:  # a failed refresh must not wipe what we already know
        cache[key] = {"v": old, "_t": 0}
        v = old
    return v or {}


def prefetch(keys, max_age_days=14):
    """Refresh stale titles side by side, so the loops that follow read from the cache."""
    def one(k):
        old = (cache.get(f"tmdb:{k[0]}:{k[1]}") or {}).get("v")
        # records saved before authors and episode lengths were kept need one refetch
        meta(*k, max_age_days=0 if old and "authors" not in old else max_age_days)
    if TMDB_KEY:
        with ThreadPoolExecutor(8) as ex:
            list(ex.map(one, keys))


def new_season(m, got, last_watched):
    """The season after the one you finished, if it arrived since you last watched or is on the way.
    got: {(season, episode)} watched. Returns {"n": 3, "date": "2027-01-09"} (date None when only announced) or None."""
    if not got:
        return None
    air = m.get("seasons_air") or {}
    counts = dict(zip(sorted(int(n) for n in air), m.get("seasons_eps") or []))
    cur = max(s for s, _ in got)
    total = counts.get(cur) or 0
    if not total or len([1 for s, _ in got if s == cur]) < total * 0.9:
        return None  # still in the middle of a season
    date = air.get(str(cur + 1))
    if str(cur + 1) not in air or (date and date <= (last_watched or "")[:10]):
        return None  # no next season, or it was already out when you stopped
    return {"n": cur + 1, "date": date}


# ---------- IMDb ratings (public dataset, non-commercial use) ----------
def imdb_ratings(wanted):
    raw = http("https://datasets.imdbws.com/title.ratings.tsv.gz")
    if not isinstance(raw, bytes):
        say("IMDb ratings download failed; keeping cached ratings")
        return cache.get("imdb_ratings", {}).get("v", {})
    out = {}
    for line in gzip.decompress(raw).decode().splitlines()[1:]:
        tt, r, v = line.split("\t")
        if tt in wanted:
            out[tt] = [float(r), int(v)]
    cache["imdb_ratings"] = {"v": out, "_t": time.time()}
    return out


# ---------- standalone episodes ----------
PART_RX = re.compile(r"[\s:,\-\u2013(]*\b(?:part|pt\.?)?\s*\(?(?:([1-4])|(one|two|three|four)|(i{1,3}|iv))\)?\s*$", re.I)
GENERIC_RX = re.compile(r"^(episode|folge|afsnit|avsnitt|series \d+)?[\s#.,\-\u2013]*\d*$", re.I)
PART_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "i": 1, "ii": 2, "iii": 3, "iv": 4}


def split_part(name):
    """'Final Cut (2)' -> ('Final Cut', 2). A number that isn't clearly a part stays in the title."""
    m = PART_RX.search(name)
    if not m or not (re.search(r"part|pt|\(", m[0], re.I)) or not name[:m.start()].strip():
        return name, None
    return name[:m.start()].strip(), int(m[1]) if m[1] else PART_WORDS[(m[2] or m[3]).lower()]


def stories(eps):
    """Episodes in order -> stories. Numbered parts that follow on from each other are one story."""
    out = []
    for e in eps:
        stem, part = split_part(e["name"])
        prev = out[-1] if out else None
        if part and part > 1 and prev and prev["s"] == e["s"] and prev["part"] == part - 1 and squash(prev["title"]) == squash(stem):
            prev["eps"].append(e); prev["part"] = part
        else:
            out.append({"title": stem if part else e["name"], "s": e["s"], "part": part, "eps": [e]})
    return out


def show_episodes(tid, seasons):
    """Every aired episode with its name, premise, length and TMDB rating."""
    out = []
    for i in range(1, (seasons or 0) + 1, 20):   # TMDB appends at most 20 seasons to one call
        d = tmdb(f"tv/{tid}", append_to_response=",".join(f"season/{n}" for n in range(i, min(i + 20, seasons + 1))))
        if not d:
            return None
        for n in range(i, min(i + 20, seasons + 1)):
            for e in (d.get(f"season/{n}") or {}).get("episodes", []):
                if e.get("air_date") and e["air_date"] <= time.strftime("%Y-%m-%d"):
                    out.append({"s": n, "e": e["episode_number"], "name": e.get("name") or "", "text": e.get("overview") or "",
                                "min": e.get("runtime"), "tmdb": [e.get("vote_average") or 0, e.get("vote_count") or 0]})
    return out


def imdb_episode_ratings(parents):
    """{show tt: {"season x episode": [rating, votes]}} from IMDb's public datasets, refreshed weekly."""
    hit = cache.get("imdb_episodes")
    if hit and time.time() - hit["_t"] < 7 * 86400 and hit.get("n") == len(parents):
        return hit["v"]
    eps, ratings = http("https://datasets.imdbws.com/title.episode.tsv.gz"), http("https://datasets.imdbws.com/title.ratings.tsv.gz")
    if not isinstance(eps, bytes) or not isinstance(ratings, bytes):
        return hit["v"] if hit else {}
    where = {}
    for line in io.TextIOWrapper(gzip.GzipFile(fileobj=io.BytesIO(eps)), "utf-8"):
        tt, parent, s, e = line.rstrip("\n").split("\t")
        if parent in parents and s != "\\N":
            where[tt] = (parent, f"{s}x{e}")
    out = defaultdict(dict)
    for line in io.TextIOWrapper(gzip.GzipFile(fileobj=io.BytesIO(ratings)), "utf-8"):
        tt, r, v = line.rstrip("\n").split("\t")
        if tt in where:
            out[where[tt][0]][where[tt][1]] = [float(r), int(v)]
    cache["imdb_episodes"] = {"v": out, "n": len(parents), "_t": time.time()}
    return out


def best_stories(eps, rated, seen, limit=6):
    """The best-rated stories you haven't seen, in a series where any one can be watched alone.

    Long seasons open and close on running plots, and a last-ever episode is a goodbye, so those are left out. The first pick for
    someone new comes from the first three seasons, before the regulars have much history."""
    seasons = defaultdict(list)
    for e in eps:
        seasons[e["s"]].append(e)
    # the two sites sometimes number a season differently; only trust IMDb's rating where the counts agree
    count = Counter(k.split("x")[0] for k in rated)
    agrees = {s: count[str(s)] == len(v) for s, v in seasons.items()}
    def rating(e):
        r = rated.get(f"{e['s']}x{e['e']}") if agrees[e["s"]] else None
        return (r[0], r[1]) if r and r[1] >= 40 else (e["tmdb"][0], e["tmdb"][1] * 40) if e["tmdb"][1] >= 4 else None
    rows = []
    for s, v in seasons.items():
        told = stories(v)
        for i, x in enumerate(told):
            if len(v) >= 13 and i in (0, len(told) - 1) or (s == max(seasons) and i == len(told) - 1) or GENERIC_RX.match(x["title"].strip()) or len(x["eps"]) > 3 or \
                    x["part"] and len(x["eps"]) == 1 or any((s, e["e"]) in seen for e in x["eps"]):
                continue
            got = [r for r in map(rating, x["eps"]) if r]
            if len(got) < len(x["eps"]):
                continue
            rows.append({"t": x["title"], "s": s, "e": x["eps"][0]["e"], "n": len(x["eps"]),
                         "min": sum(e["min"] or 0 for e in x["eps"]) if all(e["min"] for e in x["eps"]) else None,
                         "r": round(sum(r for r, _ in got) / len(got), 1), "v": min(v for _, v in got), "text": x["eps"][0]["text"][:240]})
    if len(rows) < 3:
        return None
    mean = sum(x["r"] for x in rows) / len(rows)
    for x in rows:   # few votes pull a rating towards the show's average
        x["w"] = (x["r"] * x["v"] + mean * 150) / (x["v"] + 150)
    rows.sort(key=lambda x: -x["w"])
    best = rows[:limit]
    if not seen:
        start = next((x for x in rows if x["s"] <= 3), None)
        if start:
            best = [dict(start, start=True)] + [x for x in rows if x is not start][:limit - 1]
    return [{k: v for k, v in x.items() if k not in ("w", "v")} for x in best]


# ---------- audience reviews ----------
TRAKT_KEY = os.environ.get("TRAKT_CLIENT_ID", "").strip()
TRAKT_PER_RUN = 800   # Trakt allows 1,000 reads per five minutes; the rest wait for the next run


def plain(text, limit=1500):
    """Review markdown to plain text, trimmed on a word."""
    text = re.sub(r"\[spoiler\].*?(\[/spoiler\]|$)", "[spoiler removed]", text or "", flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)             # markdown links and images
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"(\*{1,3}|_{2,3}|~~)|^\s*[#>]+\s*|(?<!\w)_|_(?!\w)", "", text, flags=re.M)
    text = re.sub(r"\s*\n\s*", "\n", text).strip()
    return text if len(text) <= limit else re.sub(r"\s+\S*$", "", text[:limit]) + "…"


def tmdb_reviews(c):
    """Up to four viewer reviews, longest first. None when the call failed."""
    d = tmdb(f"{c['mt']}/{c['tmdb_id']}/reviews")
    if d is None:
        return None
    out = [{"src": "TMDB", "by": r.get("author") or "TMDB user", "at": (r.get("created_at") or "")[:4],
            "rating": (r.get("author_details") or {}).get("rating"), "text": plain(r.get("content"))}
           for r in d.get("results", [])]
    return sorted((r for r in out if len(r["text"]) >= 60), key=lambda r: -len(r["text"]))[:4]


def trakt_get(imdb_id, mt, limit):
    kind = "movies" if mt == "movie" else "shows"
    return http(f"https://api.trakt.tv/{kind}/{imdb_id}/comments/likes?limit={limit}&language=en",
                {"Content-Type": "application/json", "trakt-api-version": "2", "trakt-api-key": TRAKT_KEY})


def trakt_reviews(c):
    """Up to six viewer comments, most liked first, leaving out any marked as spoilers. None when the call failed."""
    d = trakt_get(c["imdb_id"], c["mt"], 25)
    if not isinstance(d, list):   # http() hands back an empty body as bytes
        return None
    out = []
    for r in d:
        u, text = r.get("user") or {}, plain(r.get("comment"))
        if r.get("spoiler") or len(text) < 40:
            continue
        hide = u.get("private") or u.get("deleted")
        out.append({"src": "Trakt", "by": (not hide and u.get("username")) or "Trakt user", "at": (r.get("created_at") or "")[:4],
                    "rating": (r.get("user_stats") or {}).get("rating") or r.get("user_rating"), "text": text})
    return out[:6]


KILLING_TIMES = "https://public-api.wordpress.com/wp/v2/sites/thekillingtimestv.wordpress.com"
squash = lambda t: re.sub(r"[^a-z0-9]+", " ", unicodedata.normalize("NFKD", t.replace("&", "and")).encode("ascii", "ignore").decode().lower()).strip()


def killing_times_posts():
    """Every post in the blog's Reviews category, through WordPress.com's public API."""
    posts = []
    for page in range(1, 40):
        got = http(f"{KILLING_TIMES}/posts?categories=309&per_page=100&page={page}&_fields=title,date,link,content", retries=2)
        if not isinstance(got, list):
            return None if page == 1 else posts   # past the last page is a 400
        posts += got
        if len(got) < 100:
            break
    return posts


def killing_times(cards):
    """{key: [review]}: the closing verdict of the review that gives least away.

    First seasons only: the whole-season review if there is one, else the opening episode. Later recaps spoil the plot."""
    by_title = defaultdict(list)
    for p in killing_times_posts() or []:
        title = html.unescape(p["title"]["rendered"])
        m = re.match(r"\s*(series )?review\s*:?\s*(.+)", title, re.I)
        if not m:
            continue
        name, tag = re.match(r"(.*?)\s*(\((?:S\d|Series \d|Season \d).*)?$", re.sub(r"\),.*$", ")", m[2])).groups()
        season = re.search(r"(?:S|Series |Season )(\d+)", tag or "")
        episode = re.search(r"E(\d+)(?:\s*[&-]\s*(\d+))?", tag or "")
        if episode and (int(episode[1]) > 1 or int(episode[2] or 1) > 2):
            continue
        if not season or int(season[1]) == 1:
            by_title[squash(name)].append((bool(episode), p))
    out = {}
    for c in cards:
        if c["mt"] != "tv":
            continue
        names = [n["name"].split()[-1].lower() for n in (c.get("cast") or []) + (c.get("people") or []) if n.get("name")]
        for episode, p in sorted(by_title.get(squash(c["title"]), []), key=lambda x: x[0]):
            body = html.unescape(p["content"]["rendered"])
            # shows share titles, so the review must date from the show's first run and name someone who worked on it
            if not 0 <= int(p["date"][:4]) - int(c.get("year") or 0) <= 3 or not any(re.search(rf"\b{re.escape(n)}\b", body.lower()) for n in names):
                continue
            verdict = closing_lines(body)
            stars = re.search(r"Rating:\s*([\d.]+) out of 5", body)
            if not verdict and not stars:
                continue
            out[c["key"]] = [{"src": "The Killing Times", "by": "The Killing Times", "at": p["date"][:4], "url": p["link"],
                              "of": 5, "rating": float(stars[1]) if stars else None, "text": verdict or "",
                              "note": "first episode" if episode else ""}]
            break
    return out


OPINION = re.compile(r"\b(drama|series|show|performances?|cast|acting|writing|script|direction|pac(?:e|ing|y)|atmospher\w+|tone|genre|thriller|storytelling|watch|viewing)\b", re.I)
JUDGED = re.compile(r"\b(good|great|excellent|superb\w*|brilliant\w*|fantastic|terrific|solid|strong\w*|compelling|gripping|engag\w+|enjoy\w*|entertain\w+|intrigu\w+|impress\w+|promis\w+|beautiful\w*|"
                    r"stylish|clever\w*|smart|fresh|original\w*|subtle|powerful|moving|absorbing|thoughtful|classy|quality|tense|taut|decent|fine|best|love[ds]?|liked?|fun|charming|assured|satisfying|recommend\w*|"
                    r"worth|better|disappoint\w+|weak\w*|dull|slow|clich\w+|predictable|silly|generic|flawed|muddled|uneven|familiar|formulaic|underwhelm\w*|average|bland|bored?|boring|unconvinc\w+|hooked|must-see|unmissable)\b", re.I)
PLOTTY = re.compile(r"\b(reveal(ed|s)?|turn(ed|s) out|killer (was|is)|murderer|confess\w*|overdos\w+|suicide|shot|stabbed|strangled|hanged|died|dies|demise|untimely|innocent|guilty|assault|dead body|found dead|arrested|kidnapp?ed|abducted|betray\w*|"
                    r"affair with|at the end of|final scene|last scene|cliffhanger|twist|next week|last week|tonight|motives?|reasons? (for|behind)|who murdered|season (two|three|2|3)|series (two|three|2|3)|spoiler)\b", re.I)


def closing_lines(body, limit=280):
    """The nearest thing to a verdict in the last few paragraphs: judges the show, gives away no plot, short enough to quote."""
    paras = [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", x)).strip() for x in re.findall(r"<p[^>]*>(.*?)</p>", body, re.S)]
    paras = [x for x in paras if len(x) > 60 and not re.search(r"Rating:|https?:|click here|read our", x)]
    best, top = None, 0
    for back, para in enumerate(reversed(paras[-4:])):
        lines = re.split(r"(?<=[.!?])\s+(?=[\"\u201c\u2018A-Z])", para)
        for i in range(len(lines)):
            for n in (1, 2):
                text = " ".join(lines[i:i + n])
                if i + n > len(lines) or not 50 <= len(text) <= limit or text[-1] not in ".!" or PLOTTY.search(text):
                    continue
                if not all(JUDGED.search(x) for x in lines[i:i + n]) or not OPINION.search(text):
                    continue
                # a line that leans on the one before it reads oddly alone
                lean = bool(re.match(r"(And|But|So|Yes|However|Still|That|This|He|She|They|His|Her|Their|These|Those|As for|Also|Again|Then|Plus|Because|Which|Elsewhere|Meanwhile)\b", text))
                score = 2 * len(set(x.lower() for x in JUDGED.findall(text))) + 2 * len(set(x.lower() for x in OPINION.findall(text))) - 3 * lean - 1.5 * back
                if score > top:
                    best, top = text, score
    return best if top >= 3 else None


def refresh_reviews(prefix, fn, cards, cap=None):
    """{key: [review]} from one source. Each show is refetched fortnightly, stalest first when capped."""
    age = lambda c: cache.get(prefix + c["key"], {}).get("_t", 0)
    due = sorted((c for c in cards if time.time() - age(c) > 14 * 86400), key=age)[:cap]
    with ThreadPoolExecutor(6) as ex:
        for c, v in zip(due, ex.map(fn, due)):
            if v is not None:     # a failed call keeps the last good copy
                cache[prefix + c["key"]] = {"v": v, "_t": time.time()}
    return {c["key"]: cache.get(prefix + c["key"], {}).get("v") or [] for c in cards}


def all_reviews(cards):
    old = cache.get("killing-times")
    if not old or time.time() - old["_t"] > 3 * 86400 or old.get("n") != len(cards):
        found = killing_times(cards)
        if found:                 # an outage keeps the last good copy
            old = cache["killing-times"] = {"v": found, "n": len(cards), "_t": time.time()}
    sources = [old["v"]] if old else []
    if TMDB_KEY:
        sources.append(refresh_reviews("rev:", tmdb_reviews, cards))
    if TRAKT_KEY:
        on_imdb = [c for c in cards if c.get("imdb_id")]
        # one test call first, so a bad key costs one request rather than hundreds
        if trakt_get("tt0903747", "tv", 1):
            sources.append(refresh_reviews("trakt:", trakt_reviews, on_imdb, TRAKT_PER_RUN))
        else:
            say("Trakt refused the test call; showing the last saved comments")
            sources.append({c["key"]: cache.get("trakt:" + c["key"], {}).get("v") or [] for c in on_imdb})
    out = {c["key"]: [r for s in sources for r in s.get(c["key"], [])] for c in cards}
    return {k: v for k, v in out.items() if v}


# ---------- micro-genre traits ----------
TRAIT_AXES = {
    "case": ["Case of the week", "One case a season", "Single-case limited", "Cold cases", "Anthology"],
    "lead": ["Lone detective", "Partner duo", "Squad", "Specialist", "Civilian sleuth", "Anti-corruption", "Undercover"],
    "focus": ["Procedure", "Character study", "Institutional rot", "Small-town secrets", "Victim's family", "Killer's side", "Espionage"],
    "place": ["UK city", "UK rural & coast", "Scotland", "Ireland", "Nordic", "Australia & NZ", "Canada", "US", "Europe"],
    "tone": ["Bleak", "Steady", "Warm"],
    "pace": ["Slow burn", "Measured", "Propulsive"],
}
KW = [  # (axis, value, regex over keywords + overview)
    ("case", "Cold cases", r"cold case|unsolved|decades[- ]old|reopen"), ("case", "Anthology", r"anthology"),
    ("lead", "Specialist", r"forensic|pathologist|profiler|psychologist|coroner|criminal profil"),
    ("lead", "Civilian sleuth", r"amateur (detective|sleuth)|private (detective|investigator)|journalist|reporter|podcast"),
    ("lead", "Anti-corruption", r"internal affairs|anti-corruption|police corruption|corrupt cop"),
    ("lead", "Undercover", r"undercover"), ("lead", "Partner duo", r"buddy cop|police partner|odd couple|partner"),
    ("lead", "Squad", r"task force|police unit|police squad|ensemble"),
    ("focus", "Institutional rot", r"conspiracy|corruption|cover[- ]up|politic"),
    ("focus", "Small-town secrets", r"small town|village|island|rural|remote|secret"),
    ("focus", "Victim's family", r"grief|missing (child|person|girl|boy)|mother|father|family"),
    ("focus", "Killer's side", r"serial killer|murderer's point of view|perpetrator|cat and mouse"),
    ("focus", "Espionage", r"spy|espionage|mi5|mi6|intelligence"),
    ("focus", "Procedure", r"police procedural|procedural|investigation"),
    ("place", "Scotland", r"scotland|glasgow|edinburgh|highlands|shetland"),
    ("place", "Ireland", r"ireland|dublin|belfast"),
    ("place", "UK rural & coast", r"yorkshire|cornwall|countryside|coast|village|lake district|wales|welsh"),
    ("tone", "Bleak", r"bleak|\bdark\b|brutal|violence|nordic noir|scandinavian noir|depressing|tragic|grim|harrowing"),
    ("tone", "Warm", r"cozy|cosy|comedy|lighthearted|quirky|cheerful|hilarious|whimsical|amused"),
    ("lead", "Partner duo", r"two detectives|detective duo|reluctant partners|unlikely pair"),
]
# "Detective" means someone is investigating. TMDB's Crime genre also covers gangsters, heists and cons
# (The Gentlemen, MobLand), so a title needs an investigation signal, and a gangster/caper signal alone rules it out.
DET_STRONG = re.compile(r"detective|police|investigat|inspector|sergeant|homicide|forensic|cold case|whodunit|sleuth|"
                        r"private eye|\bpi\b|\bdci?\b|missing person|murder mystery|profiler|coroner|pathologist|"
                        r"\bfbi\b|cop\b|cops\b|constable|solve|case", re.I)
CAPER = re.compile(r"gangster|organi[sz]ed crime|mafia|mob boss|cartel|heist|con artist|drug (dealer|empire|lord)|"
                   r"crime (family|boss|empire)|hitman|criminal underworld|weed|cannabis|smuggl", re.I)


def is_detective(m, forced=False):
    if forced:
        return True
    g = set(m.get("genres") or [])
    if not g & {CRIME, MYSTERY}:
        return False
    kw = " ".join(m.get("keywords") or [])
    text = kw + " " + (m.get("overview") or "")
    strong = len(DET_STRONG.findall(text))
    if CAPER.search(text) and strong < 2:
        return False
    return strong >= 1 or MYSTERY in g


POLICE_RX = re.compile(r"detective|police|inspector|homicide|sergeant|\bdc?i\b|\bds\b|\bdcs\b|\bfbi\b|\bcops?\b|constable|"
                       r"investigators?\b|sleuth|private eye|forensic|coroner|pathologist|profiler|cold case|murder squad", re.I)
PRIVATE_RX = re.compile(r"private (detective|eye|investigator)|sleuth", re.I)


def is_procedural(m, traits):
    """Someone whose job is solving cases leads the show. Spies, the killer's side and trials fall away."""
    text = " ".join(m.get("keywords") or []) + " " + (m.get("overview") or "")
    on_the_job = set(traits.get("lead") or []) - {"Civilian sleuth", "Undercover"}
    return bool(POLICE_RX.search(text) and (on_the_job or PRIVATE_RX.search(text)))


# Micro-genres for the Tonight chips and the deep-dive tab. A show belongs if any test matches.
# Tests: ("t", axis, value) on traits; ("k", regex) on keywords+overview; ("c", "GB IE ...") on country.
SUBGENRES = [
    ("cold-case", "Cold case units", "Old files, new eyes. Teams reopening what nobody solved.",
     [("t", "case", "Cold cases"), ("k", r"cold case|unsolved|decades[- ]old")]),
    ("nordic", "Nordic noir", "Long nights, quiet detectives, crimes that open up a whole town.",
     [("t", "place", "Nordic"), ("k", r"nordic noir|scandinavian")]),
    ("celtic", "Scottish & Irish", "Edinburgh closes, Dublin pubs, Highland islands.",
     [("t", "place", "Scotland"), ("t", "place", "Ireland"), ("c", "IE")]),
    ("rural-uk", "Rural British murder", "Moors, coasts and villages where everyone knew the victim.",
     [("t", "place", "UK rural & coast"), ("k", r"yorkshire|cornwall|wales|welsh|village|lake district|northern england")]),
    ("antipodes", "Outback & island noir", "Australian and New Zealand towns at the edge of the map.",
     [("t", "place", "Australia & NZ")]),
    ("canada", "Canadian crime", "Snow, small detachments and northern cases.",
     [("t", "place", "Canada")]),
    ("small-town", "Small-town secrets", "One death, and the whole community starts lying.",
     [("t", "focus", "Small-town secrets"), ("k", r"small town|island|remote")]),
    ("squad", "Squad procedurals", "The team, the whiteboard, the grind of real police work.",
     [("t", "lead", "Squad"), ("k", r"police procedural|task force|murder squad")]),
    ("profilers", "Profilers & forensics", "Psychologists, pathologists and the science of the scene.",
     [("t", "lead", "Specialist"), ("k", r"forensic|profil|pathologist|psychologist|coroner")]),
    ("killer", "Inside the killer's head", "Cat and mouse. Sometimes you know who did it from the start.",
     [("t", "focus", "Killer's side"), ("k", r"serial killer|psychopath|cat and mouse")]),
    ("rot", "Rotten institutions", "Bent cops, cover-ups and the people who dig them out.",
     [("t", "focus", "Institutional rot"), ("t", "lead", "Anti-corruption"), ("k", r"police corruption|cover[- ]up|conspiracy")]),
    ("missing", "Missing persons", "Someone is gone and the clock is running.",
     [("k", r"missing (person|child|girl|boy|woman)|disappear|abduct|kidnap")]),
    ("duo", "Two detectives", "Partners who don't quite trust each other.",
     [("t", "lead", "Partner duo"), ("k", r"buddy cop|police partner|odd couple")]),
    ("true-crime", "True crime dramas", "Real cases, told carefully.",
     [("k", r"based on true story|true crime|based on real")]),
    ("period", "Period detectives", "Postwar inspectors, Victorian streets, 1970s squads.",
     [("k", r"1[89]\d0s|19th century|period drama|victorian|post-war|world war")]),
    ("accused", "The accused at the centre", "The suspect's story, not the cop's.",
     [("k", r"wrongful|accused|false(ly)? accus|miscarriage of justice|suspect")]),
    ("cosy", "Cosy whodunits", "Puzzles first, bodies politely off-screen.",
     [("t", "tone", "Warm"), ("k", r"cosy crime|cozy|whodunit")]),
    ("spies", "Spies & spooks", "Intelligence work with a detective's patience.",
     [("t", "focus", "Espionage"), ("k", r"\bspy\b|espionage|mi5|mi6|\bcia\b")]),
    ("courtroom", "Courtroom & lawyers", "The case after the arrest.",
     [("k", r"courtroom|lawyer|barrister|trial")]),
]


def subgenres_of(traits, text, country):
    out = []
    for sid, _, _, tests in SUBGENRES:
        for t in tests:
            if (t[0] == "t" and t[2] in (traits.get(t[1]) or [])) or \
               (t[0] == "k" and re.search(t[1], text, re.I)) or (t[0] == "c" and country in t[1].split()):
                out.append(sid); break
    return out


# TMDB keyword names used to grow the pool per micro-genre (resolved to ids at run time)
DISCOVER_KEYWORDS = ["cold case", "nordic noir", "police procedural", "small town", "whodunit", "female detective",
                     "forensic science", "missing person", "serial killer", "police corruption", "cosy crime",
                     "detective inspector", "murder investigation", "rural setting", "island"]
DISCOVER_COUNTRIES = ["SE", "NO", "DK", "IS", "FI", "IE", "AU", "NZ", "CA", "GB", "DE", "FR", "BE", "NL", "IT", "ES"]

PLACE_BY_COUNTRY = {"GB": "UK city", "IE": "Ireland", "NO": "Nordic", "SE": "Nordic", "DK": "Nordic", "IS": "Nordic",
                    "FI": "Nordic", "AU": "Australia & NZ", "NZ": "Australia & NZ", "CA": "Canada", "US": "US"}


COSY_RX = re.compile(r"\bco[sz]y\b|lighthearted|light-hearted|whimsical|amateur sleuth|agatha christie|marple|poirot", re.I)


def is_cosy(traits, m):
    """Gentle puzzle mysteries. Kept out of the darker micro-genre rows when your own taste runs bleak."""
    if "Bleak" in (traits.get("tone") or []):
        return False
    return "Warm" in (traits.get("tone") or []) or bool(
        COSY_RX.search((m.get("title") or "") + " " + " ".join(m.get("keywords") or []) + " " + (m.get("overview") or "")))


def infer_traits(m, mt):
    text = " ".join(m.get("keywords") or []).lower() + " " + (m.get("overview") or "").lower()
    t = defaultdict(list)
    for axis, val, rx in KW:
        if re.search(rx, text) and val not in t[axis]:
            t[axis].append(val)
    c = m.get("country")
    if c in PLACE_BY_COUNTRY and not (c == "GB" and t["place"]):
        t["place"].append(PLACE_BY_COUNTRY[c])
    elif c and c not in PLACE_BY_COUNTRY:
        t["place"].append("Europe" if c in "FR DE IT ES BE NL AT CH PL CZ PT".split() else c)
    eps, seas = m.get("episodes") or 0, m.get("seasons") or 0
    if mt == "tv" and not t["case"]:
        per = eps / seas if seas else 0
        if seas == 1 and eps and eps <= 10 and m.get("status") in ("Ended", "Canceled"):
            t["case"].append("Single-case limited")
        elif per >= 13:
            t["case"].append("Case of the week")
        elif per:
            t["case"].append("One case a season")
    if mt == "movie" and not t["case"]:
        t["case"].append("Single-case limited")
    if 35 in (m.get("genres") or []) and "Warm" not in t["tone"]:
        t["tone"].append("Warm")
    if not t["tone"]:
        t["tone"].append("Steady")
    if re.search(r"slow burn|atmospheric|melanchol|contemplative|nordic noir|brooding", text):
        t["pace"].append("Slow burn")
    elif re.search(r"intense|tense|suspenseful|action|thrill|chase|race against time|hostage", text):
        t["pace"].append("Propulsive")
    else:
        t["pace"].append("Measured")
    if not t["focus"]:
        t["focus"].append("Procedure" if re.search(r"police|detective|inspector", text) else "Character study")
    if not t["lead"]:
        t["lead"].append("Lone detective" if re.search(r"detective|inspector|sergeant|\bdci?\b|police", text) else "Civilian sleuth")
    return {k: v[:2] for k, v in t.items()}


# ---------- main ----------
def main():
    if not PMDB_KEY:
        sys.exit("PMDB_API_KEY is not set")
    say(f"TMDB key: {'yes' if TMDB_KEY else 'no (TVmaze fallback, pool will not grow)'}")
    shows = pmdb_pages("watched/shows")
    watched = pmdb_pages("watched")
    resume = pmdb_pages("resume")
    dropped = pmdb_pages("dropped")
    ni = pmdb_pages("not-interested")
    lists = pmdb_pages("lists")
    wl = []
    for L in lists:
        wl += [dict(i, list=L["name"]) for i in pmdb_pages(f"lists/{L['id']}/items?perPage=100")]
    say(f"PMDB: {len(shows)} shows, {len(watched)} watch entries, {len(resume)} in progress, "
        f"{len(wl)} on lists, {len(dropped)} dropped, {len(ni)} not interested")

    traits_manual = load(D("traits.json"), {})
    seed = load(D("seed_pool.json"), [])
    curated = load(D("curated.json"), {})
    canon = set(load(D("canon.json"), []))
    also_seen = {t.lower() for t in load(D("also_seen.json"), [])}  # watched before PMDB tracking

    # per-show episode detail
    eps_by_show = defaultdict(set); days_by_show = defaultdict(set); last = {}
    movies = {}
    for w in watched:
        if w["media_type"] == "tv":
            eps_by_show[w["tmdb_id"]].add((w["season"], w["episode"]))
            days_by_show[w["tmdb_id"]].add(w.get("watched_at") or w.get("created") or "")
            if w["tmdb_id"] not in last or w["watched_at"] > last[w["tmdb_id"]]:
                last[w["tmdb_id"]] = w["watched_at"]
        else:
            movies.setdefault(w["tmdb_id"], w.get("watched_at"))
    res_by = {}
    for r in resume:
        k = (r["media_type"], r["tmdb_id"])
        if k not in res_by or r["updated"] > res_by[k]["updated"]:
            res_by[k] = r

    seen = {("tv", s["tmdb_id"]) for s in shows} | {("movie", m) for m in movies}
    blocked = {(x["media_type"], x["tmdb_id"]) for x in dropped + ni}
    wl_keys = {(x["media_type"], x["tmdb_id"]) for x in wl}
    procedural = load(D("procedural.json"), {"yes": {}, "no": {}})

    def card(mt, tid, m):
        key = f"{mt}:{tid}"
        tr = traits_manual.get(key, {}).get("traits") or infer_traits(m, mt)
        text = " ".join(m.get("keywords") or []) + " " + (m.get("overview") or "")
        return {"subs": subgenres_of(tr, text, m.get("country")), "det": is_detective(m, key in traits_manual),
                "proc": key in procedural["yes"] or key not in procedural["no"] and is_procedural(m, tr), "key": key, "mt": mt, "tmdb_id": tid, "title": m.get("title"), "year": m.get("year"),
                "ended": m.get("ended"), "status": m.get("status"), "overview": m.get("overview"),
                "country": m.get("country"), "network": m.get("network"), "runtime": m.get("runtime"),
                "seasons": m.get("seasons"), "episodes": m.get("episodes"), "seasons_eps": m.get("seasons_eps"),
                "poster": m.get("poster"), "backdrop": m.get("backdrop"), "genres": m.get("genres") or [],
                "imdb_id": m.get("imdb_id"), "tmdb_vote": m.get("tmdb_vote"), "tmdb_votes": m.get("tmdb_votes"),
                "where": m.get("where") or [], "where_free": m.get("where_free") or [], "authors": m.get("authors") or [],
                "people": m.get("people") or [], "cast": (m.get("cast") or [])[:6],
                "traits": tr, "cosy": is_cosy(tr, m), "traits_checked": bool(traits_manual.get(key, {}).get("checked_by_sameer")),
                "trait_note": traits_manual.get(key, {}).get("note")}

    # tracker
    library = []
    prefetch([("tv", s["tmdb_id"]) for s in shows], 0.8)
    for s in shows:
        m = meta("tv", s["tmdb_id"], max_age_days=0.8)  # refreshed nightly so new seasons show up at once
        c = card("tv", s["tmdb_id"], m)
        got = eps_by_show[s["tmdb_id"]]
        total = m.get("episodes") or 0
        se = sorted(got)[-1] if got else None
        r = res_by.get(("tv", s["tmdb_id"]))
        done = total and len(got) >= total * 0.9
        days = (time.time() - time.mktime(time.strptime(s["last_watched_at"][:19], "%Y-%m-%d %H:%M:%S"))) / 86400
        status = "finished" if done else ("watching" if days < 30 else "paused")
        if total and len(got) < total * 0.35 and days > 60:
            status = "sampled"
        # binge speed from real viewing days only: a day where several episodes were logged within
        # ten minutes is a bulk "mark as watched", not a binge
        by_day = defaultdict(list)
        for ts in days_by_show[s["tmdb_id"]]:
            if ts:
                by_day[ts[:10]].append(ts[11:19])
        def span_min(v):
            t = sorted(int(x[:2]) * 60 + int(x[3:5]) for x in v if len(x) >= 5)
            return t[-1] - t[0] if t else 0
        days = {d for d, v in by_day.items() if len(v) < 3 or span_min(v) >= 10}
        got_real = sum(len(by_day[d]) for d in days)
        c.update(binge=round(got_real / len(days), 2) if days else None,
                 watched_eps=len(got), last_watched=s["last_watched_at"], last_ep=se, status=status,
                 resume=({"s": r["season"], "e": r["episode"], "pct": r["progress"]} if r else None),
                 progress=round(min(1, len(got) / total), 3) if total else None,
                 new_season=new_season(m, got, s["last_watched_at"]))
        if c["new_season"] and status in ("paused", "sampled"):
            c["status"] = "finished"  # you were up to date; the total only grew because a new season arrived
        library.append(c)
    # shows watched before PMDB tracking: resolve by title so they shape taste too
    have = {c["title"].lower() for c in library if c.get("title")}
    for name in load(D("also_seen.json"), []):
        if name.lower() in have or not TMDB_KEY:
            continue
        hit = cached(f"search:{name}", lambda: next(((r["media_type"], r["id"]) for r in (tmdb("search/multi", query=name) or {}).get("results", [])
                                                      if r.get("media_type") in ("tv", "movie")), None))
        if hit and tuple(hit) not in seen:
            m = meta(*hit); c = card(hit[0], hit[1], m)
            c.update(status="finished", last_watched=None, progress=1, watched_eps=m.get("episodes"), pre_pmdb=True)
            seen.add(tuple(hit)); library.append(c); have.add((m.get("title") or "").lower())
    for tid, at in movies.items():
        m = meta("movie", tid); c = card("movie", tid, m)
        c.update(status="finished", last_watched=at, progress=1)
        library.append(c)
    for (mt, tid), r in res_by.items():
        if mt == "movie" and ("movie", tid) not in seen:
            m = meta("movie", tid); c = card("movie", tid, m)
            days = (time.time() - time.mktime(time.strptime(r["updated"][:10], "%Y-%m-%d"))) / 86400
            c.update(status="watching" if days < 30 else "paused" if r["progress"] >= 15 else "sampled",
                     last_watched=r["updated"], progress=r["progress"] / 100, resume={"pct": r["progress"]})
            library.append(c)

    # IMDb ratings for everything we know
    wanted = {c["imdb_id"] for c in library if c.get("imdb_id")}

    # taste profile: engagement-weighted trait + people + keyword counts
    crime = [c for c in library if c["det"]]
    def weight(c):
        """How strongly a watched show speaks for your taste.
        Base: how far you got. Then binge speed (episodes per viewing day: 1 = normal, 3+ = couldn't stop)
        and recency (half-life of about 18 months, never below half) as signs of love."""
        if c["mt"] == "movie":
            w = 0.6
        else:
            w = (c.get("progress") or 0.3) * 1.5 + min((c.get("watched_eps") or 0) / 20, 1.5)
            w *= 0.4 if c["status"] == "sampled" else 1
            b = c.get("binge")
            if b:
                w *= 1 + 0.4 * min(max(b - 1, 0), 2) / 2
        lw = c.get("last_watched")
        if lw:
            age = max(0, (time.time() - time.mktime(time.strptime(lw[:10], "%Y-%m-%d"))) / 86400)
            w *= max(0.5, 0.5 ** (age / 550))
        else:
            w *= 0.8  # watched before PMDB tracking: favourites, but long ago
        return w
    taste_traits = defaultdict(Counter); taste_people = Counter(); people_names = {}; people_shows = Counter()
    for c in crime:
        w = weight(c)
        for ax, vals in c["traits"].items():
            for v in vals:
                taste_traits[ax][v] += w
        # once per show, however many jobs they had on it; executive producers don't shape a show's voice
        names = {p["id"]: p["name"] for p in c["people"] + c["cast"][:4] if p.get("job") != "Executive Producer"}
        for i, name in names.items():
            taste_people[i] += w; people_shows[i] += 1; people_names[i] = name
    for i in taste_people:
        if people_shows[i] < 2:
            taste_people[i] *= 0.5  # one show is a credit, not yet someone you follow
    for x in dropped + ni:
        m = meta(x["media_type"], x["tmdb_id"])
        for ax, vals in infer_traits(m, x["media_type"]).items():
            for v in vals:
                taste_traits[ax][v] -= 1.5
    anchors = sorted(crime, key=weight, reverse=True)

    # candidate pool
    cands = {}
    def add(mt, tid, link):
        k = (mt, tid)
        if k in seen or k in blocked:
            return
        cands.setdefault(k, []).append(link)
    for a in anchors[:40]:
        if not TMDB_KEY:
            break
        for p in [p for p in a["people"] if p["job"] in ("Creator", "Writer", "Showrunner", "Screenplay", "Novel")][:4] + a["cast"][:3]:
            cr = cached(f"person:{p['id']}", lambda: tmdb(f"person/{p['id']}/combined_credits"), max_age_days=30) or {}
            is_cast = p in a["cast"]
            for x in (cr.get("cast") if is_cast else cr.get("crew")) or []:
                g = set(x.get("genre_ids") or [])
                if not g & {CRIME, MYSTERY} or g & OFF_GENRES or x.get("media_type") not in ("tv", "movie"):
                    continue
                if x.get("media_type") == "tv" and is_cast and (x.get("episode_count") or 99) < 3:
                    continue  # guest spots are not a real link
                if not is_cast and x.get("job") not in MAKER_JOBS:
                    continue  # producers and crew are not a real link
                label = "Same actor" if is_cast else "Same director" if x["job"] == "Director" else \
                        "Same creator" if x["job"] in ("Creator", "Showrunner") else "Same writer"
                add(x["media_type"], x["id"], {"type": "credit", "label": label,
                                               "person": p["name"], "from": a["title"], "from_key": a["key"]})
        for r in (meta(a["mt"], a["tmdb_id"]).get("recs") or [])[:8]:
            add(r["mt"], r["id"], {"type": "thread", "label": "Thread", "from": a["title"], "from_key": a["key"]})
    if TMDB_KEY:
        disc = []
        for name in DISCOVER_KEYWORDS:
            kid = cached(f"kwid:{name}", lambda: next((k["id"] for k in (tmdb("search/keyword", query=name) or {}).get("results", [])
                                                      if k["name"].lower() == name), None))
            if kid:
                for mt in ("tv", "movie"):
                    for page in (1, 2):
                        r = cached(f"disc:{mt}:kw{kid}:{page}", lambda: tmdb(f"discover/{mt}", with_keywords=kid,
                                   with_genres=f"{CRIME}|{MYSTERY}", sort_by="vote_average.desc",
                                   **{"vote_count.gte": 15, "vote_count.lte": 2500, "page": page}), max_age_days=7) or {}
                        disc += [(mt, x["id"]) for x in r.get("results", [])]
        for cc in DISCOVER_COUNTRIES:
            for page in (1, 2):
                r = cached(f"disc:tv:cc{cc}:{page}", lambda: tmdb("discover/tv", with_origin_country=cc,
                           with_genres=f"{CRIME}|{MYSTERY}", without_genres="16,10762,10765,10764,99,10766",
                           sort_by="vote_average.desc", **{"vote_count.gte": 10, "vote_count.lte": 2500, "page": page}),
                           max_age_days=7) or {}
                disc += [("tv", x["id"]) for x in r.get("results", [])]
        # recent shows separately, most-watched first: this is the kind he finishes, and sorting by
        # rating alone lets older series crowd them out
        for cc in DISCOVER_COUNTRIES + ["PL", "US"]:
            for lo, hi in (("2013-01-01", "2019-12-31"), ("2020-01-01", "2035-12-31")):
                for page in (1, 2, 3) if cc in ("GB", "AU") else (1, 2):
                    r = cached(f"disc:tv:recent:{cc}:{lo[:4]}:{page}", lambda: tmdb("discover/tv", with_origin_country=cc,
                               with_genres=f"{CRIME}|{MYSTERY}", without_genres="16,10762,10765,10764,99,10766,10767,10763",
                               sort_by="vote_count.desc", page=page, **{"vote_count.gte": 6, "first_air_date.gte": lo,
                               "first_air_date.lte": hi}), max_age_days=7) or {}
                    disc += [("tv", x["id"]) for x in r.get("results", [])]
        for mt, tid in dict.fromkeys(disc):
            add(mt, tid, {"type": "genre", "label": "Same micro-genre", "from": None})
        say(f"micro-genre discovery: {len(set(disc))} titles")
    for key, x in curated.items():
        mt, tid = key.split(":")
        src = next((c for c in library if c.get("title") == x["like"] and c["det"]), {})
        add(mt, int(tid), {"type": "pick", "label": "Picked for you", "from": x["like"], "from_key": src.get("key"), "text": x["why"]})
    for x in wl:
        add(x["media_type"], x["tmdb_id"], {"type": "watchlist", "label": "On your watchlist", "from": x["list"]})
    seed_by_key = {}
    for s in seed:
        if s.get("tmdb_id"):
            seed_by_key[(s["mt"], s["tmdb_id"])] = s
            add(s["mt"], s["tmdb_id"], s.get("anchor") or {"type": "thread", "label": "Thread", "from": "your history"})
    say(f"candidates before filtering: {len(cands)}")

    # rank anchors by how many links → keep the strongest few hundred
    def link_strength(links):
        return sum(50 if l["type"] == "pick" else (1.5 if l["label"] == "Same actor" else 3) if l["type"] == "credit" else 2 if l["type"] == "watchlist" else 1 if l["type"] == "thread" else 0.5
                   for l in links)
    def link_order(l):
        """Who made it says more about a show than who is in it."""
        return {"Picked for you": -1, "Same creator": 0, "Same writer": 0, "Same director": 1, "On your watchlist": 2, "Same actor": 4}.get(
            l.get("label"), 5 if l["type"] == "genre" else 0 if l["type"] == "credit" else 3)
    def tidy(links):
        uniq = {(l.get("person"), l.get("from"), l["type"]): l for l in reversed(links)}
        return sorted(reversed(list(uniq.values())), key=link_order)
    for k in cands:
        cands[k] = tidy(cands[k])
    top = sorted(cands.items(), key=lambda kv: -link_strength(kv[1]))[:2400]
    pool = []
    prefetch([k for k, _ in top])
    for (mt, tid), links in top:
        m = meta(mt, tid)
        if not m.get("title") or m["title"].lower() in also_seen:
            continue
        if m.get("status") in ("Rumored", "Planned", "In Production", "Post Production") and \
                not (m.get("year") and m["year"] <= time.strftime("%Y") and m.get("episodes")):
            continue  # not out yet
        genres = set(m.get("genres") or [])
        if (mt, tid) not in wl_keys and (mt, tid) not in seed_by_key and f"{mt}:{tid}" not in curated:
            if not genres & {CRIME, MYSTERY} or genres & OFF_GENRES:
                continue
            if 35 in genres and re.search(r"slasher|horror|satire|parody|spoof", " ".join(m.get("keywords") or []), re.I):
                continue  # comedy-horror and spoofs are not detective shows
            if not DETECTIVE_RX.search(" ".join(m.get("keywords") or []) + " " + (m.get("overview") or "")):
                continue  # crime-tagged but not about solving anything
            if mt == "tv" and (m.get("episodes") or 0) < 2:
                continue  # single specials
        c = card(mt, tid, m)
        pick = curated.get(c["key"])
        if pick:  # hand-set facts beat the keyword guesses
            c.update(subs=pick["subs"], det=True, cosy=False, pitch=pick["why"], tier=pick["tier"])
            c["traits"]["tone"] = ["Bleak"]
        s = seed_by_key.get((mt, tid), {})
        c.update(links=links[:6], logline=s.get("logline"), why=s.get("why"), caveat=s.get("caveat"),
                 fame_note=s.get("fameNote"), seed_scores=s.get("score"), seed={"watch": s.get("watch")},
                 source="watchlist" if (mt, tid) in wl_keys else "discovery")
        if not c["det"] and not (s and not s.get("offGenre")):
            c["source"] = "offgenre"  # kept for the off-genre shelf, never in Tonight
        if c.get("imdb_id"):
            wanted.add(c["imdb_id"])
        pool.append(c)

    ratings = imdb_ratings(wanted)

    def blend(c):
        sc = c.get("seed_scores") or {}
        imdb = ratings.get(c.get("imdb_id") or "", [None, None])
        parts = [(imdb[0] * 10 if imdb[0] else (sc.get("imdb") or 0) * 10 or None, 40),
                 ((c.get("tmdb_vote") or 0) * 10 if (c.get("tmdb_votes") or 0) >= 20 else sc.get("tmdb"), 20),
                 (sc.get("rt"), 15), (sc.get("mc"), 10), (sc.get("trakt"), 10), (sc.get("lb"), 5)]
        got = [(v, w) for v, w in parts if v]
        return (round(sum(v * w for v, w in got) / sum(w for _, w in got), 1) if got else None,
                imdb[0] or sc.get("imdb"), imdb[1] or sc.get("votes"))

    for c in library + pool:
        c["score"], c["imdb"], c["imdb_votes"] = blend(c)

    # well-known: explicit canon list, or very high IMDb vote counts
    for c in pool:
        v = c.get("imdb_votes") or 0
        if not v:  # no IMDb match: estimate from TMDB vote count (roughly 1 TMDB vote per 40 IMDb votes)
            v = (c.get("tmdb_votes") or 0) * 40
            c["votes_estimated"] = True
        c["fame"] = "canon" if c["title"] in canon or v > 60000 else "known" if v > 20000 else "gem" if v < 8000 else "under-seen"

    # fit against taste profile
    def fit(c):
        f = 0.0
        for ax, vals in c["traits"].items():
            tot = sum(max(x, 0) for x in taste_traits[ax].values()) or 1
            for v in vals:
                f += taste_traits[ax][v] / tot
        return round(f / max(len(c["traits"]), 1), 3)
    # shared people: writers, creators and leads you keep following, weighted by how much you loved their shows
    top_people = max(taste_people.values()) if taste_people else 1
    def people_fit(c):
        ids = {p["id"] for p in (c.get("people") or [])} | {p["id"] for p in (c.get("cast") or [])[:4]}
        hits = sorted(((taste_people[i], people_names[i]) for i in ids if taste_people.get(i, 0) > 0), reverse=True)
        return min(1.0, sum(h[0] for h in hits) / top_people), [h[1] for h in hits[:3]]
    tones = taste_traits["tone"]
    likes_cosy = tones["Warm"] >= 0.15 * (sum(max(x, 0) for x in tones.values()) or 1)
    # what he finishes and what he drops, by length and age. Smoothed so a few shows can't swing it.
    def shape(c):
        e, y = c.get("episodes") or 0, int(c.get("year") or 0)
        return ["len:" + ("8" if e <= 8 else "16" if e <= 16 else "30" if e <= 30 else "long"),
                "era:" + ("old" if y < 2010 else "mid" if y < 2018 else "new")]
    tv = [c for c in crime if c["mt"] == "tv" and not c.get("pre_pmdb") and c.get("progress") is not None]
    kept, tried = Counter(), Counter()
    for c in tv:
        good = c["status"] == "finished" or c["progress"] >= 0.65
        if good or c["progress"] < 0.35 and c["status"] != "watching":
            for b in shape(c) + ["all"]:
                tried[b] += 1; kept[b] += good
    base = (kept["all"] + 1) / (tried["all"] + 2)
    lift = {b: (kept[b] + 4 * base) / (tried[b] + 4) - base for b in tried}
    say("finish rate vs usual: " + ", ".join(f"{b} {v:+.2f}" for b, v in sorted(lift.items()) if b != "all"))
    def shape_fit(c):
        return sum(lift.get(b, 0) for b in shape(c)) / 0.3 if c["mt"] == "tv" else 0
    # only compare against shows he stuck with, never ones he drifted away from
    anchor_cards = [a for a in anchors if (a.get("progress") or 0) >= 0.5][:40]
    def nearest_anchor(c):
        best, bs = None, 0
        for a in anchor_cards:
            sc = 2 * len(set(a.get("subs") or []) & set(c.get("subs") or []))
            sc += sum(len(set(a["traits"].get(ax) or []) & set(c["traits"].get(ax) or [])) for ax in ("case", "lead", "focus", "place"))
            if sc > bs:
                best, bs = a, sc
        return best, bs
    for c in pool:
        c["fit"] = fit(c)
        c["people_fit"], c["people_hits"] = people_fit(c)
        real = [l for l in c["links"] if l["type"] != "genre"]
        c["anchor"] = real[0] if real else None  # links are already strongest first
        actor_only = bool(c["anchor"]) and c["anchor"].get("label") == "Same actor"
        if not c["anchor"] or actor_only or (c["anchor"].get("from") in (None, "your history")):
            a, sc = nearest_anchor(c)
            # a shared actor is only the headline reason when no watched show is a close match in kind
            if a and sc >= (5 if actor_only else 3):
                shared = [n for sid, n, _, _ in SUBGENRES if sid in set(a.get("subs") or []) & set(c.get("subs") or [])]
                c["anchor"] = {"type": "thread", "label": "Thread", "from": a["title"], "from_key": a["key"],
                               "text": ("Both are " + ", ".join(s.lower() for s in shared[:2]) + ".") if shared else None}
            elif c["anchor"] is None:
                c["source"] = "skip"
        # Ratings barely separate the shows he finishes from the ones he drops, so they only nudge.
        # What a show is like, how long it is and how old it is carry the weight.
        label = (c["anchor"] or {}).get("label")
        c["rank"] = round(60 + 0.35 * (min(c["score"] or 66, 85) - 70)
                          + 14 * shape_fit(c) + 25 * c["fit"] + 6 * c["people_fit"]
                          + {1: 16, 2: 11, 3: 6}.get(c.get("tier"), 0)
                          + {"Same creator": 4, "Same writer": 4, "Same director": 2}.get(label, 0)
                          - (3 if c["mt"] == "movie" else 0)
                          - (3 if c["fame"] == "canon" else 0)
                          + {"gem": 2, "under-seen": 1, "known": -1}.get(c["fame"], 0)  # lesser-known first
                          - (8 if c["cosy"] and not likes_cosy else 0), 2)
        if not c.get("tier") and c["source"] == "discovery" and (c["score"] or 0) < (66 if c["mt"] == "movie" else 60):
            c["source"] = "skip"  # weak and with nothing but a loose link to recommend it
    pool = [c for c in pool if c["source"] != "skip"]
    pool.sort(key=lambda c: -c["rank"])

    # brand-new and announced shows. Almost nobody has rated these yet, so nothing here leans on a score:
    # a show has to have a case in its premise and sit as close to his taste as the better half of the pool.
    # Some weeks nothing does, and the page then shows no row.
    def closeness(c):
        """The part of rank that needs no audience: length, age, kind of story, and who made it."""
        label = (c.get("anchor") or {}).get("label")
        return 14 * shape_fit(c) + 25 * c["fit"] + 6 * c["people_fit"] + {"Same creator": 4, "Same writer": 4, "Same director": 2}.get(label, 0)
    fresh = []
    if TMDB_KEY:
        day = lambda n: time.strftime("%Y-%m-%d", time.gmtime(time.time() + n * 86400))
        lo, hi = day(-FRESH_BACK), day(FRESH_AHEAD)
        found = {}
        for cc in DISCOVER_COUNTRIES + ["PL", "US", "AT"]:
            for part, a, b in (("out", lo, day(0)), ("soon", day(1), hi)):
                r = cached(f"disc:tv:fresh:{cc}:{part}", lambda: tmdb("discover/tv", with_origin_country=cc,
                           with_genres=f"{CRIME}|{MYSTERY}", without_genres="16,10762,10765,10764,99,10766,10767,10763",
                           sort_by="popularity.desc", **{"first_air_date.gte": a, "first_air_date.lte": b}), max_age_days=0.8) or {}
                found.update({x["id"]: x.get("first_air_date") for x in r.get("results", [])})
        # announced shows have no date to search by; they surface through the writers and creators he follows
        for (mt, tid), links in cands.items():
            if mt == "tv" and tid not in found and any(l.get("label") in ("Same writer", "Same creator") for l in links):
                m = meta(mt, tid)
                if m.get("status") in ("Planned", "In Production", "Post Production"):
                    found[tid] = None
        bar = sorted(closeness(c) for c in pool if c["mt"] == "tv" and c["source"] == "discovery")
        bar = bar[len(bar) // 2] if bar else 0
        in_pool = {c["key"]: c for c in pool}
        for tid in found:
            if ("tv", tid) in seen or ("tv", tid) in blocked:
                continue
            m = meta("tv", tid, max_age_days=0.8)
            if "first_air" not in m:
                m = meta("tv", tid, max_age_days=0)
            first = m.get("first_air")
            if not m.get("title") or m["title"].lower() in also_seen or len(m.get("overview") or "") < 80 or \
                    (first and not lo <= first <= hi) or m.get("status") == "Canceled":
                continue
            genres = set(m.get("genres") or [])
            text = " ".join(m.get("keywords") or []) + " " + m["overview"]
            if genres & (OFF_GENRES | {35}) or not genres & {CRIME, MYSTERY} or not CASE_RX.search(text) or \
                    NOT_A_CASE.search(text) or CAPER.search(text):
                continue
            if first and first <= day(0) and (m.get("episodes") or 0) < 2:
                continue  # one-off specials
            if (m.get("tmdb_votes") or 0) >= 20 and (m.get("tmdb_vote") or 0) < 6:
                continue  # out long enough for viewers to have turned on it
            m = dict(m, year=m.get("year") or day(0)[:4])  # undated shows are still new ones
            c = dict(in_pool.get(f"tv:{tid}") or card("tv", tid, m))
            if c["cosy"] and not likes_cosy:
                continue
            if not c.get("source"):
                links = [l for l in cands.get(("tv", tid), []) if l["type"] == "credit"]
                c.update(links=links[:6], source="fresh", det=True, fit=fit(c), fame="new", score=None, rank=0)
                c["people_fit"], c["people_hits"] = people_fit(c)
                a, sc = nearest_anchor(c)
                shared = [n for sid, n, _, _ in SUBGENRES if a and sid in set(a.get("subs") or []) & set(c["subs"])]
                # a likeness is only claimed when it can be named
                c["anchor"] = links[0] if links and links[0]["label"] != "Same actor" else \
                    {"type": "thread", "label": "Thread", "from": a["title"], "from_key": a["key"],
                     "text": "Both are " + ", ".join(x.lower() for x in shared[:2]) + "."} if shared and sc >= 5 else None
            c.update(premiere=first, next_ep=m.get("next_ep"), close=round(closeness(c), 2))
            if not first:
                c["year"] = None
            if c["source"] == "fresh" and (c.get("episodes") or 0) < 2:
                c.update(episodes=None, seasons=None)  # TMDB lists one placeholder episode until a run is announced
            if c["close"] >= bar:
                fresh.append(c)
        fresh = sorted(fresh, key=lambda c: -c["close"])[:FRESH_MAX]
        say(f"new and upcoming: {len(found)} found, {len(fresh)} close enough to show: " + ", ".join(c["title"] for c in fresh))

    # one-off stories from long series, and the families of shows that share a detective
    alone = load(D("standalone.json"), {})
    long_runs = [c for c in library + pool if c["key"] in alone and c.get("seasons")]
    if TMDB_KEY:
        with ThreadPoolExecutor(6) as ex:
            guides = list(ex.map(lambda c: show_episodes(c["tmdb_id"], c["seasons"]), long_runs))
        by_imdb = imdb_episode_ratings({c["imdb_id"] for c in long_runs if c.get("imdb_id")})
        for c, guide in zip(long_runs, guides):
            c["stories"] = best_stories(guide or [], by_imdb.get(c.get("imdb_id")) or {}, eps_by_show.get(c["tmdb_id"], set()))
        say(f"standalone episodes: {sum(bool(c['stories']) for c in long_runs)} of {len(long_runs)} long series")

    # micro-genre stats: how much of each you've watched, how many unseen picks wait
    def lib_weight(c):
        return weight(c) if c["det"] else 0
    subs_out = []
    for sid, name, blurb, _ in SUBGENRES:
        mine = [c for c in library if sid in c["subs"] and c["det"]]
        picks = [c for c in pool if sid in c["subs"] and c["source"] in ("discovery", "watchlist")]
        subs_out.append({"id": sid, "name": name, "blurb": blurb, "affinity": round(sum(lib_weight(c) for c in mine), 2),
                         "watched": len(mine), "picks": len(picks),
                         "fit": round(sum(sorted((c["fit"] for c in picks), reverse=True)[:12]) / max(min(len(picks), 12), 1), 3)})
    # micro-genres you haven't watched yet are suggested when their best shows fit your profile
    # as well as the micro-genres you already watch do
    yours = sorted(x["fit"] for x in subs_out if x["watched"])
    bar = yours[len(yours) // 3] if yours else 0
    for x in subs_out:
        x["kind"] = "yours" if x["watched"] else "try" if x["picks"] >= 3 and x["fit"] >= bar else "far"
    subs_out.sort(key=lambda x: (-x["affinity"], -x["fit"]))

    fav = [c["score"] for c in anchors[:15] if c.get("score")]
    out = {
        "synced_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "has_tmdb": bool(TMDB_KEY),
        "fav_baseline": round(sum(fav) / len(fav), 1) if fav else None,
        "axes": TRAIT_AXES,
        "subgenres": subs_out,
        "detectives": load(D("detectives.json"), []),
        "taste": {ax: [[v, round(n, 2)] for v, n in cnt.most_common() if n > 0] for ax, cnt in taste_traits.items()},
        "likes_cosy": likes_cosy,
        "taste_people": [[people_names[p], round(n, 2), people_shows[p]] for p, n in
                         sorted(taste_people.items(), key=lambda x: (-min(people_shows[x[0]], 2), -x[1]))[:12]],
        "anchors": [c["key"] for c in anchors[:30]],
        "library": sorted(library, key=lambda c: c.get("last_watched") or "", reverse=True),
        "pool": pool,
        "fresh": fresh,
        "blocked": [f"{x['media_type']}:{x['tmdb_id']}" for x in dropped + ni],
        "log": log,
    }
    os.makedirs(os.path.join(ROOT, "site"), exist_ok=True)
    json.dump(out, open(os.path.join(ROOT, "site", "data.json"), "w"), separators=(",", ":"))
    reviews = all_reviews([c for c in library + pool if c.get("source") != "offgenre" and c.get("det") is not False])
    json.dump(reviews, open(os.path.join(ROOT, "site", "reviews.json"), "w"), separators=(",", ":"), ensure_ascii=False)
    counts = Counter(r["src"] for v in reviews.values() for r in v)
    say(f"audience reviews: {dict(counts)} across {len(reviews)} titles")
    json.dump({k: v for k, v in cache.items()}, open(D("cache.json"), "w"), separators=(",", ":"))
    say(f"wrote {len(library)} library titles, {len(pool)} candidates")
    json.dump(log, open(os.path.join(ROOT, "site", "sync-log.json"), "w"), indent=1)


main()
