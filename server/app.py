"""LTX 影片檢索 — web server.

Serves the single-page site and a small JSON API:
  login (site password from .env), video data, favorites saved to my PikPak,
  streaming links for favorites, and the 更新來源 job with live progress.
"""
import asyncio
import hashlib
import hmac
import ipaddress
import mimetypes
import os
import re
import secrets
import shutil
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
sys.path.insert(0, SCRIPTS)

from fastapi import Depends, FastAPI, HTTPException, Request, Response  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse  # noqa: E402
from urllib.parse import quote  # noqa: E402

from common import DATA_DIR, STATE_PATH, VIDEOS_PATH, load_json, now_iso, save_json  # noqa: E402
from pikpak import PikPak, PikPakError  # noqa: E402
from scan import scan  # noqa: E402
import nas  # noqa: E402

SEED_DIR = os.path.join(ROOT, "seed")
FAV_PATH = os.path.join(DATA_DIR, "favorites.json")
INDEX = os.path.join(ROOT, "index.html")
SITE_PASSWORD = os.environ.get("SITE_PASSWORD", "")
COOKIE = "ltx_session"
SESSION_DAYS = 30

os.makedirs(DATA_DIR, exist_ok=True)
# First start: copy the bundled database into the data volume.
for name in ("videos.json", "state.json", "favorites.json"):
    dst = os.path.join(DATA_DIR, name)
    src = os.path.join(SEED_DIR, name)
    if not os.path.exists(dst) and os.path.exists(src):
        shutil.copy(src, dst)


def _secret():
    s = os.environ.get("SESSION_SECRET", "")
    if s:
        return s.encode()
    path = os.path.join(DATA_DIR, ".session_secret")
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write(secrets.token_hex(32))
        os.chmod(path, 0o600)
    return open(path).read().strip().encode()


SECRET = _secret()


def _sign(exp):
    return f"{exp}.{hmac.new(SECRET, str(exp).encode(), hashlib.sha256).hexdigest()}"


def _valid(token):
    exp, _, mac = (token or "").rpartition(".")
    if not exp.isdigit():
        return False
    good = hmac.new(SECRET, exp.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(mac, good) and int(exp) > time.time()


def auth(request: Request):
    if not _valid(request.cookies.get(COOKIE)):
        raise HTTPException(401, "請先登入")


# ---------- LAN or not ----------
# A visitor is on the LAN when their address is private, or when it is the home's own
# public address: at home, the browser and the server sit behind the same router, so
# requests to the public name arrive from the home's public IP (or, over IPv6, from the
# same /64). The server learns that address by asking Cloudflare's trace endpoint what
# it sees, since a proxied host name resolves to the proxy, not to the home.
_DNS = {}
_OWN = {"until": 0.0, "ips": set()}
TRACE_URLS = ("https://1.1.1.1/cdn-cgi/trace", "https://[2606:4700:4700::1111]/cdn-cgi/trace")


async def _host_ips(host):
    hit = _DNS.get(host)
    if hit and hit[0] > time.time():
        return hit[1]
    try:
        infos = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(host, None), 3)
        ips = {i[4][0] for i in infos}
    except Exception:
        ips = set()
    _DNS[host] = (time.time() + 300, ips)
    return ips


async def _own_public_ips():
    if _OWN["until"] > time.time():
        return _OWN["ips"]
    import httpx

    async def one(client, url):
        try:
            r = await client.get(url)
            m = re.search(r"^ip=(\S+)$", r.text, re.M)
            return {m.group(1)} if m else set()
        except Exception:
            return set()

    async with httpx.AsyncClient(timeout=4) as client:
        found = await asyncio.gather(*(one(client, u) for u in TRACE_URLS))
    ips = set().union(*found)
    _OWN.update(ips=ips, until=time.time() + (600 if ips else 60))
    if ips:
        print("own public address:", ", ".join(sorted(ips)), flush=True)
    return ips


def _same_site(a, b):
    try:
        x, y = ipaddress.ip_address(a), ipaddress.ip_address(b)
    except ValueError:
        return False
    if x.version != y.version:
        return False
    if x.version == 6:
        return ipaddress.ip_network(f"{x}/64", strict=False) == ipaddress.ip_network(f"{y}/64", strict=False)
    return x == y


