"""Incremental scan of the source share through the PikPak API (signed in as the owner).

Only top-level folders whose file count / modified time changed since the last
scan are listed again. Same record format as the old browser-based scanner.
"""
import asyncio

from common import (STATE_PATH, VIDEOS_PATH, VIDEO_EXT, load_json,
                    now_iso, parse_code, save_json)


def folder_link(pk, folder_id):
    # PikPak's share page accepts a plain folder id and redirects to that folder.
    return f"https://mypikpak.com/s/{pk.share_id}/{folder_id}"


async def _walk(pk, folder_id, path, sink):
    for f in await pk.share_list(folder_id):
        if f.get("kind") == "drive#folder":
            await _walk(pk, f["id"], path + "/" + f["name"], sink)
            continue
        ext = (f.get("file_extension") or "").lower()
        if ext not in VIDEO_EXT and not (f.get("mime_type") or "").startswith("video/"):
            continue
        p = f.get("params") or {}
        sink.append({
            "id": f["id"], "name": f["name"], "path": path, "parent_id": folder_id,
            "folder_url": folder_link(pk, folder_id),
            "code": parse_code(f["name"]), "size": int(f.get("size") or 0),
            "duration": int(p.get("duration") or 0),
            "thumb": p.get("small_thumbnail") or f.get("thumbnail_link") or "",
            "pikpak_time": f.get("created_time") or f.get("modified_time") or "",
        })


async def scan(pk, progress=lambda done, total, text: None, full=False):
    videos = load_json(VIDEOS_PATH, [])
    state = load_json(STATE_PATH, {"folders": {}})
    by_id = {v["id"]: v for v in videos}
    folders_state = state.setdefault("folders", {})
    scan_time = now_iso()
    added = removed = 0

    # The share root is a wrapper folder; descend until we reach the folders we track.
    items = await pk.share_root()
    for _ in range(3):
        folders = [f for f in items if f.get("kind") == "drive#folder"]
        if len(folders) == 1 and folders[0]["id"] not in folders_state and len(items) == 1:
            items = await pk.share_list(folders[0]["id"])
        else:
            break
    top = [f for f in items if f.get("kind") == "drive#folder"]

    # Records from before parent_id was stored link only to the share root: list everything once.
    if any(not v.get("parent_id") for v in videos):
        full = True
    changed = []
    for f in top:
        p = f.get("params") or {}
        sig = f"{p.get('total_count')}|{f.get('modified_time')}"
        old = folders_state.get(f["id"])
        if full or not old or old.get("sig") != sig:
            changed.append((f, sig))
    progress(0, len(changed), f"{len(top)} 個資料夾，{len(changed)} 個有變動")

    for i, (f, sig) in enumerate(changed, 1):
        found = []
        await _walk(pk, f["id"], f["name"], found)
        seen = set()
        for v in found:
            v["top_id"] = f["id"]
            seen.add(v["id"])
            if v["id"] in by_id:
                by_id[v["id"]].update({k: v[k] for k in ("name", "path", "parent_id", "top_id", "folder_url", "size", "duration", "thumb")})
                if not by_id[v["id"]].get("code"):
                    by_id[v["id"]]["code"] = v["code"]
            else:
                v["imported_at"] = scan_time
                v["meta_status"] = ""
                by_id[v["id"]] = v
                added += 1
        # Drop files that vanished from this folder (older records have no top_id: match by folder name).
        gone = [k for k, x in by_id.items() if k not in seen and (
            x.get("top_id") == f["id"] or (not x.get("top_id") and f["name"] in x.get("path", "").split("/")))]
        for vid in gone:
            del by_id[vid]
            removed += 1
        folders_state[f["id"]] = {"name": f["name"], "sig": sig, "url": folder_link(pk, f["id"]), "scanned_at": scan_time}
        progress(i, len(changed), f"[{i}/{len(changed)}] {f['name'][:50]}（{len(found)} 部）")
        await asyncio.sleep(0.5)

    out = sorted(by_id.values(), key=lambda v: (v.get("imported_at", ""), v.get("pikpak_time", "")), reverse=True)
    save_json(VIDEOS_PATH, out)
    state["last_scan"] = scan_time
    state["last_scan_added"] = added
    save_json(STATE_PATH, state)
    return {"added": added, "removed": removed, "total": len(out), "folders": len(top), "changed": len(changed)}
