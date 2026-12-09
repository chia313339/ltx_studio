"""LTX 影片檢索 — web server.

Serves the single-page site and a small JSON API:
  login (site password from .env), video data, favorites saved to my PikPak,
  streaming links for favorites, and the 更新來源 job with live progress.
"""
import asyncio
import hashlib
import hmac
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

from common import DATA_DIR, STATE_PATH, VIDEOS_PATH, load_json, now_iso, save_json  # noqa: E402
from pikpak import PikPak, PikPakError  # noqa: E402
from scan import scan  # noqa: E402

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


def _video(vid):
    v = next((x for x in load_json(VIDEOS_PATH, []) if x["id"] == vid), None)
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
        if cur and await pk.find_saved(cur["my_id"]):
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
        trashed = await pk.trash(cur["my_id"])
        await _set_fav(vid, None)
        return {"ok": True, "trashed": trashed}


@app.get("/api/play/{vid}", dependencies=[Depends(auth)])
async def play(vid: str):
    cur = load_json(FAV_PATH, {}).get(vid)
    if not cur:
        # Not saved: play the file straight from the source share.
        v = _video(vid)
        info = await pk.share_play_info(v["id"])
        info["folder_url"] = v.get("folder_url", "")
        info["from_share"] = True
        return info
    info = await pk.play_info(cur["my_id"])
    if info is None:
        # Deleted in PikPak directly: fix the list.
        await _set_fav(vid, None)
        return JSONResponse({"missing": True}, status_code=410)
    return info


# ---------- 更新來源 ----------
STAGES = [("scan", "掃描 PikPak", 25), ("meta", "抓番號資料", 65), ("covers", "補封面", 10)]
JOB = {"running": False, "ok": None, "log": []}


def _log(line):
    JOB["log"].append(line)
    del JOB["log"][:-200]


def _progress(stage, done, total, text=""):
    JOB.update(stage=stage, stage_done=done, stage_total=total)
    if text:
        _log(text)
    pct = 0.0
    for key, _, w in STAGES:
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


async def _run_update(full=False):
    try:
        res = await scan(pk, lambda d, t, text: _progress("scan", d, t, text), full=full)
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
    JOB.clear()
    JOB.update(running=True, ok=None, error="", started_at=now_iso(), finished_at="", stage="scan",
               stage_done=0, stage_total=0, pct=0, log=[], added=None)
    asyncio.create_task(_run_update(full))
    return {"ok": True}


@app.get("/api/update", dependencies=[Depends(auth)])
async def update_status():
    return JSONResponse({**JOB, "log": JOB.get("log", [])[-15:],
                         "stages": [{"key": k, "name": n} for k, n, _ in STAGES]}, headers=NO_CACHE)
