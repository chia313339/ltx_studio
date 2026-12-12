"""Look up 番號 metadata (Traditional Chinese) for videos that do not have it yet.

Primary source: javbus.com (Traditional Chinese tags/labels, actors, studio, date).
Fallback: javdb.com (zh locale). Image URLs are stored, never downloaded.
Covers: DMM, then MGStage's image CDN, then javdb (also by keyword for names without a 番號).

Usage: python fetch_meta.py [--minutes N] [--retry-notfound] [--delay S] | --covers
"""
import re
import sys
import time
from datetime import datetime

import requests
from bs4 import BeautifulSoup

from common import VIDEOS_PATH, load_json, now_iso, save_json

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
JAVDB = "https://javdb.com"
JAVBUS = "https://www.javbus.com"

S = requests.Session()
S.headers.update({"User-Agent": UA, "Accept-Language": "zh-TW,zh;q=0.9"})
S.cookies.set("locale", "zh", domain="javdb.com")
S.cookies.set("over18", "1", domain="javdb.com")
S.cookies.set("existmag", "all", domain="www.javbus.com")

DELAY = 3.0


class RateLimited(Exception):
    pass


def norm(code):
    return re.sub(r"[^A-Z0-9]", "", code.upper())


def strip_prefix(code):
    """390JAC-056 -> JAC-056"""
    return re.sub(r"^\d+(?=[A-Z])", "", code.upper())


JAVDB_DELAY = 8.0  # javdb's Cloudflare blocks an address after a quick burst of requests


def get(url, **kw):
    time.sleep(max(DELAY, JAVDB_DELAY) if url.startswith(JAVDB) else DELAY)
    r = S.get(url, timeout=30, **kw)
    if r.status_code in (403, 429, 503):
        raise RateLimited(f"{r.status_code} {url}")
    return r


def _panel(soup):
    info = {}
    for b in soup.select(".movie-panel-info .panel-block"):
        label = b.find("strong")
        val = b.select_one(".value")
        if label and val:
            info[label.get_text(strip=True).rstrip(":：")] = val
    return info


def javdb_search(q):
    """javdb's search results: [{code, title, href, cover}]."""
    r = get(f"{JAVDB}/search", params={"q": q, "f": "all", "locale": "zh"})
    soup = BeautifulSoup(r.text, "html.parser")
    out = []
    for a in soup.select(".movie-list .item a.box"):
        t = a.select_one(".video-title strong")
        img = a.select_one("img")
        out.append({"code": t.get_text(strip=True) if t else "",
                    "title": a.select_one(".video-title").get_text(" ", strip=True) if a.select_one(".video-title") else "",
                    "href": a.get("href", ""),
                    "cover": (img.get("src") or img.get("data-src") or "") if img else ""})
    return out


def javdb_find(code):
    """The search hit whose 番號 matches, or None."""
    wanted = {norm(code), norm(strip_prefix(code))}
    return next((h for h in javdb_search(code) if h["code"] and norm(h["code"]) in wanted), None)


def javdb(code, hit=None):
    hit = hit or javdb_find(code)
    if not hit:
        return None
    url = JAVDB + hit["href"]
    soup = BeautifulSoup(get(url, params={"locale": "zh"}).text, "html.parser")
    h2 = soup.select_one("h2.title")
    cur = h2.select_one(".current-title") if h2 else None
    orig = h2.select_one(".origin-title") if h2 else None
    title = (cur or orig).get_text(" ", strip=True) if (cur or orig) else ""
    cover = soup.select_one("img.video-cover")
    info = _panel(soup)

    def txt(k):
        return info[k].get_text(" ", strip=True) if k in info else ""

    def links(k, female_only=False):
        if k not in info:
            return []
        out = []
        for a in info[k].find_all("a"):
            if female_only and "actor-female" not in (a.get("class") or []):
                continue
            out.append({"name": a.get_text(strip=True), "url": JAVDB + a["href"]})
        return out

    actors = links("演員", female_only=True) or links("演員")
    runtime = re.search(r"\d+", txt("時長"))
    samples = [JAVDB + a["href"] if a["href"].startswith("/") else a["href"]
               for a in soup.select(".preview-images a.tile-item[href]")
               if re.search(r"\.(jpe?g|png|webp)", a["href"], re.I)][:12]
    return {
        "source": "javdb",
        "source_url": url,
        "title": title,
        "title_orig": orig.get_text(" ", strip=True) if orig else "",
        "cover": cover["src"] if cover else hit.get("cover", ""),
        "date": txt("日期"),
        "runtime": int(runtime.group()) if runtime else 0,
        "director": txt("導演"),
        "maker": txt("片商"),
        "maker_url": links("片商")[0]["url"].split("?")[0] if links("片商") else "",
        "publisher": txt("發行"),
        "series": txt("系列"),
        "rating": txt("評分"),
        "tags": links("類別"),
        "actors": actors,
        "samples": samples,
        "desc": "",
    }