async def lan_check(request: Request):
    ip = request.client.host if request.client else ""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False, "unknown"
    if addr.is_private or addr.is_loopback or addr.is_link_local:
        return True, "private"
    if any(_same_site(ip, own) for own in await _own_public_ips()):
        return True, "home-public-ip"
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    host = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    try:
        ipaddress.ip_address(host.strip("[]"))
        return False, "public"  # reached by IP: nothing to compare with
    except ValueError:
        pass
    if host and ip in await _host_ips(host):
        return True, "same-public-ip"
    return False, "public"


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
pk = PikPak()
NO_CACHE = {"Cache-Control": "no-store"}


@app.exception_handler(PikPakError)
async def _pikpak_error(_, e):
    return JSONResponse({"detail": str(e)}, status_code=502)


@app.get("/")
async def index():
    return FileResponse(INDEX, headers=NO_CACHE)


@app.get("/healthz")
async def healthz():
    return {"ok": True}


# ---------- login ----------
@app.post("/api/login")
async def login(request: Request, response: Response):
    if not SITE_PASSWORD:
        raise HTTPException(500, "伺服器沒有設定 SITE_PASSWORD")
    body = await request.json()
    if not hmac.compare_digest(str(body.get("password", "")).strip().encode(), SITE_PASSWORD.encode()):
        await asyncio.sleep(1.5)  # slow down guessing
        raise HTTPException(401, "密碼錯誤")
    exp = int(time.time()) + SESSION_DAYS * 86400
    secure = request.url.scheme == "https"
    response.set_cookie(COOKIE, _sign(exp), max_age=SESSION_DAYS * 86400, httponly=True,
                        samesite="lax", secure=secure)
    return {"ok": True}


@app.post("/api/logout")
async def logout(response: Response):
    response.delete_cookie(COOKIE)
    return {"ok": True}


@app.get("/api/me", dependencies=[Depends(auth)])
async def me():
    return {"ok": True}


# ---------- data ----------
@app.get("/api/videos", dependencies=[Depends(auth)])
async def videos():
    return FileResponse(VIDEOS_PATH, media_type="application/json", headers=NO_CACHE)


@app.get("/api/state", dependencies=[Depends(auth)])
async def state():
    return JSONResponse(load_json(STATE_PATH, {}), headers=NO_CACHE)


# ---------- favorites ----------
FAV_LOCK = asyncio.Lock()
BUSY = set()


_VCACHE = {"key": None, "by_id": {}}


def _video(vid):
    # Video seeking sends many range requests: reread the 5 MB database only when it changed.
    try:
        st = os.stat(VIDEOS_PATH)
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    if key != _VCACHE["key"]:
        _VCACHE.update(key=key, by_id={x["id"]: x for x in load_json(VIDEOS_PATH, [])})
    v = _VCACHE["by_id"].get(vid)
    if not v:
        raise HTTPException(404, "找不到這部影片")
    return v


async def _set_fav(vid, entry):
    async with FAV_LOCK:
        favs = load_json(FAV_PATH, {})
        if entry is None:
            favs.pop(vid, None)
        else:
            favs[vid] = entry
        save_json(FAV_PATH, favs)
        return favs


class _Busy:
    def __init__(self, vid):
        self.vid = vid

    def __enter__(self):
        if self.vid in BUSY:
            raise HTTPException(409, "這部影片正在處理中")
        BUSY.add(self.vid)

    def __exit__(self, *a):
        BUSY.discard(self.vid)


@app.get("/api/favorites", dependencies=[Depends(auth)])
async def favorites():
    return JSONResponse(load_json(FAV_PATH, {}), headers=NO_CACHE)


@app.post("/api/favorites/{vid}", dependencies=[Depends(auth)])
async def add_favorite(vid: str):
    v = _video(vid)
    with _Busy(vid):
        cur = load_json(FAV_PATH, {}).get(vid)
        if nas.has_nas(v):
            # On the NAS: a favorite is just a mark here; PikPak is left alone.
            if cur:
                return {"ok": True, "fav": cur}
            entry = {"local": True, "at": now_iso(), "code": v.get("code", "")}
            await _set_fav(vid, entry)
            return {"ok": True, "fav": entry}
        if cur and cur.get("my_id") and await pk.find_saved(cur["my_id"]):
            return {"ok": True, "fav": cur}
        my_id, folder = await pk.save(vid)
        entry = {"my_id": my_id, "my_folder": folder, "at": now_iso(), "code": v.get("code", "")}
        await _set_fav(vid, entry)
        return {"ok": True, "fav": entry}


