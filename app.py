from flask import Flask, jsonify, request, Response
import base64
import io
import re
import urllib.parse
import urllib.request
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


def _yes24_search_domain(q: str, domain: str, limit: int = 8):
    dom = "FOREIGN" if str(domain or "").upper() == "FOREIGN" else "BOOK"
    url = f"https://www.yes24.com/Product/Search?domain={dom}&query=" + urllib.parse.quote(q)
    r = SESSION.get(url, timeout=7)
    if r.status_code != 200:
        return [], "검색 응답 오류가 발생했어요."
    blocks = r.text.split('class="itemUnit"')[1:12]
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
            "isForeign": dom == "FOREIGN",
        })
        if len(items) >= limit:
            break
    return items, ""


def _yes24_genre_from_html(html: str) -> str:
    genre = ""
    try:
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
    return genre


def _yes24_fetch_genre(gid: str) -> str:
    if not re.fullmatch(r"\d{4,12}", gid or ""):
        return ""
    try:
        r = SESSION.get(f"https://www.yes24.com/product/goods/{gid}", timeout=7)
        if r.status_code == 200:
            return _yes24_genre_from_html(r.text)
    except Exception:
        pass
    return ""


def _norm_title_key(s: str) -> str:
    return re.sub(r"[^0-9a-z가-힣]", "", str(s or "").lower())


def _pick_yes24_title_match(items, title: str, author: str = "", publisher: str = ""):
    nt = _norm_title_key(title)
    if not nt or not items:
        return None
    first_author = _strip_tags(str(author or "").split("·")[0].split(",")[0]).strip()
    first_author = re.sub(r"\s*(지음|글|저|엮음|옮김|역)$", "", first_author).strip()
    best = None
    best_score = -1
    for it in items:
        ct = _norm_title_key(it.get("title", ""))
        if not ct:
            continue
        if ct == nt:
            score = 100
        elif nt in ct or ct in nt:
            score = 70
        else:
            continue
        pub = str(it.get("publisher") or "")
        auth = str(it.get("author") or "")
        if publisher and pub and (publisher in pub or pub in publisher):
            score += 15
        if first_author and (first_author in auth or auth in first_author):
            score += 10
        if score > best_score:
            best_score = score
            best = it
    return best


@app.get("/api/genre")
def api_genre():
    """YES24 실제 분류(장르)만 가볍게 조회한다. 표지·책등·쪽수 등 다른 정보는 건드리지 않는다."""
    title = (request.args.get("title") or "").strip()
    author = (request.args.get("author") or "").strip()
    publisher = (request.args.get("publisher") or "").strip()
    gid = re.sub(r"[^0-9]", "", request.args.get("yes24Id") or "")
    is_foreign = str(request.args.get("isForeign") or "").strip() in ("1", "true", "yes")
    genre = ""
    matched_id = ""
    matched_title = ""
    if len(gid) >= 4:
        genre = _yes24_fetch_genre(gid)
        if genre:
            matched_id = gid
    if not genre and title:
        queries = [title]
        short = re.split(r"\s*[:\-–—]\s*", title)[0].strip()
        if short and short != title and len(short) >= 2:
            queries.append(short)
        domains = ["FOREIGN", "BOOK"] if is_foreign else ["BOOK", "FOREIGN"]
        for q in queries:
            for dom in domains:
                try:
                    items, _err = _yes24_search_domain(q, dom, limit=8)
                except Exception:
                    items = []
                hit = _pick_yes24_title_match(items, title, author, publisher) or _pick_yes24_title_match(items, q, author, publisher)
                if not hit:
                    continue
                cand_gid = str(hit.get("id") or "")
                genre = _yes24_fetch_genre(cand_gid)
                if genre:
                    matched_id = cand_gid
                    matched_title = hit.get("title", "")
                    break
            if genre:
                break
    return jsonify(ok=True, genre=genre, yes24Id=matched_id, matchedTitle=matched_title)


