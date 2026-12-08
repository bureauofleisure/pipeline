"""Build every post in batches/*.json into finished, hosted slides.

For each post:
  1. validate the card copy (7 lines, all caps, ends on IN A WORD, word from the bank)
  2. download the source photos; drop near-duplicates
  3. grade each with Grade v1.0 and check it; drop any that HOLD
  4. bench the post if fewer than MIN_PHOTOS pass, or if the set does not match in tone
  5. rank the survivors (sharpness, exposure, a calm bottom-left for the cover label),
     unless the batch names a cover
  6. build the slides and export them to docs/posts/<index>/NN.jpg
  7. write docs/posts/<index>/post.json (with alt text), and docs/manifest.json

docs/ is published to GitHub Pages, so every slide gets a public URL that Instagram can fetch.
A post is rebuilt only when its batch entry changes, so re-runs are cheap and safe.
One bad post never stops the others: every failure is caught and recorded.
"""
import glob
import shutil
import hashlib
import io
import math
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

import cv2
import numpy as np
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "grade"))
sys.path.insert(0, HERE)
from atlas_grade import grade, check, check_carousel, export, _crop_45, GRADE_VERSION, HoldForReview  # noqa: E402
import carousel  # noqa: E402
import archive  # noqa: E402

MIN_PHOTOS = 4
MAX_PHOTOS = 6
# How far the photos in one carousel may differ in brightness (L*) and warmth (b*).
# Set wider than the grade module's defaults because one venue has dark bars and bright rooms.
# To be validated on the first real same-venue set.
SET_L_SPREAD = 25.0
SET_B_SPREAD = 12.0
# Quality gate, before grading. No enlarging at all: the 4:5 crop must already be at least
# 1080 x 1350. Soft or heavily compressed photos are rejected too.
MIN_CROP = (1080, 1350)
MIN_SHARPNESS = 60.0       # Laplacian variance at 1080 wide; sharp interiors score well over 100
MAX_BLOCKINESS = 1.35      # JPEG 8-pixel block edges relative to neighbouring pixels
BASE_URL = os.environ.get("PAGES_BASE_URL", "https://bureauofleisure.github.io/pipeline")
UA = "Mozilla/5.0 (compatible; BureauOfLeisureBot/1.0; +https://bureauofleisure.co)"
WORD_BANK = {w.strip().upper() for w in open(os.path.join(ROOT, "build", "word_bank.txt")) if w.strip()}
# BRING lines: the closed bank (APPROVED, RESERVED, CONDITIONAL). Text before any "|" condition note.
BRING_BANK = {l.split("|")[0].strip().upper() for l in open(os.path.join(ROOT, "build", "bring_bank.txt"))
              if l.strip().upper().startswith("BRING ")}


def card_with_bring(p, notes):
    """The card as it posts: the BRING line, when the pick has one from the bank, sits just above IN A WORD."""
    card = list(p.get("card") or [])
    bring = (p.get("bring") or "").strip().upper()
    if not bring:
        return card
    if bring not in BRING_BANK:
        notes.append(f"BRING line not in build/bring_bank.txt, left off: {bring}")
        return card
    return card[:-1] + [bring] + card[-1:]


# ---------------------------------------------------------------- copy
def validate_card(p):
    """Returns a list of problems. Empty means the card is clean."""
    card = p.get("card") or []
    problems = []
    if len(card) != 7:
        problems.append(f"card has {len(card)} lines, needs 7")
    for i, line in enumerate(card, 1):
        if line != line.upper():
            problems.append(f"card line {i} is not all caps")
        if "[" in line or "]" in line:
            problems.append(f"card line {i} still has a placeholder")
        if len(line) > 60:
            problems.append(f"card line {i} is over 60 characters")
    if card:
        if not card[0].startswith(f"{carousel.BRAND} NO. {p.get('index', '')}"):
            problems.append("card line 1 must be the brand and index")
        if not card[-1].startswith("IN A WORD: "):
            problems.append("last card line must be IN A WORD")
        else:
            word = card[-1].replace("IN A WORD: ", "").strip(" .")
            if word != p.get("word", "").upper():
                problems.append("IN A WORD does not match the word field")
            if WORD_BANK and word not in WORD_BANK:
                problems.append(f"'{word}' is not in the word bank")
    reminds = p.get("reminds", "")
    if reminds and len(reminds.split()) > 7:
        problems.append("REMINDS US OF is over six words")
    return problems


