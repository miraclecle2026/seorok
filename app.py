from flask import Flask, jsonify, request, Response
import base64
import io
import re
import urllib.parse
from html import unescape
import requests

app = Flask(__name__)

UA = "Mozilla/5.0"
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": UA})


def _strip_tags(s: str) -> str:
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def _clean_author(raw: str) -> str:
    txt = _strip_tags(raw)
    txt = re.sub(r"\b(저|역|그림|편|감수|지음|옮김|엮음)\b", "", txt)
    txt = re.sub(r"\s*/\s*", " · ", txt)
    txt = re.sub(r"\s*,\s*", ", ", txt)
    txt = re.sub(r"\s+", " ", txt).strip(" ,·/")
    return txt


@app.get("/api/load")
def load():
    return jsonify(ok=True)


@app.get("/api/search")
def search_books():
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify(items=[])
    if len(q) > 80:
        q = q[:80]
    url = "https://www.yes24.com/Product/Search?domain=BOOK&query=" + urllib.parse.quote(q)
    try:
        r = SESSION.get(url, timeout=7)
        if r.status_code != 200:
            return jsonify(items=[], error="검색 응답 오류가 발생했어요.")
        blocks = r.text.split('class="itemUnit"')[1:10]
        items = []
        seen = set()
        for b in blocks:
            gm = re.search(r"/product/goods/(\d+)", b, re.I)
            if not gm:
                continue
            gid = gm.group(1)
            if gid in seen:
                continue
            tm = re.search(r'<a class="gd_name"[^>]*>(.*?)</a>', b, re.S)
            if not tm:
                continue
            title = _strip_tags(tm.group(1))
            if not title:
                continue
            am = re.search(r'class="authPub info_auth"[^>]*>(.*?)</span>', b, re.S)
            pm = re.search(r'class="authPub info_pub"[^>]*>(.*?)</span>', b, re.S)
            dm = re.search(r'class="authPub info_date"[^>]*>(.*?)</span>', b, re.S)
            author = _clean_author(am.group(1)) if am else ""
            publisher = _strip_tags(pm.group(1)) if pm else ""
            pub_date = _strip_tags(dm.group(1)) if dm else ""
            seen.add(gid)
            items.append({
                "id": gid,
                "title": title,
                "author": author,
                "publisher": publisher,
                "pubDate": pub_date,
                "coverUrl": f"api/cover/{gid}",
            })
            if len(items) >= 8:
                break
        return jsonify(items=items)
    except Exception:
        return jsonify(items=[], error="검색 중 네트워크 오류가 발생했어요.")


@app.get("/api/book/<gid>")
def book_detail(gid: str):
    if not re.fullmatch(r"\d{4,12}", gid or ""):
        return jsonify(error="invalid id"), 400
    url = f"https://www.yes24.com/product/goods/{gid}"
    pages = 0
    isbn = ""
    genre = ""
    try:
        r = SESSION.get(url, timeout=7)
        if r.status_code == 200:
            html = r.text
            mp = re.search(r"<td[^>]*>\s*([\d,]+)\s*쪽", html)
            if not mp:
                mp = re.search(r"([\d,]+)\s*쪽", html)
            if mp:
                pages = int(mp.group(1).replace(",", ""))
                if pages > 5000:
                    pages = 0
            mi = re.search(r"97[89]\d{10}", html)
            if mi:
                isbn = mi.group(0)
            # Parse real YES24 bookstore category breadcrumb (first <li> inside infoset_goodsCate)
            mc = re.search(r'<div id="infoset_goodsCate"[^>]*>.*?<ul[^>]*>\s*<li[^>]*>(.*?)</li>', html, re.S)
            if mc:
                cats = [_strip_tags(x) for x in re.findall(r'<a[^>]*>([^<]+)</a>', mc.group(1))]
                cats = [c for c in cats if c and c not in ('국내도서', '외국도서', 'eBook', '중고샵', '판매지수란?') and not c.startswith('#')]
                if cats:
                    genre = ", ".join(cats[:3])
            if not genre:
                mg = re.search(r'<dl class="yesAlertDl"[^>]*>.*?<ul class="yesAlertLi"[^>]*>.*?<a[^>]*>([^<]+)</a>', html, re.S)
                if mg:
                    cand = _strip_tags(mg.group(1))
                    if cand and "판매지수" not in cand and "?" not in cand and len(cand) <= 18:
                        genre = cand
    except Exception:
        pass

    cover_data, dominant_color = _fetch_cover_data_and_color(gid, max_w=600, quality=88)
    spine_data, spine_h_data = _fetch_spine_pair(gid)
    return jsonify(
        id=gid,
        pages=pages,
        isbn=isbn,
        genre=genre,
        coverData=cover_data,
        spineData=spine_data,
        spineHData=spine_h_data,
        dominantColor=dominant_color,
    )


def _fetch_cover_bytes(gid: str):
    for size in ("L", "XL", "M"):
        url = f"https://image.yes24.com/goods/{gid}/{size}"
        try:
            r = SESSION.get(url, timeout=6)
            ct = r.headers.get("Content-Type", "")
            if r.status_code == 200 and r.content and len(r.content) > 800 and "image" in ct:
                return r.content, ct
        except Exception:
            continue
    return None, None