def javbus(code):
    for c in dict.fromkeys([code.upper(), strip_prefix(code)]):
        r = get(f"{JAVBUS}/{c}")
        if r.status_code == 404:
            continue
        soup = BeautifulSoup(r.text, "html.parser")
        h3 = soup.select_one(".container h3")
        if not h3:
            continue
        info = {}
        for p in soup.select(".info p"):
            h = p.find("span", class_="header")
            if h:
                info[h.get_text(strip=True).rstrip(":：")] = p
        def val(k):
            if k not in info:
                return ""
            return info[k].get_text(" ", strip=True).split(":", 1)[-1].strip()
        title = h3.get_text(" ", strip=True)
        title = re.sub(r"^" + re.escape(c) + r"\s*", "", title, flags=re.I)
        # javbus blocks hotlinking of its own images; DMM images are fine, so derive the
        # cover from the DMM sample URLs (…/{cid}jp-1.jpg -> …/{cid}pl.jpg).
        samples = [a["href"] for a in soup.select("#sample-waterfall a.sample-box")
                   if "javbus.com" not in a["href"] and not a["href"].startswith("/")][:12]
        dmm = next((u for u in samples if "pics.dmm.co.jp" in u and re.search(r"jp-\d+\.jpg$", u)), "")
        cover = re.sub(r"jp-\d+\.jpg$", "pl.jpg", dmm) if dmm else ""
        runtime = re.search(r"\d+", val("長度"))
        maker_a = info.get("製作商") and info["製作商"].find("a")
        return {
            "source": "javbus",
            "source_url": f"{JAVBUS}/{c}",
            "title": title,
            "title_orig": "",
            "cover": cover,
            "date": val("發行日期"),
            "runtime": int(runtime.group()) if runtime else 0,
            "director": val("導演"),
            "maker": val("製作商"),
            "maker_url": maker_a["href"] if maker_a else "",
            "publisher": val("發行商"),
            "series": val("系列"),
            "rating": "",
            "tags": [{"name": a.get_text(strip=True), "url": a["href"]} for a in soup.select("span.genre label a, span.genre > a") if "/star/" not in a["href"]],
            "actors": [{"name": a.get_text(strip=True), "url": a["href"]} for a in soup.select(".star-name a")],
            "samples": samples,
            "desc": "",
        }
    return None


JAVDB_OK = True


def guess_dmm_cover(code):
    """When no cover URL was found, try DMM's usual cover paths for the 番號.
    DMM serves a 'now printing' placeholder (via redirect) when the guess is wrong."""
    m = re.match(r"^(\d*)([A-Z]+)-(\d+)$", code.upper())
    if not m:
        return ""
    pre, letters, num = m.group(1).lower(), m.group(2).lower(), int(m.group(3))
    cands = []
    for cid in (f"{pre}{letters}{num:05d}", f"{pre}{letters}{num:03d}", f"1{letters}{num:05d}", f"118{letters}{num:05d}", f"h_{pre}{letters}{num:05d}"):
        cands.append(f"https://pics.dmm.co.jp/digital/video/{cid}/{cid}pl.jpg")
    for cid in (f"{pre}{letters}{num:03d}", f"{letters}{num:03d}"):
        cands.append(f"https://pics.dmm.co.jp/mono/movie/adult/{cid}/{cid}pl.jpg")
    for url in dict.fromkeys(cands):
        try:
            r = S.head(url, timeout=15, allow_redirects=False)
        except requests.RequestException:
            continue
        if r.status_code == 200 and int(r.headers.get("content-length") or 0) > 20000:
            return url
        time.sleep(0.3)
    return ""


