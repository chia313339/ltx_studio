# LTX 影片檢索

PikPak 分享「LTX大合集_yg归档」的影片索引站，以 Docker 容器部署。

- 通關密碼：`.env` 的 `SITE_PASSWORD`，由伺服器驗證，登入後 30 天有效
- 資料庫：`data/videos.json`（每部影片一筆）、`data/state.json`（各資料夾的掃描狀態）、`data/favorites.json`（收藏）

## 架構

| 檔案 | 作用 |
| --- | --- |
| `index.html` | 整個網站：登入、搜尋、每列 5 張縮圖、每頁 50 部、詳細頁、隨機推薦、收藏、站內播放、「pikpak更新」「NAS更新」 |
| `server/app.py` | FastAPI：登入、資料、收藏、播放連結、更新工作與進度 |
| `server/pikpak.py` | 用你的 PikPak 帳號操作：讀來源分享、保存到「LTX收藏」、移到回收站、取得播放連結 |
| `server/scan.py` | 增量掃描來源分享，**只重掃檔案數或修改時間有變的資料夾** |
| `server/nas.py` | NAS 影片資料夾：掃描、和 PikPak 同番號的影片合併成一筆（`sources`）、串流路徑與簽名 |
| `scripts/fetch_meta.py` | 用番號查 javbus（主要）/ javdb（備援），存片名、封面 URL、演員、片商、日期、時長、標籤。沒封面時依序找 DMM、MGStage 圖片、javdb（沒有番號的用檔名關鍵字搜尋，標題明顯相符才採用），真的找不到才留空 |
| `Dockerfile`、`docker-compose.yml` | 容器設定 |

### videos.json 欄位

`id`（PikPak 檔案 ID）、`name`（原始檔名）、`path`（資料夾路徑）、`folder_url`（PikPak 資料夾連結）、`code`（番號）、`size`、`duration`（秒）、`thumb`（PikPak 截圖）、`pikpak_time`、`imported_at`（第一次被掃到的時間）、`meta_status`（`ok` / `notfound` / 空白=尚未查）、`meta_at`、`meta`：

`title`、`title_orig`、`cover`、`date`、`runtime`（分鐘）、`director`、`maker`、`maker_url`、`publisher`、`series`、`rating`、`tags[{name,url}]`、`actors[{name,url}]`、`samples[]`、`desc`、`source`、`source_url`

## 部署（Docker）

網站與後端 API 跑在同一個容器（FastAPI），PikPak 操作都由伺服器用你的帳號執行。

1. 下載專案到要部署的主機。
2. 複製 `.env.example` 成 `.env`，填入 `SITE_PASSWORD`（網站通關密碼）、`PIKPAK_USERNAME`、`PIKPAK_PASSWORD`。`.env` 不會進 git。
3. 建立資料夾 `appdata` 後執行 `docker compose up -d --build`，對外埠見 `docker-compose.yml`。需要 HTTPS 或網域時，用反向代理接到這個埠。
4. （選用）NAS 影片當第二個資料源：在專案資料夾建立 `docker-compose.override.yml`（不進 git），把影片資料夾唯讀掛到容器的 `/media/nas`：

   ```yaml
   services:
     ltx:
       volumes:
         - /path/to/videos:/media/nas:ro
       environment:
         # 選用：在家時串流改走這個網址（直接解析到家裡、不經 CDN 的網域，反向代理到本服務），影片流量就不會繞出外網
         - NAS_LAN_URL=https://lan.example.com
   ```
5. 資料放在 `./appdata`（影片資料庫、收藏清單、PikPak 登入狀態），第一次啟動會從映像內建的資料庫複製。更新程式時重新下載原始碼再 `docker compose up -d --build`，`appdata` 和 `.env` 不受影響。

### 功能
- **收藏**：詳細頁按「☆ 收藏到我的 PikPak」，伺服器把影片從來源分享保存到你 PikPak 的「LTX收藏」。
- **播放**：點大圖直接在網站內播放。已收藏的影片播你 PikPak「LTX收藏」裡的檔案；沒收藏的直接播來源分享裡的檔案（和分享頁一樣用 `share/file_info` 取得連結，不會保存任何東西）。瀏覽器不支援的格式可改按「在 PikPak 開啟」或「下載」。
- **手機**：詳細頁和播放器有「PikPak App」按鈕，會在 App 裡打開影片所在的分享資料夾（App 只接分享連結，連不到自己雲端硬碟的檔案），點影片即可用 App 播放。播放器另有外部播放器按鈕：Android 是「用其他 App 播放」（系統選單挑播放器），iOS 是 VLC、Infuse（需先安裝）。
- **取消收藏**：移到 PikPak 回收站（可救回）。只會動「LTX收藏」資料夾裡的檔案。在 PikPak 自己刪掉的話，下次播放時自動取消收藏。
- **NAS更新**：掃描 NAS 影片資料夾（略過 `@eaDir` 等系統資料夾），和 PikPak 同番號的影片合併成一筆，其餘新增為 NAS 影片，一樣抓番號資料和封面。詳細頁的「資料源」會標 `pikpak` / `NAS`，可搜尋 `資料源:NAS`。
- **NAS 自動更新**：伺服器每 10 分鐘看一次 NAS 影片資料夾，檔案有變動就自動執行 NAS更新（2 分鐘內還在寫入的檔案留到下次）。間隔用環境變數 `NAS_AUTO_SCAN_MIN` 調整，設 0 關閉。更新進行中再按另一種更新，會排在後面自動接著跑。
- **導入時間**：取第一次導入和檔案放進 NAS 的時間較晚者，剛下載到 NAS 的影片即使 PikPak 上早就有，也會排在最前面。
- **NAS 影片的收藏**：只記在網站裡，不會動到 PikPak。
- **播放來源**：只在 NAS 的影片一律由網站串流 NAS 檔案；兩邊都有時，在家（區網）用 NAS、外面用 PikPak，播放器可手動切換。區網的判斷：來源是私有 IP，或和伺服器自己的公網 IP 相同（IPv6 看同一個 /64；伺服器向 Cloudflare 的 `cdn-cgi/trace` 查自己的公網 IP，網域經過 CDN 代理時也適用）。
- **資料源篩選**：列表上方的下拉選單可以只看 NAS、只看 pikpak、只在其中一邊或兩邊都有的影片。
- **pikpak更新**：在伺服器上執行（掃描有變動的資料夾 → 抓番號資料 → 補封面），關掉網頁也會繼續跑，進度顯示在頁面最上方。

## 本機執行

```bash
python3 -m venv .venv && .venv/bin/pip install -r server/requirements.txt
cp .env.example .env   # 填好後
cd server && set -a && . ../.env && set +a && ../.venv/bin/uvicorn app:app --port 8000
```

## 已知限制

- PikPak 分享頁無法直接連到單一檔案，「在 PikPak 開啟」會開啟影片所在的資料夾，詳細頁有「複製檔名」可在該頁搜尋。
- whos.tv、javdb 有 Cloudflare 機器人防護，不能程式化大量查詢；目前以 javbus 為主，片名多為日文原題，標籤、類別為中文。
- 查不到資料的影片 `meta_status` 為 `notfound`，欄位留空。