def _extract_dominant_hex(raw: bytes) -> str:
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw)).convert("RGB").resize((48, 48))
        pixels = list(im.getdata())
        # Filter out near-white / near-black pixels to find a tasteful cover accent
        best = None
        best_score = -1.0
        buckets = {}
        for r, g, b in pixels:
            mx, mn = max(r, g, b), min(r, g, b)
            sat = (mx - mn) / float(mx) if mx > 0 else 0.0
            lum = 0.299 * r + 0.587 * g + 0.114 * b
            if lum > 238 or lum < 18:
                continue
            key = (r // 24, g // 24, b // 24)
            cnt, rs, gs, bs, ss = buckets.get(key, (0, 0, 0, 0, 0.0))
            buckets[key] = (cnt + 1, rs + r, gs + g, bs + b, ss + sat)
        for cnt, rs, gs, bs, ss in buckets.values():
            avg_sat = ss / cnt
            score = cnt * (0.45 + avg_sat * 1.8)
            if score > best_score:
                best_score = score
                best = (round(rs / cnt), round(gs / cnt), round(bs / cnt))
        if best:
            return f"#{best[0]:02x}{best[1]:02x}{best[2]:02x}"
    except Exception:
        pass
    return ""


def _fetch_cover_data_and_color(gid: str, max_w: int = 240, quality: int = 74):
    raw, ct = _fetch_cover_bytes(gid)
    if not raw:
        return "", ""
    dom = _extract_dominant_hex(raw)
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw)).convert("RGB")
        if im.width > max_w:
            nh = max(1, int(round(im.height * (max_w / float(im.width)))))
            im = im.resize((max_w, nh), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=quality, optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/jpeg;base64,{b64}", dom
    except Exception:
        if len(raw) <= 65000:
            mime = ct.split(";")[0].strip() if ct else "image/jpeg"
            return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}", dom
        return "", dom


@app.get("/api/cover/<gid>")
def proxy_cover(gid: str):
    if not re.fullmatch(r"\d{4,12}", gid or ""):
        return Response(status=400)
    raw, ct = _fetch_cover_bytes(gid)
    if not raw:
        return Response(status=404)
    return Response(raw, mimetype=ct.split(";")[0].strip(), headers={"Cache-Control": "public, max-age=86400"})


def _fetch_spine_bytes(gid: str):
    for size in ("XL", "L", "M"):
        url = f"https://image.yes24.com/goods/{gid}/SIDE/{size}"
        try:
            r = SESSION.get(url, timeout=6)
            ct = r.headers.get("Content-Type", "")
            if r.status_code == 200 and r.content and len(r.content) > 600 and "image" in ct:
                return r.content, ct
        except Exception:
            continue
    return None, None


def _fetch_spine_pair(gid: str, quality: int = 84):
    raw, ct = _fetch_spine_bytes(gid)
    if not raw:
        return "", ""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw)).convert("RGB")
        if im.height > 800 and im.width > 60:
            nw = max(48, int(round(im.width * (800 / float(im.height)))))
            im = im.resize((nw, 800), Image.LANCZOS)
        elif im.height > 1000:
            nw = max(im.width, int(round(im.width * (1000.0 / im.height))))
            im = im.resize((nw, 1000), Image.LANCZOS)
        buf_v = io.BytesIO()
        im.save(buf_v, format="JPEG", quality=quality, optimize=True)
        b64_v = f"data:image/jpeg;base64,{base64.b64encode(buf_v.getvalue()).decode('ascii')}"
        im_h = im.rotate(90, expand=True)
        buf_h = io.BytesIO()
        im_h.save(buf_h, format="JPEG", quality=quality, optimize=True)
        b64_h = f"data:image/jpeg;base64,{base64.b64encode(buf_h.getvalue()).decode('ascii')}"
        return b64_v, b64_h
    except Exception:
        return "", ""


@app.get("/api/spine/<gid>")
def proxy_spine(gid: str):
    if not re.fullmatch(r"\d{4,12}", gid or ""):
        return Response(status=400)
    raw, ct = _fetch_spine_bytes(gid)
    if not raw:
        return Response(status=404)
    return Response(raw, mimetype=ct.split(";")[0].strip(), headers={"Cache-Control": "public, max-age=86400"})


if __name__ == "__main__":
    app.run()


# --- Standalone web hosting routes (Render / Railway / local) ---
import os
from flask import send_from_directory

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

@app.get("/")
def serve_index():
    return send_from_directory(BASE_DIR, "index.html")

@app.get("/windchime.mp3")
def serve_chime():
    return send_from_directory(BASE_DIR, "windchime.mp3")

@app.get("/icon.png")
def serve_icon():
    return send_from_directory(BASE_DIR, "icon.png")

@app.get("/manifest.json")
def serve_manifest():
    return send_from_directory(BASE_DIR, "manifest.json", mimetype="application/manifest+json")

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))
