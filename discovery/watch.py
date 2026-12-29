"""The watch list: places we want but cannot yet photograph to standard.

`watch.py add <manifest.json>`  after a build: every post benched only for photo reasons (too small,
                                 too few passed) goes on the list with its place, studio, photographer
                                 and source, unless a person already decided otherwise.
`watch.py check`                 weekly: for each watched place, look again at the pages where full-size
                                 photos would appear (the venue site, the studio's site, the photographer's
                                 site, any source we have for them) and count images that could pass the
                                 gate. Writes watch_report.json. READY items have four or more.

Nobody is emailed. The system waits, and looks again every Monday.
"""
import json
import os
import re
import sys
import time
import html
from urllib.parse import urljoin

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import harvest as hv  # noqa: E402

WATCH = os.path.join(HERE, "watchlist.json")
PHOTO_REASON = re.compile(r"too small|only \d+ photos? passed|could not be fetched", re.I)
MIN_WIDE = 1800


def _gate():
    """The build's own photo gate (size after the 4:5 crop, sharpness, compression). READY used to count image
    URLs by width hint alone, so Focacha, Hausu and Sisters showed READY with photos that could never build."""
    try:
        root = os.path.dirname(HERE)
        sys.path.insert(0, os.path.join(root, "build"))
        sys.path.insert(0, os.path.join(root, "grade"))
        import build_posts  # noqa: E402
        from build_posts import quality, fetch  # noqa: E402
        build_posts.BUILD_BUDGET_S = 10 ** 9   # the build's time budget is for the build; each file is still time-limited
        return quality, fetch
    except Exception as e:  # noqa: BLE001
        print("watch: gate unavailable, counting by width only:", e)
        return None, None


def load():
    return json.load(open(WATCH)) if os.path.exists(WATCH) else {"items": []}


def save(d):
    json.dump(d, open(WATCH, "w"), indent=1, ensure_ascii=False)


def batch_entry(index):
    import glob
    for path in glob.glob(os.path.join(ROOT, "batches", "*.json")):
        for p in json.load(open(path)).get("posts", []):
            if str(p.get("index")) == str(index):
                return p
    return {}


def add(manifest_path):
    m = json.load(open(manifest_path))
    d = load()
    have = {it["index"] for it in d["items"]}
    built = {p["index"] for p in m.get("posts", []) if p.get("status") == "BUILT"}
    for it in d["items"]:
        if it["index"] in built and it["status"] not in ("DONE", "DROPPED"):
            it["status"] = "DONE"   # benched once, built since: nothing left to wait for
    added = 0
    for p in m.get("posts", []):
        if p.get("status") != "BENCHED" or p["index"] in have:
            continue
        notes = " ; ".join(p.get("notes", []))
        if not PHOTO_REASON.search(notes):
            continue
        b = batch_entry(p["index"])
        meta = p.get("meta", {})
        d["items"].append({
            "index": p["index"], "place": p["place"], "city": meta.get("city", b.get("city", "")),
            "designer": meta.get("designer", b.get("designer", "")), "credit": meta.get("credit", b.get("credit", "")),
            "source_url": meta.get("source_url", b.get("source_url", "")),
            "pages": [], "added": time.strftime("%Y-%m-%d"), "reason": notes[:300], "status": "WATCHING", "last_check": None, "ready_photos": 0,
        })
        added += 1
    save(d)
    print(f"watch add: {added} new, {len(d['items'])} watching")


def pages_for(item, sources):
    """Where full-size photos of this place would turn up."""
    pages = list(item.get("pages", []))
    names = [item.get("designer", ""), item.get("credit", "")]
    for s in sources:
        if s.get("disabled") or not s.get("url"):
            continue
        for n in names:
            if n and hv_slug(n) and hv_slug(n) in hv_slug(s["name"]) or (n and hv_slug(s["name"]) in hv_slug(n)):
                pages.append(s["url"])
    if item.get("source_url"):
        pages.append(item["source_url"])
    return list(dict.fromkeys(pages))


def hv_slug(n):
    return re.sub(r"[^a-z0-9]", "", n.lower())


def place_words(item):
    return [w for w in re.findall(r"[a-z]{4,}", item["place"].lower()) if w not in ("hotel", "bar", "restaurant", "cafe", "the", "club", "house")]


PLACE_TYPES = {"hotel", "room", "rooms", "restaurant", "cafe", "club", "house", "estate", "tavern", "taverna",
               "lounge", "grill", "kitchen", "bistro", "diner", "lodge", "resort", "baths", "garden", "gardens",
               "hall", "motel", "suites", "bakery", "brasserie", "trattoria", "osteria", "cantina", "pool"}