@app.delete("/api/favorites/{vid}", dependencies=[Depends(auth)])
async def remove_favorite(vid: str):
    cur = load_json(FAV_PATH, {}).get(vid)
    if not cur:
        return {"ok": True, "trashed": False}
    with _Busy(vid):
        trashed = await pk.trash(cur["my_id"]) if cur.get("my_id") else False
        await _set_fav(vid, None)
        return {"ok": True, "trashed": trashed, "local": not cur.get("my_id")}


@app.get("/api/play/{vid}", dependencies=[Depends(auth)])
async def play(vid: str, request: Request):
    v = _video(vid)
    on_nas, on_pk = nas.has_nas(v), nas.has_pikpak(v)
    lan, why = await lan_check(request)
    want = request.query_params.get("src")
    if want not in ("nas", "pikpak") or (want == "nas" and not on_nas) or (want == "pikpak" and not on_pk):
        # Auto: the NAS at home (less latency), PikPak outside; whichever exists otherwise.
        want = "nas" if on_nas and (lan or not on_pk) else "pikpak"
    print(f"play src={want} lan={lan} ({why}) nas={on_nas} pikpak={on_pk}", flush=True)
    alt = {"nas": "pikpak" if on_pk else "", "pikpak": "nas" if on_nas else ""}[want]
    base = {"source": want, "alt": alt, "lan": lan, "folder_url": v.get("folder_url", "")}
    if want == "nas":
        if not nas.file_path(v):
            raise HTTPException(404, "NAS 上找不到這個檔案，請先按「NAS更新」")
        url = f"api/nas/{quote(vid)}?t={nas.sign_stream(SECRET, vid)}"
        name = v.get("name", "")
        return {**base, "name": name, "mime": mimetypes.guess_type(name)[0] or "",
                "stream": url, "download": url + "&dl=1"}
    cur = load_json(FAV_PATH, {}).get(vid)
    if not (cur and cur.get("my_id")):
        # Not saved in my PikPak: play the file straight from the source share.
        info = await pk.share_play_info(v["id"])
        _probe_later(info, request)
        return {**info, **base, "from_share": True}
    info = await pk.play_info(cur["my_id"])
    if info is None:
        # Deleted in PikPak directly: fix the list.
        await _set_fav(vid, None)
        return JSONResponse({"missing": True}, status_code=410)
    _probe_later(info, request)
    return {**base, **info}


_PROBES = set()


def _probe_later(info, request):
    """Log what PikPak's links answer (status and type only), to see why a browser can't play them."""
    origin = f"{request.url.scheme}://{request.headers.get('host', '')}/"
    t = asyncio.create_task(_probe(info, origin))
    _PROBES.add(t)
    t.add_done_callback(_PROBES.discard)


async def _probe(info, origin):
    import httpx
    out = []
    async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
        for kind in ("stream", "download"):
            url = info.get(kind)
            if not url:
                out.append(f"{kind}=none")
                continue
            for ref in ("", origin):
                h = {"Range": "bytes=0-1", "User-Agent": "Mozilla/5.0"}
                if ref:
                    h["Referer"] = ref
                try:
                    r = await client.get(url, headers=h)
                    out.append(f"{kind}{'+ref' if ref else ''}={r.status_code} {r.headers.get('content-type', '-')} "
                               f"{r.headers.get('content-range', '')} acao={r.headers.get('access-control-allow-origin', '-')}")
                except Exception as e:
                    out.append(f"{kind}{'+ref' if ref else ''}=ERR {type(e).__name__}")
            if url == info.get("stream") and kind == "stream" and info.get("download") == url:
                break
    print("pikpak probe: mime=" + (info.get("mime") or "-") + " | " + " | ".join(out), flush=True)
    url = info.get("stream") or info.get("download")
    if url:
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
                r = await client.get(url, headers={"Range": "bytes=0-1048575", "User-Agent": "Mozilla/5.0"})
            head = r.content
            tags = [t for t in (b"ftyp", b"moov", b"mdat", b"avc1", b"hvc1", b"hev1", b"av01", b"mp4a", b"ac-3") if t in head]
            print(f"pikpak head: first16={head[:16].hex()} brand={head[8:12]!r} tags={[t.decode() for t in tags]} "
                  f"mkv={head[:4] == bytes.fromhex('1a45dfa3')} ts={head[:1] == b'G'}", flush=True)
        except Exception as e:
            print("pikpak head: ERR", type(e).__name__, flush=True)