@app.get("/api/search")
def search_books():
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify(items=[])
    if len(q) > 80:
        q = q[:80]
    req_domain = (request.args.get("domain") or "BOOK").strip().upper()
    domain = "FOREIGN" if req_domain == "FOREIGN" else "BOOK"
    try:
        items, err = _yes24_search_domain(q, domain, limit=8)
        if err and not items:
            return jsonify(items=[], error=err)
        auto_foreign = False
        if domain == "BOOK" and len(items) < 3 and re.search(r"[A-Za-z]{2,}", q):
            f_items, _ = _yes24_search_domain(q, "FOREIGN", limit=8)
            if f_items:
                seen_ids = {x["id"] for x in items}
                for fi in f_items:
                    if fi["id"] not in seen_ids:
                        items.append(fi)
                        seen_ids.add(fi["id"])
                        auto_foreign = True
                    if len(items) >= 8:
                        break
        return jsonify(items=items, domain=domain, autoForeign=auto_foreign)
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
    orig_author = ""
    try:
        r = SESSION.get(url, timeout=7)
        if r.status_code == 200:
            html = r.text
            ma_meta = re.search(r'<meta\s+name="author"\s+content="([^"]+)"', html, re.I)
            if ma_meta:
                orig_author = _strip_tags(ma_meta.group(1))
            if not orig_author:
                ma_span = re.search(r'<span\s+class="goods_auth"[^>]*>(.*?)</span>', html, re.S | re.I)
                if ma_span:
                    orig_author = _strip_tags(ma_span.group(1))
            mp = re.search(r"<td[^>]*>\s*([\d,]+)\s*쪽", html)
            if not mp:
                mp = re.search(r"([\d,]+)\s*쪽", html)
            if mp:
                pages = int(mp.group(1).replace(",", ""))
                if pages > 5000:
                    pages = 0
            mi = (
                re.search(r'<th[^>]*>\s*ISBN13\s*</th>\s*<td[^>]*>\s*(97[89]\d{10})', html, re.I | re.S)
                or re.search(r'<meta[^>]+property="books:isbn"[^>]+content="(97[89]\d{10})"', html, re.I)
                or re.search(r'ISBN13[^0-9]{0,20}(97[89]\d{10})', html, re.I)
                or re.search(r"97[89]\d{10}", html)
            )
            if mi:
                isbn = mi.group(1) if mi.lastindex else mi.group(0)
            # Parse real YES24 bookstore category breadcrumb (first <li> inside infoset_goodsCate)
            genre = _yes24_genre_from_html(html)
    except Exception:
        pass

    cover_data, dominant_color = _fetch_cover_data_and_color(gid, max_w=600, quality=88)
    spine_data, spine_h_data = _fetch_spine_pair(gid)
    # aladin_spine_hooked
    if not spine_data:
        _title_arg = locals().get("title") or request.args.get("title", "")
        _araw = _fetch_aladin_spine_bytes(
            _title_arg,
            locals().get("author") or request.args.get("author", ""),
            locals().get("isbn") or request.args.get("isbn", "") or isbn,
            isbn_only=False,
        )
        if _araw:
            spine_data, spine_h_data = _encode_spine_pair(_araw)
    _req_foreign = str(request.args.get("isForeign", "")).strip() in ("1", "true", "yes")
    _title_arg = locals().get("title") or request.args.get("title", "")
    _looks_latin = bool(_title_arg) and not re.search(r"[가-힣]", _title_arg) and bool(re.search(r"[A-Za-z]{2,}", _title_arg))
    if (_req_foreign or _looks_latin) and isbn and (not orig_author or not re.search(r"[A-Za-z]", orig_author)):
        try:
            ol_url = f"https://openlibrary.org/api/books?bibkeys=ISBN:{isbn}&format=json&jscmd=data"
            ol_r = SESSION.get(ol_url, timeout=4)
            if ol_r.status_code == 200:
                ol_data = ol_r.json().get(f"ISBN:{isbn}", {})
                ol_auths = [str(a.get("name", "")).strip() for a in (ol_data.get("authors") or []) if a.get("name")]
                if ol_auths:
                    orig_author = ", ".join(ol_auths[:3])
        except Exception:
            pass

    return jsonify(
        id=gid,
        pages=pages,
        isbn=isbn,
        genre=genre,
        author=orig_author,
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




def _fetch_aladin_spine_bytes(title: str, author: str = "", isbn: str = "", isbn_only: bool = False):
    import urllib.parse
    queries = []
    def _add_q(q):
        q = re.sub(r"\s+", " ", str(q or "")).strip()
        if q and q not in queries:
            queries.append(q)
    if isbn:
        clean_isbn = re.sub(r"[^0-9X]", "", str(isbn))
        if clean_isbn:
            _add_q(clean_isbn)
    if not isbn_only:
        t = re.sub(r"\s+", " ", str(title or "")).strip()
        short_t = re.split(r"\s*[:(（–—]\s*", t)[0].strip() if t else ""
        a = re.split(r"[·,/]", str(author or ""))[0].strip()
        if t and a:
            _add_q(f"{t} {a}")
        if t:
            _add_q(t)
        if short_t and short_t != t:
            if a:
                _add_q(f"{short_t} {a}")
            _add_q(short_t)
    for q in queries:
        try:
            url = "https://www.aladin.co.kr/search/wsearchresult.aspx?SearchTarget=Book&SearchWord=" + urllib.parse.quote(q)
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            html = urllib.request.urlopen(req, timeout=6).read().decode("utf-8", "ignore")
            matches = re.findall(r'https://image\.aladin\.co\.kr/product/(\d+)/(\d+)/cover[^/"\x27\s]*/([a-zA-Z0-9]+)_[0-9a-zA-Z]+\.jpg', html)
            if not matches:
                continue
            seen_codes = set()
            for p1, p2, code in matches:
                if code in seen_codes:
                    continue
                seen_codes.add(code)
                for folder in ("spine", "spineflip"):
                    su = f"https://image.aladin.co.kr/product/{p1}/{p2}/{folder}/{code}_d.jpg"
                    try:
                        sr = urllib.request.urlopen(urllib.request.Request(su, headers={"User-Agent": "Mozilla/5.0"}), timeout=5)
                        raw = sr.read()
                        if len(raw) > 1500:
                            return raw
                    except Exception:
                        continue
                if len(seen_codes) >= 6:
                    break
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

_YES24_AUTHOR_YEAR_CACHE = {}

def _yes24_author_birth_year(author_name, orig_title=""):
    """Fallback birth year: Wikipedia/Wikidata is empty or only a decade ("1990년대 출생").
    Read the YES24 product page author blurb (authorInfoGrp) for "YYYY년생" (e.g. 루시 스티즈 -> 1995년생)."""
    nm = re.split(r'[·,/]', str(author_name or ''))[0].strip()
    nm = re.sub(r'\s*(지음|글|저|엮음|옮김|역)$', '', nm).strip()
    key = (nm + "||" + str(orig_title or "")).strip()
    if key in _YES24_AUTHOR_YEAR_CACHE:
        return _YES24_AUTHOR_YEAR_CACHE[key]
    found = ""
    try:
        gids = []
        if nm:
            for dom in ("BOOK", "FOREIGN"):
                try:
                    items, _err = _yes24_search_domain(nm, dom, limit=4)
                except Exception:
                    items = []
                for it in items or []:
                    gid = str(it.get("id") or "")
                    if gid and gid not in gids:
                        gids.append(gid)
                if gids:
                    break
        for gid in gids[:4]:
            try:
                r = SESSION.get(f"https://www.yes24.com/product/goods/{gid}", timeout=7)
                if r.status_code != 200:
                    continue
                blocks = re.split(r'<div[^>]+class="authorInfoGrp', r.text)[1:]
                for blk in blocks:
                    m_name = re.search(r'class="author_name"[^>]*>(.*?)</div>', blk, re.S)
                    name_txt = _strip_tags(m_name.group(1)) if m_name else ""
                    toks = [t for t in re.split(r'\s+', nm) if len(t) >= 2]
                    if nm and nm not in name_txt and not any(t in name_txt for t in toks):
                        continue
                    m_y = re.search(r'(\d{4})\s*년생', _strip_tags(blk))
                    if m_y:
                        y = int(m_y.group(1))
                        if 1800 <= y <= 2020:
                            found = str(y)
                            break
                if found:
                    break
            except Exception:
                continue
    except Exception:
        found = ""
    _YES24_AUTHOR_YEAR_CACHE[key] = found
    return found


def _lookup_author_meta(raw_name, orig_title=""):
    name = re.split(r'[·,/]', str(raw_name or ''))[0].strip()
    name = re.sub(r'\s*(지음|글|저|엮음|옮김|역)$', '', name).strip()
    if not name:
        return {"name": "", "label": "", "awards": ""}
    ck = f"{name}||{orig_title}" if orig_title else name
    if ck in _AUTHOR_CACHE:
        return _AUTHOR_CACHE[ck]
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
                # Require name token overlap so a missing author never pulls a random person
                name_toks = [t for t in re.split(r'[\s.]+', name) if len(t) >= 2]
                top_title = ""
                for h in hits:
                    ht = h.get("title", "")
                    if name_toks and any(t in ht for t in name_toks[-1:]):
                        top_title = ht
                        break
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

    # 2.5) Fallback: Wikidata search in Korean (catches foreign authors missing ko.wikipedia, e.g. 에드 콘웨이 -> Ed Conway)
    if not qid:
        try:
            wbq = urllib.parse.urlencode({
                "action": "wbsearchentities", "search": name,
                "language": "ko", "uselang": "ko", "limit": "5", "format": "json",
            })
            wbd = _fetch_json("https://www.wikidata.org/w/api.php?" + wbq)
            for h in (wbd.get("search") or []):
                cand_q = h.get("id", "")
                if not cand_q:
                    continue
                cd = _fetch_json(f"https://www.wikidata.org/w/api.php?action=wbgetentities&ids={cand_q}&props=claims&format=json")
                cc = (cd.get("entities", {}).get(cand_q, {}) or {}).get("claims", {}) or {}
                p31 = cc.get("P31") or []
                is_human = any((x.get("mainsnak", {}).get("datavalue", {}).get("value", {}) or {}).get("id") == "Q5" for x in p31)
                if is_human:
                    qid = cand_q
                    break
        except Exception:
            pass

    # 2.6) Fallback: if still no qid and we have an English/foreign orig_title, resolve English author via OpenLibrary -> Wikidata EN
    if not qid and orig_title:
        try:
            short_t = re.split(r'[:：(/]', str(orig_title))[0].strip()
            short_t = re.sub(r'^EN:\s*', '', short_t, flags=re.I).strip()
            if short_t and re.search(r'[A-Za-z]{2,}', short_t):
                olq = urllib.parse.urlencode({"title": short_t, "limit": "5"})
                old = _fetch_json("https://openlibrary.org/search.json?" + olq, timeout=6)
                # Score docs by how well their title+subtitle match orig_title (prevents picking wrong book like Peter Menzel's Material World!)
                orig_norm = re.sub(r'[^a-z0-9 ]+', ' ', re.sub(r'^EN:\s*', '', str(orig_title), flags=re.I).lower()).strip()
                orig_words = set(w for w in orig_norm.split() if len(w) >= 3)
                ranked = sorted(
                    (old.get("docs") or []),
                    key=lambda doc: (
                        sum(1 for w in orig_words if w in re.sub(r'[^a-z0-9 ]+', ' ', f"{doc.get('title','')} {doc.get('subtitle','')}".lower())),
                        int(doc.get("first_publish_year") or 0),
                    ),
                    reverse=True,
                )
                cands = []
                for doc in ranked[:5]:
                    for an in (doc.get("author_name") or [])[:2]:
                        if an and an not in cands:
                            cands.append(an)
                # Prefer author whose surname initials/name match via en.wikipedia/wikidata
                for en_name in cands[:4]:
                    wbq_en = urllib.parse.urlencode({
                        "action": "wbsearchentities", "search": en_name,
                        "language": "en", "limit": "3", "format": "json",
                    })
                    wbd_en = _fetch_json("https://www.wikidata.org/w/api.php?" + wbq_en, timeout=5)
                    for h in (wbd_en.get("search") or []):
                        cand_q = h.get("id", "")
                        if not cand_q:
                            continue
                        desc = (h.get("description") or "").lower()
                        if any(k in desc for k in ("author", "writer", "novelist", "journalist", "economist", "philosopher", "poet", "historian", "professor")):
                            # Match Korean author name loosely only if there is a single strong hit OR check ko label
                            qid = cand_q
                            break
                    if qid:
                        break
        except Exception:
            pass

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
                    gender = "♂"
                elif gid == "Q6581072":
                    gender = "♀"
            if ((not years) or years.endswith("–")):
                def _yr(prop):
                    arr = claims.get(prop) or []
                    if not arr: return ""
                    dv = arr[0].get("mainsnak", {}).get("datavalue", {}).get("value", {}) or {}
                    prec = int(dv.get("precision") or 0)
                    t = str(dv.get("time", ""))
                    mm = re.search(r'(\d{4})-', t)
                    if not mm:
                        return ""
                    if prec == 8:
                        return f"{mm.group(1)[:3]}0년대"
                    if prec and prec < 8:
                        return ""
                    return mm.group(1)
                yb, yd = _yr("P569"), _yr("P570")
                if yb and yd and "년대" not in yb and "년대" not in yd:
                    years = f"{yb}–{yd}"
                elif yb and "년대" in yb:
                    years = f"{yb} 출생"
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
            # Clean overly formal/historical country labels for readers
            NAT_CLEAN = {
                "그레이트브리튼 아일랜드 연합왕국": "영국",
                "그레이트브리튼 왕국": "영국",
                "잉글랜드 왕국": "영국",
                "독일 제국": "독일",
                "바이마르 공화국": "독일",
                "서독": "독일",
                "오스트리아-헝가리 제국": "오스트리아",
                "소비에트 연방": "러시아",
                "소련": "러시아",
                "미합중국": "미국",
            }
            if nat in NAT_CLEAN:
                nat = NAT_CLEAN[nat]
            # Major literary awards (P166) + year (P585)
            MAJOR_AWARD_QIDS = {
                "Q37922": "노벨 문학상",
                "Q160082": "부커상",
                "Q2052291": "인터내셔널 부커상",
                "Q46525": "퓰리처상",
                "Q187300": "공쿠르상",
                "Q118595": "아쿠타가와상",
                "Q118598": "나오키상",
                "Q676385": "전미도서상",
                "Q188914": "휴고상",
                "Q194285": "네뷸러상",
                "Q12598290": "이상문학상",
                "Q12596763": "동인문학상",
                "Q12585696": "대산문학상",
                "Q12592170": "만해문학상",
                "Q12596071": "오늘의 작가상",
            }
            awards_list = []
            p166 = claims.get("P166") or []
            seen_a = set()
            extra_aids = []
            for c in p166:
                aid = ((c.get("mainsnak", {}).get("datavalue", {}).get("value", {}) or {}).get("id")) or ""
                if not aid or aid in seen_a:
                    continue
                yr = ""
                p585 = ((c.get("qualifiers") or {}).get("P585") or [])
                if p585:
                    mm = re.search(r'(\d{4})-', str((p585[0].get("datavalue", {}).get("value", {}) or {}).get("time", "")))
                    if mm:
                        yr = mm.group(1)
                if aid in MAJOR_AWARD_QIDS:
                    seen_a.add(aid)
                    aname = MAJOR_AWARD_QIDS[aid]
                    awards_list.append(f"{aname} ({yr})" if yr else aname)
                elif yr:
                    extra_aids.append((aid, yr))
            awards_str = " · ".join(awards_list[:3])
            if not awards_str:
                # Fallback: check for any Korean-labeled literary prize with "문학상" or "노벨" or "부커" or "퓰리처"
                if extra_aids:
                    ids_str = "|".join(a for a, _ in extra_aids[:8])
                    ad = _fetch_json(f"https://www.wikidata.org/w/api.php?action=wbgetentities&ids={ids_str}&props=labels&languages=ko&format=json")
                    ents = ad.get("entities", {}) or {}
                    for aid, yr in extra_aids[:8]:
                        lbl = ((ents.get(aid, {}).get("labels") or {}).get("ko") or {}).get("value", "")
                        if lbl and any(k in lbl for k in ("문학상", "노벨", "부커", "퓰리처", "공쿠르", "아쿠타가와", "나오키")):
                            awards_list.append(f"{lbl} ({yr})")
                            if len(awards_list) >= 2:
                                break
                    awards_str = " · ".join(awards_list)
        except Exception:
            awards_str = ""
    else:
        awards_str = ""

    # 4) Fallback: Wikipedia/Wikidata gave no exact birth year (empty, or decade-only like "1990년대 출생")
    #    -> read the YES24 author blurb for "YYYY년생" (e.g. 루시 스티즈 -> 1995년생).
    if (not years) or ("년대" in years):
        try:
            _yes_y = _yes24_author_birth_year(name, orig_title)
            if _yes_y:
                years = f"{_yes_y}–"
        except Exception:
            pass

    parts = [x for x in (nat, gender, years) if x]
    res = {"name": name, "nationality": nat, "gender": gender, "years": years, "label": " · ".join(parts), "awards": awards_str}
    _AUTHOR_CACHE[ck] = res
    return res


_TITLE_CACHE = {}

def _aladin_orig_title(title, author=""):
    """Fetch exact 원제 from Aladin book product page (works even for brand-new books not on Wikipedia)."""
    try:
        q_str = f"{title} {author}".strip() if author else title
        q = urllib.parse.quote(q_str)
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0"}
        s_req = urllib.request.Request(f"https://www.aladin.co.kr/search/wsearchresult.aspx?SearchTarget=Book&SearchWord={q}", headers=headers)
        with urllib.request.urlopen(s_req, timeout=7) as r:
            s_html = r.read().decode("utf-8", "ignore")
        m = re.search(r'href="https://www\.aladin\.co\.kr/shop/wproduct\.aspx\?ItemId=(\d+)"\s+class="bo3"', s_html)
        if not m and author:
            # fallback: title only
            q2 = urllib.parse.quote(title)
            s_req2 = urllib.request.Request(f"https://www.aladin.co.kr/search/wsearchresult.aspx?SearchTarget=Book&SearchWord={q2}", headers=headers)
            with urllib.request.urlopen(s_req2, timeout=7) as r2:
                s_html = r2.read().decode("utf-8", "ignore")
            m = re.search(r'href="https://www\.aladin\.co\.kr/shop/wproduct\.aspx\?ItemId=(\d+)"\s+class="bo3"', s_html)
        if not m:
            return ""
        iid = m.group(1)
        p_req = urllib.request.Request(f"https://www.aladin.co.kr/shop/wproduct.aspx?ItemId={iid}", headers=headers)
        with urllib.request.urlopen(p_req, timeout=7) as r:
            p_html = r.read().decode("utf-8", "ignore")
        m_orig = re.search(r'원제\s*:\s*([^<\n\r]{2,140})', p_html)
        if not m_orig:
            m_orig = re.search(r'원제\s*(?:<[^>]+>\s*){1,4}([^<\n\r]{2,140})', p_html)
        if not m_orig:
            return ""
        raw = re.sub(r'\s*\(\d{4}년?\)\s*$', '', m_orig.group(1).strip())
        # trim very long subtitles after ':' for clean inline display
        return raw.strip()
    except Exception:
        return ""

def _lookup_book_titles(title, author=""):
    title = (title or "").strip()
    author = (author or "").strip()
    if not title:
        return {"orig": "", "en": "", "label": ""}
    ck = f"{title}||{author}"
    if ck in _TITLE_CACHE:
        return _TITLE_CACHE[ck]

    def _get_json(url):
        req = urllib.request.Request(url, headers={"User-Agent": "SeorokReadingApp/1.0 (https://seorok.onrender.com; personal reading log)"})
        with urllib.request.urlopen(req, timeout=6) as r:
            return _json_mod.loads(r.read().decode("utf-8"))

    def _eval_qid(qid):
        if not qid:
            return None
        try:
            u = "https://www.wikidata.org/w/api.php?" + urllib.parse.urlencode({
                "action": "wbgetentities", "ids": qid, "props": "claims|labels|sitelinks",
                "languages": "en|ko|de|fr|ja|es|it|zh|ru|pt|nl|sv", "format": "json"
            })
            ent = _get_json(u).get("entities", {}).get(qid, {})
            claims = ent.get("claims", {})
            p31_ids = [
                p31.get("mainsnak", {}).get("datavalue", {}).get("value", {}).get("id", "")
                for p31 in (claims.get("P31") or [])
            ]
            if any(x in ("Q5", "Q11424", "Q24856", "Q226730") for x in p31_ids):
                return None
            is_lit_type = any(x in ("Q7725634", "Q571", "Q47461344", "Q8261", "Q25379", "Q49084", "Q386724") for x in p31_ids)
            if not ("P50" in claims or is_lit_type):
                return None
            labels = ent.get("labels", {})
            sitelinks = ent.get("sitelinks", {})
            orig_txt, orig_lang = "", ""
            p1476 = claims.get("P1476") or []
            if p1476:
                dv = p1476[0].get("mainsnak", {}).get("datavalue", {}).get("value", {})
                if isinstance(dv, dict):
                    orig_txt = (dv.get("text") or "").strip()
                    orig_lang = (dv.get("language") or "").strip().lower()
            en_txt = ""
            if "en" in labels:
                en_txt = (labels["en"].get("value") or "").strip()
            elif "enwiki" in sitelinks:
                en_txt = re.sub(r"\s*\([^)]*\)$", "", sitelinks["enwiki"].get("title") or "").strip()
            if not orig_lang and (claims.get("P407") or []):
                l_id = claims["P407"][0].get("mainsnak", {}).get("datavalue", {}).get("value", {}).get("id", "")
                if l_id == "Q1860":
                    orig_lang = "en"
                elif l_id == "Q9176":
                    orig_lang = "ko"
            if orig_lang and orig_lang.startswith("en"):
                val = orig_txt or en_txt
                return {"orig": val, "en": "", "label": val}
            if orig_lang and orig_lang.startswith("ko"):
                if en_txt and not re.search(r"[가-힣]", en_txt):
                    return {"orig": "", "en": en_txt, "label": f"EN: {en_txt}"}
                return {"orig": "", "en": "", "label": ""}
            if not orig_txt and not orig_lang:
                return None
            parts = []
            if orig_txt:
                parts.append(orig_txt)
            if en_txt and en_txt.lower() != orig_txt.lower():
                parts.append(f"EN: {en_txt}")
            if not parts:
                return None
            return {"orig": orig_txt, "en": en_txt, "label": " / ".join(parts)}
        except Exception:
            return None

    # 1) Primary: Aladin 원제 (super reliable for Korean translated books!)
    al_orig = _aladin_orig_title(title, author)

    # 2) Secondary: Korean Wikipedia -> Wikidata (for EN translation title & original language check)
    queries = []
    if author:
        queries.append(f"{title} 소설 {author}")
        queries.append(f"{title} {author}")
    queries.append(f"{title} (소설)")
    queries.append(title)
    if al_orig:
        queries.insert(0, al_orig.split(":")[0].strip())

    wiki_res = None
    seen_qids = set()
    nt = re.sub(r"\s+", "", title)
    for q in queries:
        try:
            u = "https://ko.wikipedia.org/w/api.php?" + urllib.parse.urlencode({
                "action": "query", "list": "search", "srsearch": q, "srlimit": 5, "format": "json"
            })
            hits = _get_json(u).get("query", {}).get("search", [])
            if not hits:
                continue
            cand_titles = []
            for h in hits:
                ht = re.sub(r"\s*\([^)]*\)", "", h["title"])
                ht = re.sub(r"\s+", "", ht)
                if nt == ht or nt in ht:
                    cand_titles.append(h["title"])
            if not cand_titles:
                cand_titles = [hits[0]["title"]]
            for ct in cand_titles[:3]:
                u2 = "https://ko.wikipedia.org/w/api.php?" + urllib.parse.urlencode({
                    "action": "query", "titles": ct, "prop": "pageprops", "ppprop": "wikibase_item", "format": "json", "redirects": 1
                })
                pages = _get_json(u2).get("query", {}).get("pages", {})
                for pg in pages.values():
                    qid = pg.get("pageprops", {}).get("wikibase_item", "")
                    if not qid or qid in seen_qids:
                        continue
                    seen_qids.add(qid)
                    got = _eval_qid(qid)
                    if got and got.get("label"):
                        wiki_res = got
                        break
                if wiki_res:
                    break
            if wiki_res:
                break
        except Exception:
            continue

    # 3) If Aladin gave a non-English 원제 and Korean wiki had no EN title, try Wikidata search directly
    extra_en = ""
    if al_orig and (not wiki_res or not wiki_res.get("en")):
        try:
            base_orig = al_orig.split(":")[0].strip()
            wu = "https://www.wikidata.org/w/api.php?" + urllib.parse.urlencode({
                "action": "wbsearchentities", "search": base_orig, "language": "en", "limit": 5, "format": "json"
            })
            for item in _get_json(wu).get("search", []):
                qid = item.get("id", "")
                if not qid or qid in seen_qids:
                    continue
                got = _eval_qid(qid)
                if got:
                    if got.get("en") and got["en"].lower() != al_orig.lower():
                        extra_en = got["en"]
                        break
                    elif got.get("orig") and got["orig"].lower() == base_orig.lower() and not got.get("en"):
                        # already English original
                        break
        except Exception:
            pass

    if al_orig:
        final_orig = al_orig
        final_en = (wiki_res.get("en") if wiki_res else "") or extra_en
        # If EN title is basically the same as Aladin orig (i.e. English original book), show only once
        clean_a = re.sub(r'[^a-z0-9]', '', final_orig.split(":")[0].lower())
        clean_e = re.sub(r'[^a-z0-9]', '', (final_en or "").lower())
        if final_en and clean_e and clean_e != clean_a and clean_e not in clean_a:
            res = {"orig": final_orig, "en": final_en, "label": f"{final_orig} / EN: {final_en}"}
        else:
            res = {"orig": final_orig, "en": "", "label": final_orig}
    elif wiki_res:
        res = wiki_res
    else:
        res = {"orig": "", "en": "", "label": ""}

    _TITLE_CACHE[ck] = res
    return res

@app.get("/api/book-titles")
def api_book_titles():
    title = request.args.get("title", "").strip()
    author = request.args.get("author", "").strip()
    return jsonify(_lookup_book_titles(title, author))


@app.get("/api/author")
def api_author():
    name = (request.args.get("name") or "").strip()
    orig = (request.args.get("orig") or "").strip()
    return jsonify(_lookup_author_meta(name, orig))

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
    resp = make_response(send_from_directory(BASE_DIR, "index.html"))
    # 홈 화면 설치 앱(PWA)이 이전 index.html을 캐시에서 열지 않도록 항상 재검증(12-29)
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp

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