def name_tokens(text):
    """Words in a file name or URL path, split at separators and camelCase: MarcRose_CasaLoma_Part2 ->
    marc rose casa loma part 2."""
    return [t.lower() for t in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", text)]


def names_other_place(text, item):
    """True when a file name or link names a different place that shares a word with this one: for Casa Cody,
    'MarcRose_CasaLoma_Part2_10049' or '/casa-loma' (2026-12-15: Casa Cody went READY on five Casa Loma
    files because 'casa' matched). Only judged where the place's own name continues after the shared word."""
    place = re.findall(r"[a-z]+", item.get("place", "").lower())
    toks = name_tokens(text)
    for a, b in zip(place, place[1:]):
        if len(a) < 4 or len(b) < 4 or b in PLACE_TYPES:
            continue   # 'Penrose Room', 'Commodore Perry Estate': files often drop the type word
        for i, t in enumerate(toks[:-1]):
            nxt = toks[i + 1]
            if t == a and nxt.isalpha() and nxt != b and len(nxt) >= 3:
                return True
    return False


GENERIC = {"landing", "hero", "home", "homepage", "cover", "banner", "header", "bg", "background", "slide",
           "slider", "main", "featured", "feature", "thumb", "thumbnail", "final", "copy", "image", "img", "v",
           "png", "jpg", "jpeg", "webp", "gif", "format", "w"}


def generic_stem(url):
    """True for a file name made only of numbers and generic web words: '1.png', 'landing-01.png',
    'HERO_V6.1.png'. Camera names such as IMG_1234 count too."""
    toks = name_tokens(url.split("?")[0].rsplit("/", 1)[-1])
    return bool(toks) and all(t.isdigit() or t in GENERIC for t in toks)


def drop_generic(found, words):
    """When some candidates name the place in their file name (Sisters_021.JPG, bavel-05.jpeg), the ones named
    only '1.png' or 'landing-01.png' are the studio's landing images from other projects (2026-12-28 review:
    Sisters and Bavel went READY on two such files each). Pages where no file names the place are untouched."""
    def named(u):
        return any(w in u.split("?")[0].rsplit("/", 1)[-1].lower() for w in words)
    if not any(named(u) for u in found):
        return found
    return {u: v for u, v in found.items() if named(u) or not generic_stem(u)}


def check():
    d = load()
    sources = json.load(open(os.path.join(HERE, "sources.json")))["sources"]
    report = []
    try:   # the sheet's verdicts: a KILLED post is not waited for; one already live or approved is done
        sheet = json.load(open(os.path.join(HERE, "statuses.json")))["rows"]
    except Exception:  # noqa: BLE001
        sheet = {}
    for it in d["items"]:
        verdict = (sheet.get(it["index"]) or {}).get("status", "")
        if verdict == "KILLED" and it["status"] not in ("DONE", "DROPPED"):
            it["status"] = "DROPPED"; it["reason"] = (it.get("reason", "") + " ; killed on the sheet")[-300:]
        elif verdict in ("APPROVED", "SCHEDULED", "POSTED", "LIVE") and it["status"] not in ("DONE", "DROPPED"):
            it["status"] = "DONE"
        if it["status"] in ("DONE", "DROPPED"):
            continue
        words = place_words(it)
        found = {}
        for page_url in pages_for(it, sources)[:8]:
            try:
                page = hv.get(page_url)
            except Exception:  # noqa: BLE001
                continue
            # follow one level of internal links that mention the place
            hits = [page_url]
            for m in re.finditer(r'href=["\']([^"\'#?]+)', page):
                u = urljoin(page_url, html.unescape(m.group(1)))
                if any(w in u.lower() for w in words) and u not in hits and not names_other_place(u.split("?")[0], it):
                    hits.append(u)
            for u in hits[:4]:
                try:
                    body = page if u == page_url else hv.get(u)
                except Exception:  # noqa: BLE001
                    continue
                low = body.lower()
                if not any(w in low for w in words):
                    continue
                for ph in hv.images_from(body, u):
                    fu = hv.fullsize(ph["url"], "")
                    w = ph["width_hint"] or (2500 if "format=2500w" in fu else 0)
                    stem = fu.split("?")[0].rsplit("/", 1)[-1].lower()
                    if re.search(r"(favicon|logo|icon|sprite|avatar)", stem):
                        continue  # site furniture, not photographs of the place
                    if names_other_place(fu.split("?")[0].rsplit("/", 1)[-1], it):
                        continue  # a different project's file on the same site
                    if w >= MIN_WIDE:
                        found[fu] = w
                time.sleep(0.3)
        found = drop_generic(found, words)
        it["last_check"] = time.strftime("%Y-%m-%d")
        it["ready_photos"] = len(found)
        cands = sorted(found)[:20]
        quality, fetch = _gate()
        if quality and cands:
            passed, why = [], {}
            try:   # judge Dezeen photos on the recompressed copy the build will get, not the first-fetch original
                from build_posts import prime_settled  # noqa: E402
                prime_settled(cands[:12], fetcher=fetch)
            except Exception as e:  # noqa: BLE001
                print("watch: could not prime recompressing hosts:", e)
            for u in cands[:12]:
                try:
                    img, _, _ = fetch(u)
                    ok, reason = quality(img, (0.5, 0.5))
                except Exception as e:  # noqa: BLE001
                    ok, reason = False, f"fetch {type(e).__name__}"
                (passed.append(u) if ok else why.__setitem__(u, reason))
            it["gate_failures"] = {k[-60:]: v for k, v in list(why.items())[:8]}
            cands = passed
            found = {u: found[u] for u in passed}
            it["ready_photos"] = len(found)
        it["candidate_photos"] = cands
        if len(found) >= 4:
            it["status"] = "READY"
        elif it["status"] == "READY":
            it["status"] = "WATCHING"   # READY is re-earned every check; it was sticky before 2026-11-02
        report.append({"index": it["index"], "place": it["place"], "status": it["status"], "ready_photos": len(found)})
    save(d)
    json.dump({"checked": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "items": report},
              open(os.path.join(HERE, "watch_report.json"), "w"), indent=1)
    for r in report:
        print("watch:", r["index"], r["place"], r["status"], r["ready_photos"])


if __name__ == "__main__":
    if sys.argv[1] == "add":
        add(sys.argv[2])
    elif sys.argv[1] == "check":
        check()