def _jp_runs(text):
    """Runs of kana/kanji long enough to identify a title."""
    return [m for m in re.findall(r"[\u3040-\u30ff\u3400-\u9fff々ー・！？]{6,}", text)]


def keyword_cover(name):
    """For a file without a 番號: search javdb by the longest Japanese run in its name and
    accept a hit only when its title shares a long stretch of that text."""
    runs = sorted(_jp_runs(re.sub(r"\.[^.]+$", "", name)), key=len, reverse=True)
    for q in runs[:2]:
        for h in javdb_search(q):
            t = h["title"]
            if any(q[i:i + 8] in t for i in range(0, max(1, len(q) - 7))) and h["cover"]:
                return h
    return None


# MGStage's own pages are region-locked, but its image CDN serves covers at a fixed path:
# images/{label folder}/{series}/{number}/pb_e_{番號}.jpg. Prestige and the amateur labels
# (LUXU, JAC, MAAN, GANA…) are not on DMM, so this is where their covers come from.
MGS_DIRS = ("prestige", "prestigepremium", "doc", "jackson", "luxutv", "nanpatv", "shiroutotv", "garea", "kanbi", "ara")
MGS_PREFIX = {"JAC": "390", "JNT": "390", "GANA": "200", "MIUM": "300", "MAAN": "300", "NTK": "300", "LUXU": "259", "ARA": "261", "SIRO": ""}


def guess_mgs_cover(code):
    m = re.match(r"^(\d*)([A-Z]+)-(\d+)$", code.upper())
    if not m:
        return ""
    pre, letters, num = m.groups()
    codes = [code.upper()]
    if not pre and MGS_PREFIX.get(letters):
        codes.append(f"{MGS_PREFIX[letters]}{letters}-{num}")
    if pre:
        codes.append(f"{letters}-{num}")
    for c in dict.fromkeys(codes):
        series, n = c.lower().rsplit("-", 1)
        for d in MGS_DIRS:
            url = f"https://image.mgstage.com/images/{d}/{series}/{n}/pb_e_{c.lower()}.jpg"
            try:
                r = S.head(url, timeout=15, allow_redirects=False)
            except requests.RequestException:
                continue
            if r.status_code == 200 and int(r.headers.get("content-length") or 0) > 20000:
                return url
    return ""


def lookup(code):
    """javbus first (tolerates polite scripted lookups); javdb only as a fallback,
    and switched off for the rest of the run once its bot protection refuses us."""
    global JAVDB_OK
    meta = None
    try:
        meta = javbus(code)
    except RateLimited:
        raise
    except Exception as e:
        print(f"   javbus error: {e}", flush=True)
    if not meta and JAVDB_OK:
        try:
            meta = javdb(code)
        except RateLimited as e:
            JAVDB_OK = False
            print(f"   javdb refused ({e}); javdb fallback off for this run", flush=True)
        except Exception as e:
            print(f"   javdb error: {e}", flush=True)
    if meta and not meta.get("cover"):
        meta["cover"] = guess_dmm_cover(code) or guess_mgs_cover(code)
    if meta and not meta.get("cover") and JAVDB_OK:
        try:
            hit = javdb_find(code)
            meta["cover"] = hit["cover"] if hit else ""
        except RateLimited as e:
            JAVDB_OK = False
            print(f"   javdb refused ({e}); javdb fallback off for this run", flush=True)
        except Exception as e:
            print(f"   javdb error: {e}", flush=True)
    return meta


COVER_V = 2  # bump when the cover backfill learns a new source, to retry every miss once