@app.get("/api/nas/{vid}")
async def nas_stream(vid: str, request: Request):
    # Cookie for the site's own player; a signed link for external players.
    if not (_valid(request.cookies.get(COOKIE)) or nas.valid_stream(SECRET, vid, request.query_params.get("t"))):
        raise HTTPException(401, "請先登入")
    path = nas.file_path(_video(vid))
    if not path:
        raise HTTPException(404, "NAS 上找不到這個檔案")
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    if request.query_params.get("dl") == "1":
        return FileResponse(path, media_type=mime, filename=os.path.basename(path))
    return FileResponse(path, media_type=mime)


# ---------- 更新來源 ----------
STAGES = {
    "pikpak": [("scan", "掃描 PikPak", 25), ("meta", "抓番號資料", 65), ("covers", "補封面", 10)],
    "nas": [("scan", "掃描 NAS", 10), ("meta", "抓番號資料", 80), ("covers", "補封面", 10)],
}
JOB = {"running": False, "ok": None, "log": []}


def _log(line):
    JOB["log"].append(line)
    del JOB["log"][:-200]


def _progress(stage, done, total, text=""):
    JOB.update(stage=stage, stage_done=done, stage_total=total)
    if text:
        _log(text)
    pct = 0.0
    for key, _, w in STAGES[JOB.get("source", "pikpak")]:
        if key == stage:
            pct += w * (done / total if total else 0)
            break
        pct += w
    JOB["pct"] = round(pct, 1)


async def _script(stage, args):
    _progress(stage, 0, 0)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-u", *args, cwd=SCRIPTS, env={**os.environ, "DATA_DIR": DATA_DIR},
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    total = 0
    async for raw in proc.stdout:
        line = raw.decode("utf-8", "replace").rstrip()
        m = re.match(r"(\d+) videos (?:need metadata|without cover)", line)
        if m:
            total = int(m.group(1))
        m = re.match(r"\[(\d+)/(\d+)\]", line)
        if m:
            _progress(stage, int(m.group(1)), int(m.group(2)), line)
        else:
            _progress(stage, JOB.get("stage_done", 0), total, line)
    if await proc.wait() != 0:
        raise RuntimeError(f"{args[0]} 結束代碼 {proc.returncode}")


async def _run_update(full=False, source="pikpak"):
    try:
        if source == "nas":
            res = nas.scan(lambda d, t, text: _progress("scan", d, t, text))
            _log(f"NAS 掃描完成：共 {res['total']} 部")
        else:
            res = await scan(pk, lambda d, t, text: _progress("scan", d, t, text), full=full)
            # A video that is new in PikPak may already be on the NAS: join them.
            nas.merge()
            _log(f"掃描完成：新增 {res['added']}、移除 {res['removed']}，共 {res['total']} 部")
        JOB["added"] = res["added"]
        await _script("meta", ["fetch_meta.py", "--minutes", "240"])
        await _script("covers", ["fetch_meta.py", "--covers"])
        JOB.update(ok=True, pct=100)
    except Exception as e:  # report, keep what was saved so far
        JOB.update(ok=False, error=str(e))
        _log(f"錯誤：{e}")
    finally:
        JOB.update(running=False, finished_at=now_iso())


@app.post("/api/update", dependencies=[Depends(auth)])
async def start_update(request: Request):
    if JOB["running"]:
        return {"ok": True, "already": True}
    full = (request.query_params.get("full") == "1")
    source = "nas" if request.query_params.get("source") == "nas" else "pikpak"
    JOB.clear()
    JOB.update(running=True, ok=None, error="", started_at=now_iso(), finished_at="", stage="scan",
               stage_done=0, stage_total=0, pct=0, log=[], added=None, source=source)
    asyncio.create_task(_run_update(full, source))
    return {"ok": True}


@app.get("/api/update", dependencies=[Depends(auth)])
async def update_status():
    return JSONResponse({**JOB, "log": JOB.get("log", [])[-15:],
                         "stages": [{"key": k, "name": n} for k, n, _ in STAGES[JOB.get("source", "pikpak")]]},
                        headers=NO_CACHE)