# ---------------------------------------------------------------- photos
_LOC_LAST = [0.0]
_START = time.time()
# 2026-11-09: three of five builds hung, two to the 30 minute limit, printing nothing, so nothing published.
# A socket timeout only bounds each read, not the whole file, so a trickling download could run for ever.
# Now: every line of progress is printed as it happens, each file has a hard time limit of its own, and the
# whole build stops starting new downloads after BUILD_BUDGET_S. Posts it did not reach stay as they were
# (or are listed under "pending" in the manifest) and the workflow runs the build again for them.
BUILD_BUDGET_S = int(os.environ.get("BUILD_BUDGET_S", "1080"))     # 18 minutes of a 30 minute job
FILE_LIMIT_S = {"loc": 240, "web": 60}


def say(msg):
    print(f"[{int(time.time() - _START):4d}s] {msg}", flush=True)


class BudgetSpent(Exception):
    """The build has used its time. Not a fault of the post: it is built on the next run."""


def _download(req, limit_s, sock_timeout):
    """Read a whole file with a limit on the total time, not just on each read."""
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=sock_timeout) as r:
        ctype = r.headers.get("Content-Type", "").split(";")[0].strip()
        chunks = []
        while True:
            if time.time() - t0 > limit_s:
                raise TimeoutError(f"download passed {limit_s}s after {sum(map(len, chunks)) // 1000000} MB")
            chunk = r.read1(1 << 18)      # read1 returns what has arrived; read(n) would wait to fill n bytes
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks), ctype


def fetch(src):
    """Returns (image, original bytes, content type). The bytes are kept untouched for the originals archive.
    Library of Congress masters are 20 to 90 MB TIFFs on tile.loc.gov, which answers 429 when they are pulled
    back to back (2026-11-02: TWA lost 4 of 6 photos). Those get a long limit, 4 s between downloads,
    Retry-After honoured, and up to five tries; the HTTP status is kept in the error for the notes."""
    if src.startswith("http"):
        loc = "loc.gov" in src
        req = urllib.request.Request(src, headers={"User-Agent": UA, "Accept": "image/*"})
        last = None
        for attempt in range(5 if loc else 3):
            if time.time() - _START > BUILD_BUDGET_S:
                raise BudgetSpent(f"build budget of {BUILD_BUDGET_S}s spent")
            if loc:
                wait = 4.0 - (time.time() - _LOC_LAST[0])
                if wait > 0:
                    time.sleep(wait)
                _LOC_LAST[0] = time.time()
            t0 = time.time()
            try:
                data, ctype = _download(req, FILE_LIMIT_S["loc" if loc else "web"], 60 if loc else 30)
                img = Image.open(io.BytesIO(data)).convert("RGB")
                say(f"    got {src.rsplit('/', 1)[-1][:60]} {len(data) / 1e6:.1f} MB in {time.time() - t0:.0f}s")
                return img, data, ctype
            except urllib.error.HTTPError as e:
                last = RuntimeError(f"HTTP {e.code}")
                say(f"    try {attempt + 1}: HTTP {e.code} {src.rsplit('/', 1)[-1][:60]}")
                if e.code in (404, 410):
                    break
                ra = e.headers.get("Retry-After") if e.headers else None
                time.sleep(min(int(ra), 120) if ra and ra.isdigit() else (30 * (attempt + 1) if loc else 2 * (attempt + 1)))
            except Exception as e:  # noqa: BLE001
                last = e
                say(f"    try {attempt + 1}: {type(e).__name__} {str(e)[:60]} {src.rsplit('/', 1)[-1][:60]}")
                time.sleep(10 * (attempt + 1) if loc else 2 * (attempt + 1))
        raise last
    data = open(os.path.join(ROOT, src), "rb").read()
    return Image.open(io.BytesIO(data)).convert("RGB"), data, ""