def backfill_covers(videos):
    global JAVDB_OK
    miss = [v for v in videos if not (v.get("meta") or {}).get("cover") and v.get("cover_v", 0) < COVER_V]
    print(f"{len(miss)} videos without cover", flush=True)
    cache = {}
    for i, v in enumerate(miss, 1):
        code, how = v.get("code"), "-"
        try:
            if code:
                if code not in cache:
                    guessed = v.get("cover_guessed") == COVER_V  # DMM/MGStage paths already tried
                    url = "" if guessed else (guess_dmm_cover(code) or guess_mgs_cover(code))
                    hit = None if url or not JAVDB_OK else javdb_find(code)
                    cache[code] = (url, hit)
                url, hit = cache[code]
                if url:
                    v.setdefault("meta", {})["cover"], how = url, "mgstage" if "mgstage" in url else "dmm"
                elif hit and v.get("meta_status") != "ok":
                    meta = javdb(code, hit)  # no metadata yet: take javdb's whole record
                    if meta:
                        v["meta"], v["meta_status"], v["meta_at"], how = meta, "ok", now_iso(), "javdb+meta"
                elif hit and hit["cover"]:
                    v.setdefault("meta", {})["cover"], how = hit["cover"], "javdb"
            elif JAVDB_OK:
                hit = keyword_cover(v.get("name", ""))
                if hit:
                    v.setdefault("meta", {})["cover"], how = hit["cover"], f"keyword ({hit['code']})"
        except RateLimited as e:
            JAVDB_OK = False
            print(f"   javdb refused ({e}); javdb off for this run, DMM/MGStage continue", flush=True)
            cache.pop(code, None)
            continue
        except Exception as e:
            print(f"   {code or v.get('name', '')[:30]}: error {e}", flush=True)
            continue
        if code and not (v.get("meta") or {}).get("cover"):
            v["cover_guessed"] = COVER_V
        if (v.get("meta") or {}).get("cover") or JAVDB_OK:
            v["cover_v"] = COVER_V  # a miss counts as checked only when every source was asked
        v.pop("cover_checked", None)
        print(f"[{i}/{len(miss)}] {code or v.get('name', '')[:30]}: {how}", flush=True)
        if i % 20 == 0:
            save_json(VIDEOS_PATH, videos)
    save_json(VIDEOS_PATH, videos)
    left = sum(1 for v in videos if not (v.get("meta") or {}).get("cover"))
    print(f"done. still without cover: {left}", flush=True)


def main():
    global DELAY
    args = sys.argv[1:]
    minutes = float(args[args.index("--minutes") + 1]) if "--minutes" in args else 0
    if "--delay" in args:
        DELAY = float(args[args.index("--delay") + 1])
    retry_nf = "--retry-notfound" in args
    deadline = time.time() + minutes * 60 if minutes else None

    videos = load_json(VIDEOS_PATH, [])
    if "--covers" in args:
        backfill_covers(videos)
        return
    todo = [v for v in videos if v.get("code") and (
        not v.get("meta_status") or v["meta_status"] == "error"
        or (retry_nf and v["meta_status"] == "notfound"))]
    print(f"{len(todo)} videos need metadata", flush=True)
    cache = {}
    blocked_streak = 0
    for i, v in enumerate(todo, 1):
        if deadline and time.time() > deadline:
            print("time budget reached; remaining videos will be done next run", flush=True)
            break
        code = v["code"]
        meta, stop = None, False
        while True:
            try:
                if code not in cache:
                    cache[code] = lookup(code)
                meta = cache[code]
                blocked_streak = 0
                break
            except RateLimited as e:
                blocked_streak += 1
                if blocked_streak > 6 or (deadline and time.time() > deadline):
                    stop = True
                    break
                wait = 60 * blocked_streak
                print(f"   rate limited ({e}); waiting {wait}s then retrying", flush=True)
                time.sleep(wait)
        if stop:
            print("source keeps refusing requests; stopping this run (resumes next run)", flush=True)
            break
        v["meta_at"] = now_iso()
        if meta:
            v["meta"] = meta
            v["meta_status"] = "ok"
        else:
            v["meta_status"] = "notfound"
        print(f"[{i}/{len(todo)}] {code}: {v['meta_status']} {(meta or {}).get('title','')[:40]}", flush=True)
        if i % 20 == 0:
            save_json(VIDEOS_PATH, videos)
    save_json(VIDEOS_PATH, videos)
    ok = sum(1 for v in videos if v.get("meta_status") == "ok")
    print(f"done. with metadata: {ok}/{len(videos)}", flush=True)


if __name__ == "__main__":
    main()
