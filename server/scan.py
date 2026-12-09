"""Incremental scan of the source share through the PikPak API (signed in as the owner).

Only top-level folders whose file count / modified time changed since the last
scan are listed again. Same record format as the old browser-based scanner.
"""
import asyncio

from common import (STATE_PATH, VIDEOS_PATH, VIDEO_EXT, load_json,
                    now_iso, parse_code, save_json)
from nas import has_pikpak

PIKPAK_FIELDS = ("parent_id", "top_id", "link_v", "pikpak_time")


B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
LINK_VERSION = 2  # bump to force a full rescan that rewrites every folder_url


def _url_segment(share_id, file_id):
    """The id PikPak's share page shows in its URL for a folder.

    The web app writes each folder as the file id XOR the share id (character by
    character, as base64url digits, without the trailing "o2"), then "o2_" and
    the file id's first three characters.
    """
    a, b = file_id[:-2], share_id[:-2]
    if not (file_id.endswith("o2") and share_id.endswith("o2") and len(a) == len(b)
            and all(c in B64 for c in a + b)):
        return None
    return "".join(B64[B64.index(x) ^ B64.index(y)] for x, y in zip(a, b)) + "o2_" + file_id[:3]


def folder_link(pk, chain):
    """Link to a folder of the share, given the folder ids from the share root down to it."""
    base = f"https://mypikpak.com/s/{pk.share_id}"
    segs = [_url_segment(pk.share_id, fid) for fid in chain]
    if not chain or None in segs:
        return base
    return base + "/" + "/".join(segs)


async def _walk(pk, chain, path, sink):
    folder_id = chain[-1]
    for f in await pk.share_list(folder_id):
        if f.get("kind") == "drive#folder":
            await _walk(pk, chain + [f["id"]], path + "/" + f["name"], sink)
            continue
        ext = (f.get("file_extension") or "").lower()
        if ext not in VIDEO_EXT and not (f.get("mime_type") or "").startswith("video/"):
            continue
        p = f.get("params") or {}
        sink.append({
            "id": f["id"], "name": f["name"], "path": path, "parent_id": folder_id,
            "folder_url": folder_link(pk, chain), "link_v": LINK_VERSION,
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
    prefix = []  # folder ids between the share root and the tracked folders
    for _ in range(3):
        folders = [f for f in items if f.get("kind") == "drive#folder"]
        if len(folders) == 1 and folders[0]["id"] not in folders_state and len(items) == 1:
            prefix.append(folders[0]["id"])
            items = await pk.share_list(folders[0]["id"])
        else:
            break
    top = [f for f in items if f.get("kind") == "drive#folder"]

    # Records with an older link format open only the share root: list everything once.
    if any(v.get("link_v") != LINK_VERSION for v in videos if has_pikpak(v)):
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
        await _walk(pk, prefix + [f["id"]], f["name"], found)
        seen = set()
        for v in found:
            v["top_id"] = f["id"]
            seen.add(v["id"])
            if v["id"] in by_id:
                by_id[v["id"]].update({k: v[k] for k in ("name", "path", "parent_id", "top_id", "folder_url", "link_v", "size", "duration", "thumb")})
                if not by_id[v["id"]].get("code"):
                    by_id[v["id"]]["code"] = v["code"]
            else:
                v["imported_at"] = scan_time
                v["meta_status"] = ""
                by_id[v["id"]] = v
                added += 1
        # Drop files that vanished from this folder (older records have no top_id: match by folder name).
        gone = [k for k, x in by_id.items() if k not in seen and has_pikpak(x) and (
            x.get("top_id") == f["id"] or (not x.get("top_id") and f["name"] in x.get("path", "").split("/")))]
        for vid in gone:
            x = by_id[vid]
            if (x.get("nas") or {}).get("rel"):
                # Still on the NAS: keep the record as a NAS-only video.
                for k in PIKPAK_FIELDS:
                    x.pop(k, None)
                x.update(sources=["nas"], folder_url="", thumb="")
                continue
            del by_id[vid]
            removed += 1
        folders_state[f["id"]] = {"name": f["name"], "sig": sig, "url": folder_link(pk, prefix + [f["id"]]), "scanned_at": scan_time}
        progress(i, len(changed), f"[{i}/{len(changed)}] {f['name'][:50]}（{len(found)} 部）")
        await asyncio.sleep(0.5)

    out = sorted(by_id.values(), key=lambda v: (v.get("imported_at", ""), v.get("pikpak_time", "")), reverse=True)
    save_json(VIDEOS_PATH, out)
    state["last_scan"] = scan_time
    state["last_scan_added"] = added
    save_json(STATE_PATH, state)
    return {"added": added, "removed": removed, "total": len(out), "folders": len(top), "changed": len(changed)}