# Hosts whose CDN serves the original JPEG on a cold-cache request, then within about 40 seconds replaces its
# cached copy with a recompressed one (Vary turns to "accept"). Measured on Dezeen 2026-12-08: Bar Bardo col_15
# was 1.53 MB, blockiness 1.26 on the first request and 0.81 MB, blockiness 1.55 on every request after. So a
# preview or watch check that fetched first saw a PASS the build never got (0048 benched three weeks running).
# Checks that run before the build use prime_settled() so they judge the copy the build will receive.
# The build itself does not use this.
RECOMPRESSING_HOSTS = ("dezeen.com",)
SETTLE_S = 60


def recompresses(src):
    host = src.split("/")[2] if src.startswith("http") else ""
    return any(host == h or host.endswith("." + h) for h in RECOMPRESSING_HOSTS)


def prime_settled(urls, fetcher=None):
    """Fetch each URL on a recompressing host once, then wait until its CDN has swapped in the copy later
    requests get. Returns the URLs it primed. Errors are ignored: the real check fetches again and reports them."""
    urls = [u for u in dict.fromkeys(urls) if recompresses(u)]
    if not urls:
        return []
    t0 = time.time()
    for u in urls:
        try:
            (fetcher or fetch)(u)
        except Exception:  # noqa: BLE001
            pass
    wait = SETTLE_S - (time.time() - t0)
    print(f"primed {len(urls)} recompressing-host photos; waiting {max(wait, 0):.0f}s for the CDN copy", flush=True)
    if wait > 0:
        time.sleep(wait)
    return urls


def ahash(img):
    g = np.asarray(img.convert("L").resize((16, 16), Image.LANCZOS), dtype=np.float32)
    return (g > g.mean()).flatten()


def is_duplicate(h, seen, max_bits=12):
    return any(int((h != s).sum()) <= max_bits for s in seen)


# Same view, closer or further (Lewie, 2026-10-21: "the fourth photo is the first again from a closer angle").
# ORB features matched between two photos, then a RANSAC homography: a re-framing of the same viewpoint maps
# cleanly (hundreds of inliers); a genuinely different shot of the same room does not. Calibrated on the built
# posts: different shots topped out at 79 inliers, replicates scored 114 to 478.
SAME_VIEW_INLIERS = 100
_ORB = cv2.ORB_create(3000)
_BF = cv2.BFMatcher(cv2.NORM_HAMMING)


