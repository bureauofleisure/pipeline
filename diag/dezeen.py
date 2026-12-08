"""One-off: what does Dezeen's CDN serve the build, and does it vary between requests?"""
import io, time, urllib.request
import numpy as np
from PIL import Image
UA = "Mozilla/5.0 (compatible; BureauOfLeisureBot/1.0; +https://bureauofleisure.co)"
B = "https://static-2026.dezeen.com/uploads/2026/10/bar-bardo-nm3-milan-cocktail-listening-bar-interior_dezeen_2364_col_"
URLS = [B + s + ".jpg" for s in ("15", "5-1", "7-1", "19", "12")]
HDRS = {"img": {"Accept": "image/*"}, "jpeg": {"Accept": "image/jpeg"}, "any": {"Accept": "*/*"}, "none": {}}
def block(data):
    g = np.asarray(Image.open(io.BytesIO(data)).convert("L"), dtype=np.float32)
    dx = np.abs(np.diff(g, axis=1)); at = dx[:, 7::8].mean(); ins = np.delete(dx, np.s_[7::8], axis=1).mean()
    return at / max(ins, 1e-6)
for rnd in range(3):
    for u in URLS:
        for k, h in HDRS.items():
            req = urllib.request.Request(u, headers={"User-Agent": UA, **h})
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    d = r.read(); hd = r.headers
                    keep = {x: hd.get(x) for x in ("Content-Type", "Server", "CF-Cache-Status", "X-Cache", "Age", "Via", "X-Served-By", "Last-Modified", "ETag", "Vary", "Content-Encoding", "X-Optimized", "cf-polished", "X-Cache-Hits")}
                    keep = {a: b for a, b in keep.items() if b}
                    print(f"r{rnd} {u[-12:]} {k:5} {len(d)/1e6:.2f}MB block {block(d):.2f} {Image.open(io.BytesIO(d)).size} {keep}", flush=True)
            except Exception as e:
                print(f"r{rnd} {u[-12:]} {k:5} ERROR {e}", flush=True)
            time.sleep(0.5)
    time.sleep(20)
