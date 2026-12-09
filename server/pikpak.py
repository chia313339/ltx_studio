"""Server-side PikPak access with the owner's own account (from .env).

The session (refresh token) is kept in data/pikpak_session.json so the server
does not sign in again on every restart. If PikPak asks for an interactive
verification, signing in fails with a message and the owner has to sign in
once in a browser; nothing here tries to get around that.
"""
import asyncio
import json
import os
from urllib.parse import urlparse

from pikpakapi import PikPakApi
from pikpakapi.PikpakException import PikpakException

from common import DATA_DIR, SHARE_URL, load_json, save_json

API = "https://api-drive.mypikpak.com/drive/v1"
SESSION_PATH = os.path.join(DATA_DIR, "pikpak_session.json")
FAV_FOLDER_NAME = os.environ.get("PIKPAK_FAV_FOLDER", "LTX收藏")


class PikPakError(Exception):
    pass


class PikPak:
    def __init__(self):
        self.client = None
        self.call_lock = asyncio.Lock()   # one request at a time: avoids racing token refreshes
        self.login_lock = asyncio.Lock()
        self.share_id = urlparse(SHARE_URL).path.split("/")[2]
        self.pass_code_token = None
        self.fav_folder_id = None

    # ---------- session ----------
    async def _persist(self, client, **_):
        save_json(SESSION_PATH, {"refresh_token": client.refresh_token, "user_id": client.user_id})
        os.chmod(SESSION_PATH, 0o600)

    async def _client(self):
        if self.client:
            return self.client
        async with self.login_lock:
            if self.client:
                return self.client
            user = os.environ.get("PIKPAK_USERNAME", "")
            pw = os.environ.get("PIKPAK_PASSWORD", "")
            if not user or not pw:
                raise PikPakError("伺服器沒有設定 PIKPAK_USERNAME / PIKPAK_PASSWORD（.env）")
            c = PikPakApi(username=user, password=pw, httpx_client_args={"timeout": 30},
                          token_refresh_callback=self._persist)
            saved = load_json(SESSION_PATH, None) or {}
            ok = False
            if saved.get("refresh_token"):
                c.refresh_token = saved["refresh_token"]
                c.user_id = saved.get("user_id")
                try:
                    await c.refresh_access_token()  # persists via callback
                    ok = True
                except Exception:
                    ok = False
            if not ok:
                try:
                    await c.login()
                except PikpakException as e:
                    msg = str(e)
                    if "captcha" in msg.lower():
                        msg = "PikPak 要求額外驗證，請先用瀏覽器登入 mypikpak.com 一次再重試"
                    raise PikPakError(f"PikPak 登入失敗：{msg}")
                await self._persist(c)
            self.client = c
            return c

    async def get(self, path, params=None):
        c = await self._client()
        async with self.call_lock:
            try:
                return await c._request_get(API + path, params=params)
            except PikpakException as e:
                raise PikPakError(str(e))

    async def post(self, path, data):
        c = await self._client()
        async with self.call_lock:
            try:
                return await c._request_post(API + path, data=data)
            except PikpakException as e:
                raise PikPakError(str(e))

    # ---------- the source share ----------
    async def share_root(self):
        r = await self.get("/share", {"share_id": self.share_id, "pass_code_token": "", "limit": 100,
                                      "thumbnail_size": "SIZE_SMALL"})
        self.pass_code_token = r.get("pass_code_token", "")
        return r.get("files", [])

    async def share_list(self, parent_id):
        if self.pass_code_token is None:
            await self.share_root()
        out, token = [], ""
        while True:
            params = {"limit": 100, "thumbnail_size": "SIZE_LARGE", "order": 6, "folders_first": "true",
                      "share_id": self.share_id, "parent_id": parent_id,
                      "pass_code_token": self.pass_code_token}
            if token:
                params["page_token"] = token
            d = await self.get("/share/detail", params)
            out.extend(d.get("files", []))
            token = d.get("next_page_token") or ""
            if not token:
                return out
            await asyncio.sleep(0.4)

    # ---------- my drive ----------
    async def list_my(self, parent_id):
        out, token = [], ""
        while True:
            params = {"parent_id": parent_id, "limit": 500, "thumbnail_size": "SIZE_SMALL",
                      "filters": json.dumps({"trashed": {"eq": False}})}
            if token:
                params["page_token"] = token
            d = await self.get("/files", params)
            out.extend(d.get("files", []))
            token = d.get("next_page_token") or ""
            if not token:
                return out

    async def fav_folder(self):
        if self.fav_folder_id:
            return self.fav_folder_id
        root = await self.list_my("")
        f = next((x for x in root if x.get("kind") == "drive#folder" and x.get("name") == FAV_FOLDER_NAME), None)
        if not f:
            r = await self.post("/files", {"kind": "drive#folder", "parent_id": "", "name": FAV_FOLDER_NAME})
            f = r.get("file") or r
        self.fav_folder_id = f["id"]
        return self.fav_folder_id

    async def find_saved(self, my_id):
        """The saved copy inside the favorites folder, or None if it is gone (deleted/trashed/moved)."""
        for attempt in range(2):
            try:
                folder = await self.fav_folder()
                return next((f for f in await self.list_my(folder) if f["id"] == my_id), None)
            except PikPakError:
                if attempt:
                    raise
                self.fav_folder_id = None  # folder may have been removed; look it up again

    async def save(self, file_id):
        """Copy one file from the share into the favorites folder; returns (my_id, folder_id)."""
        folder = await self.fav_folder()
        if self.pass_code_token is None:
            await self.share_root()
        res = await self.post("/share/restore", {
            "share_id": self.share_id, "pass_code_token": self.pass_code_token,
            "file_ids": [file_id], "params": {"trace_file_ids": file_id}})
        trace = (res.get("params") or {}).get("trace_file_ids")
        if res.get("restore_status") != "RESTORE_COMPLETE" or not trace:
            task_id = res.get("restore_task_id")
            if not task_id:
                raise PikPakError(f"保存失敗：{res.get('restore_status') or res}")
            for _ in range(80):
                t = await self.get(f"/tasks/{task_id}")
                if t.get("phase") == "PHASE_TYPE_COMPLETE":
                    trace = (t.get("params") or {}).get("trace_file_ids")
                    break
                if t.get("phase") == "PHASE_TYPE_ERROR":
                    raise PikPakError(t.get("message") or "保存失敗")
                await asyncio.sleep(1.5)
        try:
            m = json.loads(trace)
            my_id = m.get(file_id) or next(iter(m.values()), "")
        except (TypeError, ValueError):
            my_id = str(trace or "").split(",")[0]
        if not my_id:
            raise PikPakError("保存後找不到新檔案")
        await self.post("/files:batchMove", {"ids": [my_id], "to": {"parent_id": folder}})
        return my_id, folder

    async def trash(self, my_id):
        """Move a saved copy to the trash. Only ever touches files inside the favorites folder."""
        f = await self.find_saved(my_id)
        if not f:
            return False
        await self.post("/files:batchTrash", {"ids": [my_id]})
        return True

    @staticmethod
    def _links(d, fallback_name=""):
        medias = [m for m in d.get("medias") or [] if (m.get("link") or {}).get("url")]
        medias.sort(key=lambda m: (not m.get("is_origin"), not m.get("is_default")))
        summary = [{k: m.get(k) for k in ("media_name", "is_origin", "is_default", "is_visible")}
                   | {k: (m.get("video") or {}).get(k) for k in ("video_codec", "audio_codec", "width", "height", "bit_rate")}
                   | {"link_type": (m.get("link") or {}).get("type", "")}
                   for m in d.get("medias") or []]
        print("pikpak medias:", json.dumps(summary, ensure_ascii=False), flush=True)
        return {
            "name": d.get("name") or fallback_name,
            "mime": d.get("mime_type") or "",
            "stream": medias[0]["link"]["url"] if medias else "",
            "download": d.get("web_content_link") or "",
        }

    async def play_info(self, my_id):
        """Streaming links for a saved copy, or None if it is gone."""
        f = await self.find_saved(my_id)
        if not f:
            return None
        c = await self._client()
        async with self.call_lock:
            try:
                d = await c.get_download_url(my_id)
            except PikpakException as e:
                raise PikPakError(str(e))
        info = self._links(d, f.get("name"))
        info["folder_url"] = f"https://mypikpak.com/drive/all/{f.get('parent_id', '')}"
        return info

    async def share_play_info(self, file_id):
        """Streaming links for a file straight from the source share (what its web page plays)."""
        if self.pass_code_token is None:
            await self.share_root()
        c = await self._client()
        async with self.call_lock:
            try:
                r = await c.captcha_init(action="GET:/drive/v1/share/file_info")
                c.captcha_token = r.get("captcha_token")
                d = await c._request_get(API + "/share/file_info", params={
                    "share_id": self.share_id, "file_id": file_id,
                    "pass_code_token": self.pass_code_token})
            except PikpakException as e:
                raise PikPakError(str(e))
            finally:
                c.captcha_token = None
        f = d.get("file_info") or d.get("file") or d
        info = self._links(f)
        if not info["stream"] and not info["download"]:
            # Shape only, never the links themselves.
            print(f"share/file_info gave no link; status={d.get('share_status')} keys={sorted(d)} "
                  f"file_keys={sorted(f) if isinstance(f, dict) else type(f).__name__} "
                  f"medias={len(f.get('medias') or []) if isinstance(f, dict) else '-'}", flush=True)
        return info