def view_features(img):
    g = np.asarray(img.convert("L"))
    s = 1000 / max(g.shape)
    g = cv2.resize(g, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
    return _ORB.detectAndCompute(g, None)


def same_view_inliers(fa, fb):
    (ka, da), (kb, db) = fa, fb
    if da is None or db is None or len(ka) < 50 or len(kb) < 50:
        return 0
    pairs = [x for x in _BF.knnMatch(da, db, k=2) if len(x) == 2]
    good = [m for m, n in pairs if m.distance < 0.75 * n.distance]
    if len(good) < 15:
        return 0
    A = np.float32([ka[m.queryIdx].pt for m in good])
    B = np.float32([kb[m.trainIdx].pt for m in good])
    _, mask = cv2.findHomography(A, B, cv2.RANSAC, 5.0)
    return int(mask.sum()) if mask is not None else 0


BED_WORDS = re.compile(r"bed(room)?s?\b|guest-?rooms?|suites?\b|sleep|king-?room|queen-?room|bunk|pillow", re.I)


def looks_like_bedroom(src, alt=""):
    """Beds never make the cut. Cheap filter on the filename and any caption the harvest kept."""
    name = src.split("?")[0].rsplit("/", 1)[-1]
    return bool(BED_WORDS.search(name) or BED_WORDS.search(alt or ""))


def measure_keystone(img):
    """Keystone from the grade's lean measurement, so the build and the grade agree on what is tilt."""
    from atlas_grade import measure_lean
    # measure_lean reports converging-upward as negative; fix_keystone expects positive for a narrow top
    return -measure_lean(img)[1]


def fix_keystone(img, deg):
    """Pull the verticals back to vertical and crop away the empty wedges."""
    w, h = img.size
    dx = math.tan(math.radians(abs(deg))) * h / 2.0
    src = np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    if deg > 0:   # top narrower than it should be: push the top corners outward
        dst = np.float32([[-dx, 0], [w + dx, 0], [w, h], [0, h]])
    else:         # bottom narrower
        dst = np.float32([[0, 0], [w, 0], [w + dx, h], [-dx, h]])
    m = cv2.getPerspectiveTransform(src, dst)
    out = cv2.warpPerspective(np.asarray(img.convert("RGB")), m, (w, h), flags=cv2.INTER_LANCZOS4, borderMode=cv2.BORDER_REFLECT)
    crop = int(dx) + 2
    return Image.fromarray(out).crop((crop, 0, w - crop, h))


KEYSTONE_MIN, KEYSTONE_MAX = 0.8, 3.0   # gentle correction only; stronger wide-angle lean is left as shot, never benched


def quality(raw, focal):
    """Returns (ok, reason). Checks the 4:5 crop at output size, never enlarged."""
    crop = _crop_45(raw, focal)
    if crop.size[0] < MIN_CROP[0] or crop.size[1] < MIN_CROP[1]:
        return False, f"too small ({crop.size[0]}x{crop.size[1]} after crop, need {MIN_CROP[0]}x{MIN_CROP[1]})"
    g = np.asarray(crop.resize(MIN_CROP, Image.LANCZOS).convert("L"), dtype=np.float32)
    sharp = cv2.Laplacian(g, cv2.CV_32F).var()
    if sharp < MIN_SHARPNESS:
        return False, f"too soft (sharpness {sharp:.0f}, need {MIN_SHARPNESS:.0f})"
    # blockiness: differences across 8-pixel JPEG block boundaries vs inside blocks
    gs = np.asarray(crop.convert("L"), dtype=np.float32)
    dx = np.abs(np.diff(gs, axis=1))
    at = dx[:, 7::8].mean()
    inside = np.delete(dx, np.s_[7::8], axis=1).mean()
    block = at / max(inside, 1e-6)
    if block > MAX_BLOCKINESS:
        return False, f"compression artifacts (blockiness {block:.2f})"
    return True, ""


def score(img):
    """Higher is better. Measured on the ungraded photo so grain does not count as sharpness."""
    g = np.asarray(img.convert("L"), dtype=np.float32)
    sharp = min(cv2.Laplacian(g, cv2.CV_32F).var() / 400.0, 1.0)
    expo = 1.0 - min(abs(float(np.median(g)) / 255 * 100 - 45) / 45, 1.0)
    h, w = g.shape
    corner = g[int(h * 0.78):, : int(w * 0.6)]
    calm = 1.0 - min(float(corner.std()) / 64.0, 1.0)
    return round(0.45 * sharp + 0.25 * expo + 0.30 * calm, 4)


def alt_text(p):
    return f"{p['place']}, {p['neighborhood']}, {p['city']}. {p.get('alt_hint', 'Interior view.')}"[:1000]


def photos_sig(p):
    """Fingerprint of the photo list. A saved photo order only applies to the photo list it was made against."""
    return hashlib.sha1(json.dumps(p.get("photos", [])).encode()).hexdigest()[:12]


ORDERS_PATH = os.path.join(ROOT, "batches", "orders", "photo_order.json")


def load_orders():
    """Photo orders saved from the review page (drag and drop): {index: {order: [source photo numbers], sig, at}}."""
    try:
        return json.load(open(ORDERS_PATH)).get("orders", {})
    except Exception:  # noqa: BLE001  no file yet, or unreadable: build as usual
        return {}


def entry_hash(p):
    return hashlib.sha1((json.dumps(p, sort_keys=True) + GRADE_VERSION + carousel.LAYOUT_VERSION).encode()).hexdigest()[:12]


# ---------------------------------------------------------------- build
def trim_scan_border(img, max_frac=0.10):
    """Archive scans (Library of Congress negatives) carry the film edge: black rebate bands, notches and
    sometimes a pale sleeve margin. Trim each side while its edge band is near-uniform black or near-white,
    then inset 2.5% more. Only used for archive posts, so a dark bar interior is never cropped."""
    import numpy as np
    g = np.asarray(img.convert("L"), dtype=np.float32)
    h, w = g.shape
    def band(a):   # mostly film black (curved corners and notches allowed), or a blank pale margin
        return (a < 50).mean() > 0.5 or ((a > 238).mean() > 0.9)
    top, bot, left, right = 0, h, 0, w
    while top < h * max_frac and band(g[top, left:right]): top += 1
    while h - bot < h * max_frac and band(g[bot - 1, left:right]): bot -= 1
    while left < w * max_frac and band(g[top:bot, left]): left += 1
    while w - right < w * max_frac and band(g[top:bot, right - 1]): right -= 1
    if (top, bot, left, right) == (0, h, 0, w):
        return img, False
    dx, dy = int(w * 0.025), int(h * 0.025)
    return img.crop((left + dx, top + dy, right - dx, bot - dy)), True


def build_post(p, out_root):
    idx = p["index"]
    out_dir = os.path.join(out_root, "posts", idx)
    done = os.path.join(out_dir, "post.json")
    h = entry_hash(p)
    if os.path.exists(done):
        prev = json.load(open(done))
        if prev.get("entry_hash") == h:
            if prev.get("status") == "BUILT" and archive.configured() and not str(prev.get("archive", "")).startswith(tuple("0123456789")):
                return backfill_archive(p, prev, done)   # slides untouched; originals stored now the bucket exists
            return prev           # unchanged since last build
    result = {"index": idx, "place": p["place"], "status": "BUILT", "notes": [],
              "grade": GRADE_VERSION, "entry_hash": h, "built": time.strftime("%Y-%m-%d"),
              # everything the sheet needs, passed straight through from the batch file
              "edited_at": p.get("edited_at", ""),      # set by the edits job when it applies a request
              "photos_sig": photos_sig(p),               # the review page sends this back with a reorder
              "meta": {k: p.get(k, "") for k in ("neighborhood", "city", "category", "word", "reminds", "credit",
                                                  "designer", "designer_handle", "venue_handle",
                                                  "photographer_handle", "source_handle", "source_url", "bring")}}

    problems = validate_card(p)
    if problems:
        result["status"] = "BENCHED"
        result["notes"] = ["copy: " + x for x in problems]
        return finish(result, out_dir, done)

    say(f"{idx} {p['place']}: building, {len(p.get('photos', []))} source photos")
    graded, seen, originals, views = [], [], [], []
    focal = tuple(p.get("focal", (0.5, 0.5)))
    drop = {int(n) for n in p.get("drop_photos", [])}          # 1-based, set by an edit
    manual_rotate = {int(k): float(v) for k, v in (p.get("rotate") or {}).items()}
    for i, src in enumerate(p["photos"]):
        if i + 1 in drop:
            result["notes"].append(f"photo {i + 1} dropped by edit")
            continue
        if looks_like_bedroom(src):
            result["notes"].append(f"photo {i + 1} skipped: looks like a bedroom")
            continue
        try:
            raw, raw_bytes, raw_type = fetch(src)
        except BudgetSpent:
            raise                       # out of time is not this photo's fault: the post is built next run
        except Exception as e:  # noqa: BLE001  unreachable, blocked, not an image
            result["notes"].append(f"photo {i + 1} could not be fetched ({type(e).__name__}: {str(e)[:40]})")
            continue
        if i + 1 in manual_rotate and manual_rotate[i + 1]:
            raw = raw.rotate(-manual_rotate[i + 1], resample=Image.BICUBIC, expand=False)
            result["notes"].append(f"photo {i + 1} rotated {manual_rotate[i + 1]:+.1f} deg by edit")
        # Library of Congress negative scans only; never other photos. Carol M. Highsmith's photographs are
        # born digital (no film edge): on 0028 a pale sky band read as a sleeve margin and photo 5 lost 5%.
        if p.get("archive") and "loc.gov" in src and "highsm" not in src:
            raw, trimmed = trim_scan_border(raw)
            if trimmed:
                result["notes"].append(f"photo {i + 1} film edge trimmed ({raw.width}x{raw.height})")
        # straighten first (true rotation only), so a rotated wide-angle shot shows its lean clearly
        from atlas_grade import measure_lean, _rotate_fill
        rot0, _ = measure_lean(raw)
        if 0.3 <= abs(rot0) <= 8.0:
            raw = _rotate_fill(raw, rot0)
            result["notes"].append(f"photo {i + 1} straightened {rot0:+.1f} deg")
        ks = measure_keystone(raw)
        if KEYSTONE_MIN <= abs(ks) <= KEYSTONE_MAX:
            raw = fix_keystone(raw, ks)
            result["notes"].append(f"photo {i + 1} keystone corrected {ks:+.1f} deg")
        elif abs(ks) > KEYSTONE_MAX:
            result["notes"].append(f"photo {i + 1} wide-angle lean {ks:+.1f} deg left as shot")
        hs = ahash(raw)
        if is_duplicate(hs, seen):
            result["notes"].append(f"photo {i + 1} is a near-duplicate, dropped")
            continue
        seen.append(hs)
        vf = view_features(raw)
        twin = next((n for n, f in views if same_view_inliers(vf, f) >= SAME_VIEW_INLIERS), None)
        if twin:
            result["notes"].append(f"photo {i + 1} repeats photo {twin} from a closer or further angle, dropped")
            continue
        views.append((i + 1, vf))
        ok, why = quality(raw, focal)
        if not ok:
            result["notes"].append(f"photo {i + 1} rejected: {why}")
            continue
        try:
            img = grade(raw, focal=focal, seed=i)
        except HoldForReview as e:
            result["notes"].append(f"photo {i + 1} held: {e}")
            continue
        rep = check(img)
        if rep["status"] != "PASS":
            result["notes"].append(f"photo {i + 1} {rep['status']}")
            continue
        pre = _crop_45(raw, focal).resize((1080, 1350), Image.LANCZOS)
        graded.append({"i": i, "score": score(pre), "img": img, "report": rep})
        # every photo that passes the gate is archived at source resolution, used in the carousel or not
        originals.append({"n": i + 1, "url": src, "bytes": raw_bytes, "content_type": raw_type,
                          "width": raw.size[0], "height": raw.size[1], "used_as_slide": False})

    if len(graded) < MIN_PHOTOS:
        result["status"] = "BENCHED"
        result["notes"].append(f"only {len(graded)} photos passed, need {MIN_PHOTOS}")
        return finish(result, out_dir, done)

    cover = p.get("cover")            # 1-based index into p["photos"], set by the weekly review
    graded.sort(key=lambda g: g["score"], reverse=True)
    if cover:
        chosen = [g for g in graded if g["i"] == cover - 1]
        if chosen:
            graded = chosen + [g for g in graded if g["i"] != cover - 1]
        else:
            result["notes"].append(f"named cover (photo {cover}) did not pass; best scoring photo used")
    # a photo order dragged into place on the review page beats both the score and the named cover
    rec = p.get("photo_order")
    if rec:
        result["order_at"] = rec.get("at", "")       # the sheet compares this stamp to know the reorder has landed
        if rec.get("sig") and rec["sig"] != result["photos_sig"]:
            result["notes"].append("photo order from review ignored: the photo list changed since it was set")
        else:
            order = [int(n) for n in rec.get("order", [])]
            pos = {n: k for k, n in enumerate(order)}
            graded.sort(key=lambda g: (0, pos[g["i"] + 1]) if g["i"] + 1 in pos else (1, -g["score"]))
            passed = {g["i"] + 1 for g in graded}
            absent = [n for n in order if n not in passed]
            result["notes"].append("photo order set in review: " + ", ".join(map(str, order)))
            if absent:
                result["notes"].append("ordered photos that did not pass this time: " + ", ".join(map(str, absent)))
    graded = graded[:MAX_PHOTOS]

    # the set must hang together in tone: drop the odd one out (never the cover) until it does
    while check_carousel([g["report"] for g in graded], SET_L_SPREAD, SET_B_SPREAD) != "PASS" and len(graded) > MIN_PHOTOS:
        Ls = [g["report"]["median_L"] for g in graded]
        bs = [g["report"]["warmth_b"] for g in graded]
        mL, mb = float(np.median(Ls)), float(np.median(bs))
        dist = [abs(L - mL) / SET_L_SPREAD + abs(b - mb) / SET_B_SPREAD for L, b in zip(Ls, bs)]
        dist[0] = -1                       # keep the cover
        drop = int(np.argmax(dist))
        result["notes"].append(f"photo {graded[drop]['i'] + 1} dropped: did not match the set")
        graded.pop(drop)
    match = check_carousel([g["report"] for g in graded], SET_L_SPREAD, SET_B_SPREAD)
    if match != "PASS":
        result["status"] = "BENCHED"
        result["notes"].append(match)
        return finish(result, out_dir, done)

    photos = [g["img"] for g in graded]
    place_line = f"{p['place']}. {p['neighborhood']}."
    card = card_with_bring(p, result["notes"])
    slides = carousel.build(photos, idx, place_line, p["word"], p.get("reminds", ""), card, p.get("credit", ""))
    os.makedirs(out_dir, exist_ok=True)
    # a post carries only the slides of its latest build: clear the old ones first (a shorter rebuild once left
    # the previous card behind as a stale last slide)
    for old in glob.glob(os.path.join(out_dir, "[0-9][0-9].jpg")):
        os.remove(old)
    urls = []
    for n, s in enumerate(slides, 1):
        name = f"{n:02d}.jpg"
        export(s, os.path.join(out_dir, name))
        # ?v= changes with every rebuild, so browsers and the review page never show a cached old slide
        urls.append(f"{BASE_URL}/posts/{idx}/{name}?v={h}")
    result["slides"] = urls
    used = {g["i"] + 1 for g in graded}
    for o in originals:
        o["used_as_slide"] = o["n"] in used
    say(f"{idx}: {len(urls)} slides written; storing {len(originals)} originals")
    result["archive"] = archive.store(idx, {"place": p["place"], "neighborhood": p.get("neighborhood", ""), "city": p.get("city", ""),
                                            "designer": p.get("designer", ""), "credit": p.get("credit", ""),
                                            "source_url": p.get("source_url", ""), "licence": p.get("licence", "")}, originals)
    result["cover_source_photo"] = graded[0]["i"] + 1
    # which source photo (1-based, as listed in the batch) sits behind each photo slide, so a review can name a cover
    result["slide_sources"] = [g["i"] + 1 for g in graded]
    result["caption_card"] = "\n".join(card)
    result["alt_text"] = alt_text(p)
    return finish(result, out_dir, done)


def backfill_archive(p, prev, done):
    """A post built before the archive existed (or when it failed): fetch the source photos that made its slides
    and store them untouched. Never rebuilds or changes the slides, so an approved post cannot be disturbed."""
    used = set(prev.get("slide_sources") or [])
    originals = []
    for i, src in enumerate(p["photos"]):
        if used and i + 1 not in used:
            continue
        try:
            raw, raw_bytes, raw_type = fetch(src)
        except BudgetSpent:
            return prev                 # slides are fine as they are; the originals are stored on a later run
        except Exception:  # noqa: BLE001  a vanished source is noted in the status, not fatal
            continue
        originals.append({"n": i + 1, "url": src, "bytes": raw_bytes, "content_type": raw_type,
                          "width": raw.size[0], "height": raw.size[1], "used_as_slide": True})
    if not originals:
        prev["archive"] = "backfill failed: no source photo reachable"
    else:
        status = archive.store(p["index"], {"place": p["place"], "neighborhood": p.get("neighborhood", ""), "city": p.get("city", ""),
                                            "designer": p.get("designer", ""), "credit": p.get("credit", ""),
                                            "source_url": p.get("source_url", ""), "licence": p.get("licence", "")}, originals)
        missing = len(used) - len(originals) if used else 0
        prev["archive"] = status + (f" (backfill; {missing} source photos no longer reachable)" if missing > 0 else " (backfill)")
    json.dump(prev, open(done, "w"), indent=2)
    return prev


def finish(result, out_dir, done):
    os.makedirs(out_dir, exist_ok=True)
    json.dump(result, open(done, "w"), indent=2)
    return result


def main():
    out_root = os.path.join(ROOT, "docs")
    os.makedirs(out_root, exist_ok=True)
    open(os.path.join(out_root, ".nojekyll"), "w").close()
    # the public link page and the profile seal live at the site root, next to the posts
    site = os.path.join(os.path.dirname(os.path.abspath(__file__)), "site")
    shutil.copy(os.path.join(site, "index.html"), os.path.join(out_root, "index.html"))
    # privacy policy URL is set in the Meta app (App settings > Basic); keep it at this path
    shutil.copy(os.path.join(site, "privacy.html"), os.path.join(out_root, "privacy.html"))
    shutil.copy(os.path.join(ROOT, "brand", "avatar.jpg"), os.path.join(out_root, "avatar.jpg"))
    posts = []
    orders = load_orders()
    # An index can appear in more than one batch (a benched post carried into the next week). Build it once,
    # from the latest batch: building both made duplicate manifest rows and rebuilt the same folder twice a run.
    entries = {}
    for path in sorted(glob.glob(os.path.join(ROOT, "batches", "*.json"))):
        try:
            batch = json.load(open(path))["posts"]
        except Exception as e:  # noqa: BLE001
            print(f"SKIPPED {os.path.basename(path)}: cannot read ({e})")
            continue
        for p in batch:
            entries.pop(str(p.get("index", "")), None)
            entries[str(p.get("index", ""))] = p
    pending = []
    for p in entries.values():
        if str(p.get("index", "")) in orders:
            p = dict(p, photo_order=orders[str(p["index"])])   # part of the entry hash, so a reorder rebuilds
        try:
            posts.append(build_post(p, out_root))
        except BudgetSpent as e:
            # Out of time, not a bad post. Nothing is written for it, so its hash is not marked as built:
            # the last good build (if any) stays in the manifest and the next run builds it.
            idx = str(p.get("index", "?"))
            pending.append(idx)
            say(f"{idx}: not built this run ({e})")
            done = os.path.join(out_root, "posts", idx, "post.json")
            if os.path.exists(done):
                posts.append(json.load(open(done)))
        except Exception as e:  # noqa: BLE001  one bad post must not stop the rest
            idx = p.get("index", "?")
            r = {"index": idx, "place": p.get("place", "?"), "status": "ERROR",
                 "notes": [f"{type(e).__name__}: {e}"], "entry_hash": entry_hash(p)}
            posts.append(finish(r, os.path.join(out_root, "posts", str(idx)),
                                os.path.join(out_root, "posts", str(idx), "post.json")))
    json.dump({"generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "pending": pending,
               "seconds": int(time.time() - _START), "posts": posts},
              open(os.path.join(out_root, "manifest.json"), "w"), indent=2)
    for r in posts:
        print(r["index"], r["status"], len(r.get("slides", [])), "slides", "; ".join(r["notes"]), flush=True)
    # the workflow reads this to run the build again for what was left
    open(os.path.join(ROOT, ".build_pending"), "w").write(",".join(pending))
    say(f"done: {len(posts)} posts in the manifest, {len(pending)} left for the next run" + (f" ({', '.join(pending)})" if pending else ""))


if __name__ == "__main__":
    main()
