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
    # aladin_spine_hooked
    if not spine_data:
        _araw = _fetch_aladin_spine_bytes(
            locals().get("title") or request.args.get("title", ""),
            locals().get("author") or request.args.get("author", ""),
            locals().get("isbn") or request.args.get("isbn", ""),
        )
        if _araw:
            spine_data, spine_h_data = _encode_spine_pair(_araw)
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
        # Reject YES24 "이미지 준비중" placeholder images (HTTP 200, >=93% near-white)
        _chk = im.resize((48, 48))
        _px = list(_chk.getdata())
        if sum(1 for c in _px if c[0] > 235 and c[1] > 235 and c[2] > 235) / len(_px) >= 0.93:
            return "", ""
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




def _fetch_aladin_spine_bytes(title: str, author: str = "", isbn: str = ""):
    import urllib.parse
    queries = []
    if isbn:
        queries.append(re.sub(r"[^0-9X]", "", str(isbn)))
    t = re.sub(r"\s+", " ", str(title or "")).strip()
    a = re.split(r"[·,/]", str(author or ""))[0].strip()
    if t and a:
        queries.append(f"{t} {a}")
    if t:
        queries.append(t)
    for q in queries:
        if not q:
            continue
        try:
            url = "https://www.aladin.co.kr/search/wsearchresult.aspx?SearchTarget=Book&SearchWord=" + urllib.parse.quote(q)
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            html = urllib.request.urlopen(req, timeout=6).read().decode("utf-8", "ignore")
            m = re.search(r'https://image\.aladin\.co\.kr/product/(\d+)/(\d+)/cover[^/"\x27\s]*/([a-zA-Z0-9]+)_[0-9a-zA-Z]+\.jpg', html)
            if not m:
                continue
            p1, p2, code = m.group(1), m.group(2), m.group(3)
            for folder in ("spine", "spineflip"):
                su = f"https://image.aladin.co.kr/product/{p1}/{p2}/{folder}/{code}_d.jpg"
                try:
                    sr = urllib.request.urlopen(urllib.request.Request(su, headers={"User-Agent": "Mozilla/5.0"}), timeout=5)
                    raw = sr.read()
                    if len(raw) > 1500:
                        return raw
                except Exception:
                    continue
        except Exception:
            continue
    return None

def _encode_spine_pair(raw: bytes, quality: int = 84):
    from PIL import Image
    im = Image.open(io.BytesIO(raw)).convert("RGB")
    _chk = im.resize((48, 48))
    _px = list(_chk.getdata())
    if sum(1 for c in _px if c[0] > 235 and c[1] > 235 and c[2] > 235) / len(_px) >= 0.93:
        return "", ""
    if im.height > 800 and im.width > 60:
        nw = max(48, int(round(im.width * (800 / float(im.height)))))
        im = im.resize((nw, 800), Image.LANCZOS)
    elif im.height > 1000:
        nw = max(im.width, int(round(im.width * (1000.0 / im.height))))
        im = im.resize((nw, 1000), Image.LANCZOS)
    buf_v = io.BytesIO()
    im.save(buf_v, format="JPEG", quality=quality, optimize=True)
    im_h = im.rotate(90, expand=True)
    buf_h = io.BytesIO()
    im_h.save(buf_h, format="JPEG", quality=quality, optimize=True)
    return (
        "data:image/jpeg;base64," + base64.b64encode(buf_v.getvalue()).decode("ascii"),
        "data:image/jpeg;base64," + base64.b64encode(buf_h.getvalue()).decode("ascii"),
    )

@app.get("/api/spine/<gid>")
def proxy_spine(gid: str):
    if not re.fullmatch(r"\d{4,12}", gid or ""):
        return Response(status=400)
    raw, ct = _fetch_spine_bytes(gid)
    if not raw:
        return Response(status=404)
    return Response(raw, mimetype=ct.split(";")[0].strip(), headers={"Cache-Control": "public, max-age=86400"})




_AUTHOR_CACHE = {}

_WP_UA = "SeorokBookLog/1.0 (personal reading log; https://github.com/miraclecle2026/seorok)"

