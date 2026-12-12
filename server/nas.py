"""Videos stored on the NAS as a second source, next to the PikPak share.

The NAS folder is mounted read-only into the container (NAS_VIDEO_DIR). A scan
lists its video files into data/nas_files.json; merge() then folds that list
into videos.json:

- a NAS file whose 番號 matches a PikPak video is attached to that record
  (sources ["pikpak", "nas"]);
- any other NAS file gets its own record (sources ["nas"]) with a stable id
  derived from its path, so metadata and favorites survive rescans.

merge() is idempotent and runs after both the NAS scan and the PikPak scan, so
a video that later shows up in PikPak joins its NAS record instead of
appearing twice.
"""
import hashlib
import hmac
import os
import time

from common import (DATA_DIR, STATE_PATH, VIDEO_EXT, VIDEOS_PATH, load_json,
                    now_iso, parse_code, save_json)

NAS_DIR = os.environ.get("NAS_VIDEO_DIR", "/media/nas")
NAS_LIST = os.path.join(DATA_DIR, "nas_files.json")
FAV_PATH = os.path.join(DATA_DIR, "favorites.json")
SKIP_DIR_PREFIXES = ("@", ".", "#")  # Synology @eaDir, #recycle, hidden folders


class NasError(Exception):
    pass


def sources(v):
    # Records from before the NAS source existed are PikPak records.
    return v.get("sources") or ["pikpak"]


def has_pikpak(v):
    return "pikpak" in sources(v)


def has_nas(v):
    return "nas" in sources(v) and bool((v.get("nas") or {}).get("rel"))


def nas_id(rel):
    return "nas-" + hashlib.sha1(rel.encode("utf-8")).hexdigest()[:20]


# ---------- scan ----------
SETTLE = 120  # seconds: a file written to more recently than this is still downloading


def list_files(root=None, settle=0):
    root = root or NAS_DIR
    cutoff = time.time() - settle
    if not os.path.isdir(root):
        raise NasError("找不到 NAS 影片資料夾，請確認容器有掛載（NAS_VIDEO_DIR）")
    out = []
    for cur, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith(SKIP_DIR_PREFIXES))
        for name in files:
            if name.startswith(".") or os.path.splitext(name)[1].lower() not in VIDEO_EXT:
                continue
            full = os.path.join(cur, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            if settle and st.st_mtime > cutoff:
                continue
            out.append({"rel": os.path.relpath(full, root), "size": st.st_size, "mtime": int(st.st_mtime)})
    out.sort(key=lambda x: x["rel"])
    return out


def scan(progress=lambda done, total, text: None, root=None):
    files = list_files(root, SETTLE)
    before = {f["rel"] for f in load_json(NAS_LIST, None) or []}
    fresh = [f["rel"] for f in files if f["rel"] not in before]
    progress(1, 2, f"NAS 上找到 {len(files)} 個影片檔，其中 {len(fresh)} 個是新檔案")
    save_json(NAS_LIST, files)
    res = merge()
    state = load_json(STATE_PATH, {})
    state.update(nas_last_scan=now_iso(), nas_last_added=len(fresh), nas_files=len(files))
    save_json(STATE_PATH, state)
    progress(2, 2, f"NAS：{len(fresh)} 個新檔案（{res['added']} 部是新影片，其餘併入 PikPak 上已有的同一部）、"
                   f"移除 {res['removed']}；全部 {res['linked']} 部兩邊都有，{res['nas_only']} 部只在 NAS")
    res["fresh"] = len(fresh)
    return res


# ---------- merge ----------
def merge(videos_path=VIDEOS_PATH, list_path=NAS_LIST, fav_path=FAV_PATH):
    """Fold the saved NAS file list into videos.json (and move favorites along). Idempotent."""
    files = load_json(list_path, None)
    videos = load_json(videos_path, [])
    if files is None:  # NAS never scanned: nothing to fold in
        return {"added": 0, "removed": 0, "linked": 0, "nas_only": 0, "total": len(videos)}
    favs = load_json(fav_path, {})
    scan_time = now_iso()

    pk_records, nas_only = [], {}
    for v in videos:
        if has_pikpak(v):
            v.pop("nas", None)
            v["sources"] = ["pikpak"]
            pk_records.append(v)
        elif (v.get("nas") or {}).get("rel"):
            nas_only[v["nas"]["rel"]] = v
    by_code = {}
    for v in pk_records:
        if v.get("code"):
            by_code.setdefault(v["code"].upper(), v)

    out_nas, linked, added = [], 0, 0
    for f in files:
        rel = f["rel"]
        name = os.path.basename(rel)
        code = parse_code(name)
        info = {"rel": rel, "size": f["size"], "mtime": f["mtime"]}
        old = nas_only.pop(rel, None)
        target = by_code.get(code.upper()) if code else None
        if target is not None and "nas" not in target:
            target["nas"] = info
            target["sources"] = ["pikpak", "nas"]
            linked += 1
            if old is not None:
                # It was NAS-only before: keep what we knew about it on the joined record.
                if old.get("meta") and not target.get("meta"):
                    for k in ("meta", "meta_status", "meta_at"):
                        if k in old:
                            target[k] = old[k]
                if old["id"] in favs and target["id"] not in favs:
                    favs[target["id"]] = {**favs[old["id"]], "local": True}
                favs.pop(old["id"], None)
            continue
        rec = old or {
            "id": nas_id(rel), "folder_url": "", "thumb": "", "duration": 0,
            "pikpak_time": "", "imported_at": scan_time, "meta_status": "",
        }
        if old is None:
            added += 1
        rec.update(name=name, path=os.path.dirname(rel), size=f["size"], nas=info, sources=["nas"])
        if not rec.get("code"):
            rec["code"] = code
        out_nas.append(rec)

    # NAS-only records whose file is gone.
    removed = len(nas_only)
    for v in nas_only.values():
        favs.pop(v["id"], None)

    out = pk_records + out_nas
    out.sort(key=lambda v: (v.get("imported_at", ""), v.get("pikpak_time", "")), reverse=True)
    save_json(videos_path, out)
    save_json(fav_path, favs)
    return {"added": added, "removed": removed, "linked": linked, "nas_only": len(out_nas), "total": len(out)}


# ---------- streaming ----------
def file_path(v, root=None):
    """Absolute path of a record's NAS file, refusing anything outside the NAS folder."""
    root = os.path.realpath(root or NAS_DIR)
    rel = (v.get("nas") or {}).get("rel")
    if not rel:
        return None
    full = os.path.realpath(os.path.join(root, rel))
    if os.path.commonpath([full, root]) != root or not os.path.isfile(full):
        return None
    return full


# Stream links carry their own signature so external players (no cookie) can open them.
# The message is prefixed and bound to the video id, so it can never pass as a login cookie.
STREAM_TTL = 12 * 3600


def sign_stream(secret, vid, now=None):
    exp = int(now or time.time()) + STREAM_TTL
    mac = hmac.new(secret, f"nas-stream|{vid}|{exp}".encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{mac}"


def valid_stream(secret, vid, token, now=None):
    exp, _, mac = (token or "").partition(".")
    if not exp.isdigit() or int(exp) < (now or time.time()):
        return False
    good = hmac.new(secret, f"nas-stream|{vid}|{exp}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(mac, good)