import json as _json_mod
def _fetch_json(url, timeout=5):
    req = urllib.request.Request(url, headers={"User-Agent": _WP_UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return _json_mod.loads(r.read().decode("utf-8"))

def _lookup_author_meta(raw_name):
    name = re.split(r'[·,/]', str(raw_name or ''))[0].strip()
    name = re.sub(r'\s*(지음|글|저|엮음|옮김|역)$', '', name).strip()
    if not name:
        return {"name": "", "label": ""}
    if name in _AUTHOR_CACHE:
        return _AUTHOR_CACHE[name]
    nat, years, gender, qid = "", "", "", ""
    extract = ""

    # 1) Single MediaWiki Action API query for name + disambiguations (avoids REST 429)
    try:
        titles = "|".join([name + " (소설가)", name + " (작가)", name])
        q = urllib.parse.urlencode({
            "action": "query", "titles": titles,
            "prop": "extracts|pageprops", "exintro": "1", "explaintext": "1",
            "redirects": "1", "format": "json",
        })
        d = _fetch_json("https://ko.wikipedia.org/w/api.php?" + q)
        pages = list((d.get("query", {}).get("pages") or {}).values())
        author_kw = ("작가", "소설가", "시인", "저술가", "철학자", "학자", "기자", "번역가", "수필가", "에세이스트", "문필가", "교수", "과학자")
        best = None
        for pg in pages:
            if pg.get("pageid", -1) in (-1, None):
                continue
            ex = str(pg.get("extract") or "")
            if any(k in ex for k in author_kw) and "다음과 같다" not in ex[:60]:
                best = pg
                break
        if best is None:
            for pg in pages:
                if pg.get("pageid", -1) not in (-1, None) and pg.get("extract"):
                    best = pg
                    break
        if best:
            extract = str(best.get("extract") or "")
            qid = str((best.get("pageprops") or {}).get("wikibase_item") or "")
    except Exception:
        pass

    # 2) Fallback: ko.wikipedia search for variant spellings (e.g. J. M. 쿳시 -> 존 맥스웰 쿳시)
    if not qid or not extract or "다음과 같다" in extract[:60]:
        try:
            sq = urllib.parse.urlencode({
                "action": "query", "list": "search",
                "srsearch": name + " 작가", "srlimit": "3", "format": "json",
            })
            sd = _fetch_json("https://ko.wikipedia.org/w/api.php?" + sq)
            hits = sd.get("query", {}).get("search") or []
            if hits:
                top_title = hits[0].get("title", "")
                if top_title:
                    q2 = urllib.parse.urlencode({
                        "action": "query", "titles": top_title,
                        "prop": "extracts|pageprops", "exintro": "1", "explaintext": "1",
                        "redirects": "1", "format": "json",
                    })
                    d2 = _fetch_json("https://ko.wikipedia.org/w/api.php?" + q2)
                    for pg in (d2.get("query", {}).get("pages") or {}).values():
                        if pg.get("pageid", -1) not in (-1, None):
                            extract = str(pg.get("extract") or "")
                            qid = str((pg.get("pageprops") or {}).get("wikibase_item") or "")
                            break
        except Exception:
            pass

    # Parse birth/death years from extract
    m_yd = re.search(r'(\d{4})년[^\d]{0,26}[~\-–—]\s*(\d{4})년', extract)
    if m_yd:
        years = f"{m_yd.group(1)}–{m_yd.group(2)}"
    else:
        m_yb = re.search(r'(\d{4})년\s*(?:\([^)]*\)\s*)?(?:\d{1,2}월\s*(?:\d{1,2}일)?)?\s*[~\-–—]', extract)
        if m_yb:
            years = f"{m_yb.group(1)}–"

    # Parse nationality from extract
    m_nat = re.search(r'(?:은|는|이다\.|,)\s*([가-힣]{2,10})의\s*(?:소설가|작가|시인|저술가|철학자|역사가|저널리스트|기자|수필가|에세이스트|교수|학자|문필가|과학자)', extract)
    if not m_nat:
        m_nat = re.search(r'([가-힣]{2,10})\s+출신의\s*(?:소설가|작가|시인|저술가|철학자|학자)', extract)
    if m_nat:
        cand_nat = m_nat.group(1).strip()
        nat = "" if cand_nat in ("대한민국", "한국", "한국의", "낭만주", "낭만주의", "대표적", "저명한", "유명한", "현대", "근대", "고대") else cand_nat

    # 3) Wikidata entity lookup for gender (P21) + birth/death fallback (P569/P570) + nationality fallback (P27)
    if qid:
        try:
            wq = urllib.parse.urlencode({
                "action": "wbgetentities", "ids": qid,
                "props": "claims", "format": "json",
            })
            wd = _fetch_json("https://www.wikidata.org/w/api.php?" + wq)
            claims = (wd.get("entities", {}).get(qid, {}) or {}).get("claims", {}) or {}
            p21 = claims.get("P21") or []
            if p21:
                gid = p21[0].get("mainsnak", {}).get("datavalue", {}).get("value", {}).get("id", "")
                if gid == "Q6581097":
                    gender = "남"
                elif gid == "Q6581072":
                    gender = "여"
            if (not years) or years.endswith("–"):
                def _yr(prop):
                    arr = claims.get(prop) or []
                    if not arr: return ""
                    t = str(arr[0].get("mainsnak", {}).get("datavalue", {}).get("value", {}).get("time", ""))
                    mm = re.search(r'(\d{4})-', t)
                    return mm.group(1) if mm else ""
                yb, yd = _yr("P569"), _yr("P570")
                if yb and yd:
                    years = f"{yb}–{yd}"
                elif yb:
                    years = f"{yb}–"
            if not nat:
                p27 = claims.get("P27") or []
                if p27:
                    cid = p27[0].get("mainsnak", {}).get("datavalue", {}).get("value", {}).get("id", "")
                    if cid == "Q884":
                        nat = ""  # South Korea omitted
                    elif cid:
                        cd = _fetch_json("https://www.wikidata.org/w/api.php?action=wbgetentities&ids=" + cid + "&props=labels&languages=ko&format=json")
                        lbl = (cd.get("entities", {}).get(cid, {}).get("labels", {}).get("ko") or {}).get("value", "")
                        if lbl and lbl not in ("대한민국", "한국"):
                            nat = lbl
        except Exception:
            pass

    parts = [x for x in (nat, gender, years) if x]
    res = {"name": name, "nationality": nat, "gender": gender, "years": years, "label": " · ".join(parts)}
    _AUTHOR_CACHE[name] = res
    return res

@app.get("/api/author")
def api_author():
    name = (request.args.get("name") or "").strip()
    return jsonify(_lookup_author_meta(name))

if __name__ == "__main__":
    app.run()



# --- Optional server-side site password gate (set SITE_PASSWORD in Render env) ---
import hashlib, hmac, os
from flask import make_response, redirect, request as _req

_SITE_PW = os.environ.get("SITE_PASSWORD", "").strip()
_COOKIE_NAME = "seorok_auth"
_PUBLIC_PATHS = {
    "/unlock", "/logout",
    "/icon.png", "/icon-192.png", "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png",
    "/manifest.json",
}

def _auth_token():
    secret = (os.environ.get("SECRET_KEY") or ("seorok-gate:" + _SITE_PW)).encode("utf-8")
    return hmac.new(secret, _SITE_PW.encode("utf-8"), hashlib.sha256).hexdigest()

def _is_unlocked():
    if not _SITE_PW:
        return True
    tok = _req.cookies.get(_COOKIE_NAME, "")
    return bool(tok) and hmac.compare_digest(tok, _auth_token())

_LOCK_HTML = """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="서록">
<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png">
<link rel="manifest" href="/manifest.json">
<title>서록 (書錄)</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    min-height: 100dvh; display: flex; align-items: center; justify-content: center;
    background: #FFFFFF; color: #181818; font-family: -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", "Noto Sans KR", sans-serif;
    padding: 24px;
  }
  .card { width: 100%; max-width: 320px; text-align: center; }
  .title { font-size: 32px; font-weight: 700; letter-spacing: 0.04em; margin-bottom: 4px; }
  .sub { font-size: 13px; color: #8C8B85; margin-bottom: 28px; }
  input {
    width: 100%; padding: 13px 14px; border: 1px solid #D8D6D0; border-radius: 10px;
    font-size: 15px; outline: none; text-align: center; background: #FAF9F6; color: #181818;
  }
  input:focus { border-color: #181818; background: #FFFFFF; }
  button {
    width: 100%; margin-top: 12px; padding: 13px; border: none; border-radius: 10px;
    background: #181818; color: #FFFFFF; font-size: 15px; font-weight: 600; cursor: pointer;
  }
  .err { margin-top: 12px; font-size: 13px; color: #B91C1C; }
</style>
</head>
<body>
  <form class="card" method="POST" action="/unlock">
    <div class="title">서록</div>
    <div class="sub">(書錄) · 비밀번호를 입력해 주세요</div>
    <input type="password" name="pw" placeholder="비밀번호" autofocus required>
    <button type="submit">열기</button>
    __ERR__
  </form>
</body>
</html>"""

@app.before_request
def _check_site_password():
    if not _SITE_PW:
        return None
    if _req.path in _PUBLIC_PATHS:
        return None
    if _is_unlocked():
        return None
    if _req.path.startswith("/api/"):
        return jsonify({"error": "unauthorized"}), 401
    return make_response(_LOCK_HTML.replace("__ERR__", ""), 401)

@app.post("/unlock")
def _unlock():
    if not _SITE_PW:
        return redirect("/")
    pw = (_req.form.get("pw") or "").strip()
    if hmac.compare_digest(pw, _SITE_PW):
        resp = make_response(redirect("/"))
        from datetime import datetime, timedelta, timezone
        _exp = datetime(2027, 12, 31, 23, 59, 59, tzinfo=timezone(timedelta(hours=9)))
        _max_age = max(60, min(int((_exp - datetime.now(timezone.utc)).total_seconds()), 60 * 60 * 24 * 400))
        resp.set_cookie(
            _COOKIE_NAME, _auth_token(),
            max_age=_max_age,
            expires=_exp,
            httponly=True, samesite="Lax", secure=True,
        )
        return resp
    return make_response(_LOCK_HTML.replace("__ERR__", '<div class="err">비밀번호가 맞지 않아요.</div>'), 401)

@app.get("/logout")
def _logout():
    resp = make_response(redirect("/"))
    resp.delete_cookie(_COOKIE_NAME)
    return resp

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
    return send_from_directory(BASE_DIR, "icon.png", mimetype="image/png")

@app.get("/icon-192.png")
def serve_icon_192():
    return send_from_directory(BASE_DIR, "icon-192.png", mimetype="image/png")

@app.get("/apple-touch-icon.png")
@app.get("/apple-touch-icon-precomposed.png")
def serve_apple_icon():
    return send_from_directory(BASE_DIR, "apple-touch-icon.png", mimetype="image/png")

@app.get("/manifest.json")
def serve_manifest():
    return send_from_directory(BASE_DIR, "manifest.json", mimetype="application/manifest+json")

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))
