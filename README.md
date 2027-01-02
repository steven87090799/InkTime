# InkTime｜照片分析與電子紙回憶管理平台

> NAS 上正在執行的程式版本可在 Web「診斷」頁查 Git revision。現行 SQLite Migration 85、AI Schema v6、NAS 部署契約 3 與 ESP32 韌體 2.8.11 各有自己的版本。詳細預設值與驗收範圍見[現行基線](docs/reference/CURRENT_STATE_ZH_TW.md)，每版修正與升級重點見[版本紀錄](docs/reference/CHANGELOG.md)。

[English README](README.en.md) · [HTML 手冊與文件入口](USER_MANUAL.html) · [完整 Markdown 文件地圖](docs/README.md) · [完整程式流程圖](#完整程式流程圖從啟動照片分析到電子紙顯示) · [快速開始](docs/getting-started/QUICK_START_ZH_TW.md) · [電子紙模擬器](docs/guides/EPAPER_SIMULATOR_ZH_TW.md) · [N100 Docker 部署規格](docs/operations/DOCKER_GUIDE_ZH_TW.md) · [完整上線指南](docs/operations/PRODUCTION_DEPLOYMENT_GUIDE_ZH_TW.md) · [NAS Tag 更新](docs/operations/NAS_TAG_DEPLOYMENT_ZH_TW.md) · [ESP32／電子紙指南](docs/devices/ESP32_GUIDE_ZH_TW.md) · [ESP32 自動配對與憑證](docs/devices/ESP32_AUTOMATIC_PAIRING_ZH_TW.md) · [Waveshare PhotoPainter](docs/devices/WAVESHARE_PHOTOPAINTER_ZH_TW.md) · [ESP32 TLS／配網信任根](docs/devices/ESP32_TLS_PROVISIONING_ZH_TW.md) · [OpenRouter Provider](docs/providers/OPENROUTER_ZH_TW.md) · [模型 Benchmark](docs/providers/MODEL_BENCHMARK_ZH_TW.md) · [資源與低功耗](docs/operations/N100_RESOURCE_GUIDE_ZH_TW.md) · [Log 指南](docs/operations/LOGGING_GUIDE_ZH_TW.md)

InkTime 會在本地掃描相簿、擷取 EXIF 與品質特徵，先辨識重複與不適合顯示的照片。新安裝預設歷年同期按日期分批；設定可用 Provider 後按顯示需求補齊模型資訊，管理員亦可選擇僅本機模式。另有一鍵免費補齊開關，從最舊照片補足缺少資訊，沒有每日掃圖張數上限。所有工作、模型、成本、裝置、渲染、備份與診斷都能由登入後的 Web 管理介面操作。

決策追蹤、回饋閉環、Shadow Mode、離線內容 Queue 與 Canary 發布可按需要啟用。資料保留另有自動清理預設，升級前應核對政策；不是所有保留項目都維持 dry-run。啟用與故障處理請見 [實作計畫](docs/resilience/DECISION_FEEDBACK_RESILIENCE_PLAN_ZH_TW.md)、[決策追蹤](docs/resilience/DECISION_TRACE_ZH_TW.md)、[Shadow Mode](docs/resilience/SHADOW_MODE_ZH_TW.md)、[離線 Queue](docs/resilience/OFFLINE_QUEUE_ZH_TW.md)、[資料保留](docs/resilience/DATA_RETENTION_ZH_TW.md)、[Canary](docs/resilience/CANARY_ROLLOUT_ZH_TW.md)。

![InkTime 繁體中文儀表板](docs/images/dashboard.png)

## 閱讀入口

| 想完成的事情 | 本頁入口 | 詳細文件 |
|---|---|---|
| 第一次安裝並顯示照片 | [Docker 快速安裝](#docker-快速安裝)、[首次使用](#首次使用) | [快速開始](docs/getting-started/QUICK_START_ZH_TW.md) |
| 決定是否使用 AI 與付費 | [分析模式與資料去向](#分析模式與資料去向)、[成本](#token-與成本控制) | [Provider](docs/guides/API_PROVIDER_GUIDE_ZH_TW.md)、[成本指南](docs/reference/TOKEN_COST_GUIDE_ZH_TW.md) |
| 看懂系統怎麼運作 | [架構](#架構)、[完整流程](#完整程式流程圖從啟動照片分析到電子紙顯示) | [架構責任與流程](docs/architecture/ARCHITECTURE_ZH_TW.md) |
| 維護既有部署 | [更新與備份](#更新遷移與回滾)、[狀態判讀](#如何確認系統真的完成工作) | [NAS 更新](docs/operations/NAS_TAG_DEPLOYMENT_ZH_TW.md)、[備份還原](docs/operations/BACKUP_RESTORE_ZH_TW.md) |
| 查版本、下載安裝包 | [選擇版本](#選擇版本) | [版本紀錄](docs/reference/CHANGELOG.md)、[GitHub Releases](https://github.com/steven87090799/InkTime/releases) |
| 依版本查詢歷史提交 | [線上開發路線圖](https://steven87090799.github.io/InkTime/) | 主分支有新提交或新版容器發布時自動更新，每筆連回原始 SHA |
| 修改程式且少讀文件 | [AI 修改入口](#ai-修改入口) | [AGENTS.md](AGENTS.md)；已知位置直接處理 |

## 選擇版本

| 需求 | 使用的版本 | 如何取得 |
|---|---|---|
| NAS 跟進穩定發布 | `ghcr.io/steven87090799/inktime:latest` | 現有 UGREEN Compose 專案維持 `pull_policy: always`；穩定版本發布後按「重新部署」。[最新正式版](https://github.com/steven87090799/InkTime/releases/latest) |
| 固定一版 NAS 映像 | 已發布的 `vX.Y.Z` | 在 Releases 下載同版 NAS 安裝包及 `SHA256SUMS`，保留固定標籤以利核對與回復。[所有版本](https://github.com/steven87090799/InkTime/releases) |
| 試用預發布 | 明確指定 Releases 的 `vX.Y.Z-rc.N` 標籤 | 依該版說明拉取候選映像，並在上線前核對測試範圍。[NAS 部署指南](docs/operations/NAS_TAG_DEPLOYMENT_ZH_TW.md) |
| 更新相框韌體 | 對應硬體的 ESP32 韌體及板型 | 依板型與分割配置選擇產物，核對來源提交、雜湊與安全更新步驟。[PhotoPainter 指南](docs/devices/WAVESHARE_PHOTOPAINTER_ZH_TW.md) |

部署前檢查 Releases 的安裝包及 `release.json`，其中列出映像標籤、digest、來源提交、平台與部署契約。部署後使用 Web「診斷」與 `/health/ready` 核對執行版本和服務健康。相框端的缺圖提醒、排程重試與電量回報修正要在更新對應韌體後驗收，可用裝置同步、畫面實測及 Web 裝置管理頁逐項確認。

## 分析模式與資料去向

新安裝可先完成掃描與本機品質檢查；正式照片發布須先完成 v6 AI 視覺安全分析。只設定 API Key 不會切換分析模式；模式位於「設定」的 `analysis.execution_mode`。

| 模式 | 一般背景分析 | 手動照片 AI | 費用與資料 |
|---|---|---|---|
| `disabled` | 不建立新的分析工作 | 不允許 | 既有照片與 Release 仍可讀 |
| `seasonal_ai`（預設） | 按顯示日期補齊同期 AI | 依需求允許 | 需可用 Provider 與預算；正式發布仍經 v6 安全與方向守門 |
| `local_with_manual_ai` | 本機分析與選片 | 明確操作時允許 | 手動送出時才可能傳圖片與產生費用 |
| `automatic_ai` | 依設定允許 AI 工作 | 允許 | 受 Provider、篩選、照片數與預算限制 |

Provider 連線／合成圖片診斷有自己的操作入口，圖片測試、評分測試台與 live Benchmark 仍可能計費；不要把本機模式解讀為所有診斷按鈕都免費。可先在 `/simulator` 預覽，或用 `/virtual-display` 接收已發布的 Manifest／BIN，無須實體裝置。

原始相簿由 Server 以 `/photos:ro` 讀取；AI 使用伺服器產生的縮圖，Web Preview 使用 JPEG。啟用外部模型才會把請求中的圖片與 Prompt 送到所選 Provider；縮圖仍包含照片內容。`never_upload`、人工排除、內容過濾與預算分別有不同用途，不能互相代替。

### 現行分析與排名

新回應使用 [Schema v6](docs/VISION_SCHEMA.md)，包含 `types`、`memory_score`、`visual_score`、`special_level`、`side_caption`、`content_filter`、`display_exclusion`、`visual_orientation`。不要求新回應提供長描述、人物數、構圖安全區或特殊代碼；既有 v4 資料按原版本讀取，不因升級重新付費。

```text
基礎分 = round(回憶分 × 0.67 + 視覺分 × 0.33, 2)
有效特殊程度 = min(4, 原特殊程度 + (最愛 ? 1 : 0))
特殊加分 = [0, 2, 5, 9, 14][有效特殊程度]
排名 = round(clamp(基礎分 + 特殊加分, 0, 100), 2)
```

本機品質負責候選資格；E6 負責電子紙顯示適合度，都不加入上述 AI 排名。最愛不改寫模型的原始回憶分，也不繞過 AI 內容排除；完整規則見[選片契約](docs/analysis/PHOTO_SELECTION_AI_FIRST_ZH_TW.md)。

## AI 修改入口

修改遵守 [AGENTS.md](AGENTS.md)；已知檔案／符號直接 TARGETED，只有探索任務才用 [AI 修改導航](docs/AI_NAVIGATION.md) 與 [機器可讀任務索引](docs/AI_CONTEXT_INDEX.json)；Agent 規則統一維護於 AGENTS.md。不需要每次載入本 README 的完整流程圖。首輪最多讀 3 個檔案／300 行，預設不讀歷史報告、資料庫、Log、Secrets、圖片與建置產物。只有實際依賴、錯誤或安全契約才擴大。

`AGENTS.md` 是正確檔名，不另建 `AGENT.md`／`CLAUDE.md` 重複規則。探索工具預設只列路徑，不讀候選程式內容；需要符號才加 `--symbols`。開啟本專案或其 worktree 的 Git 根目錄，避免從包含多個 checkout 的父目錄開始。這能減少不必要讀取，但不能保證固定額度節省比例；詳見[開發與文件維護](docs/getting-started/DEVELOPMENT_GUIDE_ZH_TW.md)。

## 主要能力

- 以 SHA-256、pHash、dHash、EXIF、亮度、對比、模糊與曝光做本地預處理；符合內容與請求相容性的結果可重用，避免重複呼叫模型。
- 512／1024／1600px 內容雜湊縮圖快取；預設不傳原始 4K／8K 圖片。
- 單一分析請求回傳 Schema v6：類型、回憶與視覺分數、特殊程度、依照片生成的一句短文案（預設最多 16 字，Schema 上限 20 字）、內容分類與方向；本機抽取 JSON 後嚴格驗證，不追加模型修復或長描述請求。既有 v4 描述與結果保留可讀。
- 正式 OpenRouter Provider contract：受控 routing／privacy options、reasoning 與 session routing；OpenRouter 不進入 InkTime Batch 路徑。完整設定見 [OpenRouter Provider 文件](docs/providers/OPENROUTER_ZH_TW.md)。
- 每筆 usage 區分 `provider_reported`／`estimated`／`unknown`；unknown 不會被當作 US$0，預算與新請求採 fail-closed。Token、cache 與 request-size 指標見 [Token 與成本指南](docs/reference/TOKEN_COST_GUIDE_ZH_TW.md)。
- 提供預設 offline、bounded、可重現的 [模型 Benchmark](docs/providers/MODEL_BENCHMARK_ZH_TW.md)；不會修改 production DB、analysis、release 或 AI cache。
- 支援同步 Vision 與 OpenAI Batch。OpenAI Files Batch lifecycle 已接入背景工作，支援 JSONL preparation、upload、submission、poll、result import 與 remote cleanup；同時支援 `upload_unknown`／`submission_unknown` 人工 Recovery、Cancel／Abandon、CAS、lease、attempt identity，以及 Job／Batch／Item transaction invariants。Fake lifecycle 與 CI 已覆蓋；真實 OpenAI API live smoke 仍為 `NOT RUN`，正式啟用前應先用 1–3 張非敏感圖片進行 gated live smoke。完整操作見 [OpenAI Batch 照片分析指南](docs/OPENAI_BATCH_ANALYSIS_ZH_TW.md)。
- 持久化 Job、逐張狀態、有界佇列、暫停、續跑、取消、失敗重跑、重啟恢復與成本停止線。
- administrator／viewer、Session、CSRF、登入限制與每台 ESP32 的自動配對 Device Secret；既有 Legacy Bearer Token 與 PhotoPainter Stock 相容模式分流保留。
- 480×800 四色 2bpp 與完整六／七色 indexed4 版本化發布；OKLab／RGB 色差、10 個抖動選項（含別名／無抖動）、Profile 獨立 latest、SHA-256 與回滾。
- 裝置設定版本 ACK、離線／恢復站內通知、去重／冷卻與三次持久化 Webhook 重試。
- 繁體中文管理介面、動態 Log 層級、節流進度、錯誤中心、程序／cgroup／SQLite／Worker 診斷與已遮蔽診斷包。
- Intel N100 低資源預設：單 Web worker、圖片特徵最大 512px 樣本、有界 Future、15 秒閒置輪詢與容器 CPU／RAM／PID 上限。

正式部署採 loopback bind、Secure cookie、HTTPS public URL 與禁止 insecure HTTP；本機開發請明確使用 [`docker-compose.dev.yml`](docker-compose.dev.yml)。PhotoPainter 預設 HTTPS，明確啟用 LAN build 後可用嚴格 RFC1918 IP 直連家用 InkTime，HTTPS 仍要求 trust anchor；8 位隨機數字配網密碼只顯示在 portal／裝置畫面。本次未重跑實體板、正式 NAS 或真實 OpenRouter／OpenAI API 驗證；既有局部實板結果保留於[Rev2.0 交接](docs/devices/PHOTOPAINTER_REV2_TG28_HARDWARE_HANDOFF_ZH_TW.md)，交接詳見 [歷史 Production readiness handoff](docs/archive/reports/PRODUCTION_READINESS_SECURITY_HANDOFF_ZH_TW.md)。

## 架構

```mermaid
flowchart TB
    subgraph clients["使用端"]
        UI["繁體中文 Web 管理介面"]
        ESP["ESP32 電子紙裝置"]
    end

    subgraph processes["Docker 三個程序"]
        WEB["inktime-web<br/>Gunicorn + Flask API"]
        WORKER["inktime-worker<br/>掃描／分析／渲染"]
        SCHED["inktime-scheduler<br/>排程／租約回收／備份"]
    end

    subgraph application["inktime/app 分層"]
        API["api + web<br/>HTTP／登入／權限／CSRF"]
        SVC["services<br/>商業規則與流程編排"]
        DOMAIN["domain<br/>圖片分析／多色量化與抖動"]
        REPO["repositories<br/>SQL 與持久化"]
        PROVIDER["providers<br/>外部視覺模型 API"]
    end

    subgraph storage["共用資料"]
        DB[("SQLite WAL")]
        PHOTOS["唯讀原始照片 /photos"]
        DATA["/data<br/>縮圖／字型／備份／發布版本"]
    end

    UI --> WEB --> API --> SVC
    ESP -->|"Device Secret／Legacy Bearer"| WEB
    WORKER --> SVC
    SCHED --> SVC
    SVC --> DOMAIN
    SVC --> PROVIDER
    SVC --> REPO --> DB
    DOMAIN --> PHOTOS
    DOMAIN --> DATA
```

從哪個目錄開始看、照片如何從掃描走到模型評分與電子紙發布，請見 [專案架構與評分流程](docs/architecture/ARCHITECTURE_ZH_TW.md)。詳細分層邊界請見 [目標架構](docs/architecture/ARCHITECTURE_TARGET.md)；重構前證據已歸檔於 [工程稽核](docs/archive/baselines/PROJECT_AUDIT_ZH_TW.md)。

### 目錄入口

| 路徑 | 用途 |
|---|---|
| `server.py` | Web 正式入口，呼叫 Application Factory 並只組裝 Modern Web |
| `inktime/app/api/` | Route、登入權限、HTTP 輸入輸出 |
| `inktime/app/services/` | 分析、成本、渲染、備份等流程 |
| `inktime/app/repositories/` | SQLite 查詢、設定與資料存取 |
| `inktime/app/providers/` | OpenAI／相容模型呼叫、重試與用量 |
| `inktime/app/domain/` | 不依賴 Flask 的圖片、Schema、日期與多色量化／抖動邏輯 |
| `inktime/app/workers/` | 背景 Worker、Scheduler 與掃描器 |
| `inktime/app/web/` | 繁中管理介面的模板與 CSS |
| `inktime/app/db/` | 共用 SQLite 連線、鎖與 append-only migrations |
| `scripts/` | NAS 更新、離線還原、診斷與 CI 路由工具 |
| `tests/` | 對應行為的 unit／integration 契約；依符號查找 |
| `.github/workflows/` | Hosted CI、容器安全與發布流程 |
| `esp32/` | 電子紙裝置韌體 |
| `docs/` | 安裝、架構、管理、成本、安全與維運文件 |

## 完整程式流程圖：從啟動、照片分析到電子紙顯示

本節是 InkTime 的端到端程式地圖。圖中的圖示代表：👤 使用者、🌐 Web、⚙️ Worker、⏰ Scheduler、🧠 AI、🗃️ SQLite、🖼️ 照片／Renderer、📦 Release、📟 ESP32、🛡️ 安全檢查、💤 休眠。每張圖下方都列出實際程式入口，可依序追蹤程式碼。

### 0. 全系統主流程

```mermaid
flowchart TD
    START(["🚀 Docker Compose 啟動"]) --> WEB["🌐 Web：Migration、平台組裝、Release reconciliation"]
    WEB --> READY{"❤️ /health/ready 是否通過？"}
    READY -->|否| STOP["⛔ 保持未就緒並記錄錯誤"]
    READY -->|是| PROCESSES["⚙️ Worker 與 ⏰ Scheduler 開始執行"]

    USER["👤 管理員"] --> UI["🖥️ 繁體中文管理介面"]
    UI --> SCAN["1️⃣ 建立照片掃描工作"]
    SCAN --> PREPROCESS["2️⃣ Pillow 本地預處理、雜湊、EXIF、品質特徵"]
    PREPROCESS --> ANALYZE["3️⃣ 本地或 AI 分析、評分、快取"]
    ANALYZE --> ELIGIBLE["4️⃣ 統一候選資格檢查"]
    ELIGIBLE --> SCHEDULE["5️⃣ 手動發布、歷史選片或排程準備"]
    SCHEDULE --> RENDER["6️⃣ Server Renderer 產生各面板 BIN"]
    RENDER --> RELEASE["7️⃣ 可補償的 staged Release 發布"]
    RELEASE --> HISTORY["🗂️ published 與 display_history 同一 DB Transaction<br/>記錄發布事實，不等同實體面板 ACK"]
    RELEASE --> MANIFEST["8️⃣ 裝置取得 Profile 專屬 Manifest"]
    MANIFEST --> DOWNLOAD["9️⃣ 下載既有靜態 BIN 並驗證 SHA-256"]
    DOWNLOAD --> DISPLAY["🔟 Queue-first＋SHA 驗證<br/>相同內容由正式韌體安全跳過刷新"]
    DISPLAY --> ACK["1️⃣1️⃣ ESP32 回報狀態與顯示 ACK"]
    ACK --> TELEMETRY["1️⃣2️⃣ 裝置遙測、錯誤與測試 Release consumed 狀態可供查詢"]

    PROCESSES --> SCAN
    PROCESSES --> SCHEDULE
    DB[("🗃️ SQLite WAL")] <--> WEB
    DB <--> PROCESSES
    PHOTOS["📁 /photos 唯讀原始照片"] --> PREPROCESS
    DATA["📁 /data：縮圖、備份、Releases"] <--> RELEASE
    MODEL["🧠 OpenAI／相容／本地模型"] <--> ANALYZE
    DEVICE["📟 ESP32 電子紙"] <--> MANIFEST
```

這條主線不代表所有工作都必須呼叫 AI：`local`、虛擬墨水屏與已命中分析／AI Cache 的路徑都可以完全不送出模型請求。

| 步驟 | 輸入 | 實際處理 | 成功輸出 | 主要程式入口 |
|---:|---|---|---|---|
| 1 | 管理員指定 Library Root | 建立可恢復的掃描 Job | `jobs`／`job_items` | `api/operations.py`、`repositories/jobs.py` |
| 2 | 唯讀照片檔案 | Pillow metadata、雜湊、本地品質與安全預篩 | `photos` 本地特徵與縮圖 Cache | `workers/scanner.py`、`domain/photos/preprocessing.py` |
| 3 | Photo ID、策略、預算與 Provider | 繼承、local、單次圖片 Vision、single-flight 與 Schema 驗證 | `photo_analysis`、AI Cache、用量 | `services/analysis.py` |
| 4 | 已分析照片 | 統一檢查 eligible、active、Library、最新分析、安全路徑與檔案存在 | 合格 Photo ID；明確指定失敗為 `RENDER-009` | `repositories/render_candidates.py` |
| 5 | 手動選片、歷史模式或 `display_prepare` | 年份、數量、Profile、偏好、fallback 與同日重抽 | 有序候選清單 | `services/display_prepare.py`、`services/rendering.py` |
| 6 | 照片、文案、版型與 Profile | Server 端 composition、字型覆蓋、調色盤、抖動與打包 | 480×800 BIN、Preview、Manifest | `domain/rendering/` |
| 7 | 一個或多個 staged Manifest | Validate、DB staged、pointer snapshot/activate、published/history、失敗補償 | Profile 專屬正式 Release ID | `services/release_coordinator.py` |
| 8 | ESP32 自動配對／Legacy Bearer 與面板 Profile | 驗證 Device Secret 版本或 Legacy Token、裝置、Assignment、Profile 與 latest pointer | 裝置專屬 Manifest | `api/device_pairing.py`、`api/devices.py` |
| 9 | Manifest 指定檔名 | Server 驗路徑／Manifest／size／SHA；ESP32 再驗長度／SHA | 已驗證的靜態 Payload | `api/devices.py`、`esp32/ink-display-7C-photo/` |
| 10 | 已驗證 Payload、電源與面板狀態 | 六／七色完整刷新、BUSY timeout、失敗保留舊畫面 | 電子紙顯示結果 | `spectra6_73.cpp`、`.ino` |
| 11 | Release ID、SHA 驗證、display_updated、錯誤碼 | 保存裝置狀態；測試 Release 依 ACK 推進狀態機 | Device event／power sample／consumed assignment | `api/devices.py`、`domain/rendering/release.py` |
| 12 | Release 與裝置狀態 | Web 查詢歷史、診斷、成本、裝置與通知 | 可稽核的管理介面 | `api/`、`web/templates/` |

### 1. 三程序啟動、Migration 與健康檢查

```mermaid
sequenceDiagram
    autonumber
    participant C as 🚀 Docker Compose
    participant W as 🌐 inktime-web
    participant F as 🏭 factory.py / bootstrap.py
    participant D as 🗃️ Database
    participant R as 📦 ReleaseCoordinator
    participant H as ❤️ Health API
    participant B as ⚙️ Worker
    participant S as ⏰ Scheduler

    C->>W: 啟動 Gunicorn / server:app
    W->>F: create_app() / resolve RuntimeConfig
    F->>D: 建立 process-local SQLite 連線
    D->>D: foreign_keys=ON
    D->>D: busy_timeout、journal_mode=WAL
    D->>D: synchronous=NORMAL、writer lock
    F->>D: 以共用安全路徑執行缺少的 Migration
    alt Migration 成功
        D-->>F: schema version 與 integrity 正常
        F->>F: 依 Web role 組裝 Repository、Service、Provider、Blueprint
        F->>R: reconcile()
        R->>R: 檢查 DB、Manifest、Payload、latest pointer
        R-->>F: 回傳 staged／missing／orphan／recovered 診斷
        F->>H: 平台標記 ready
        H-->>C: checks 全部 true
        C->>B: Web healthy 後啟動 Worker
        C->>S: Web healthy 後啟動 Scheduler
    else Migration 或必要目錄失敗
        D-->>F: rollback／錯誤
        F-->>H: 尚未 ready
        H-->>C: readiness 失敗
        C--xB: 不開始處理正式工作
        C--xS: 不開始排程
    end
```

程式入口：`server.py` → `inktime/app/factory.py` → `inktime/app/bootstrap.py` → `inktime/app/db/connection.py`、`migrations.py` → `services/release_coordinator.py` → `api/health.py`。Worker／Scheduler 使用同一 RuntimeConfig 與 Bootstrap，但不 import `server:app` 或載入 Web Template。

### 2. 照片掃描與本地預處理生命週期

HEIC/HEIF（含 iPhone 48MP）、JPEG、PNG、WEBP、TIFF、BMP 均為正式來源格式；Web/AI 使用伺服器產生的 JPEG，原始照片保持唯讀。iPhone ProRAW DNG 尚未支援，Live Photo 的 MOV 與 GIF 維持影片排除。詳見[圖片格式、安全限制與記憶體 contract](docs/architecture/IMAGE_FORMAT_CONTRACT_ZH_TW.md)。

```mermaid
flowchart TD
    REQUEST["👤 維護頁要求掃描"] --> JOB["🗃️ 建立 scan maintenance job"]
    JOB --> CLAIM["⚙️ Worker 以有界批次 claim item"]
    CLAIM --> ROOT{"🛡️ Library Root 存在且允許讀取？"}
    ROOT -->|否| SCAN_ERROR["❌ SCAN 錯誤；不刪除既有照片資料"]
    ROOT -->|是| WALK["📁 增量走訪檔案；不一次載入全目錄"]
    WALK --> TYPE{"副檔名／圖片格式支援？"}
    TYPE -->|否| SKIP["⏭️ 忽略非照片或不支援檔案"]
    TYPE -->|是| CHANGED{"path、size、mtime 是否改變？"}
    CHANGED -->|否| KEEP["✅ 保留既有資料與縮圖"]
    CHANGED -->|是| PILLOW["🖼️ Pillow／pillow-heif 開啟圖片"]
    PILLOW --> META["讀取 EXIF、拍攝時間、方向與 GPS"]
    META --> HASH["計算 SHA-256、pHash、dHash"]
    HASH --> QUALITY["亮度、對比、模糊、曝光與截圖可能性"]
    QUALITY --> PREFILTER{"本地預篩是否排除？"}
    PREFILTER -->|是| EXCLUDED["🚫 eligible=0；保留原因，不送正式 Release"]
    PREFILTER -->|否| STORED["✅ 保存 discovered／preprocessed 與本地特徵"]
    STORED --> THUMB["建立內容雜湊縮圖 Cache"]
    EXCLUDED --> DB[("🗃️ photos")]
    THUMB --> DB
    KEEP --> COMPLETE["完成本輪健康掃描"]
    SKIP --> COMPLETE
    DB --> COMPLETE
    COMPLETE --> MISSING{"本輪掃描完整健康且 Missing 比例安全？"}
    MISSING -->|是| MARK["將本次確定缺少的舊項目標為 Missing"]
    MISSING -->|否| PRESERVE["🛡️ 不大量標 Missing，保護 NAS 暫時離線資料"]
```

程式入口：`api/operations.py` → `workers/runner.py` → `workers/scanner.py` → `domain/photos/preprocessing.py` → `repositories/photos.py`。Metadata 全程使用 Pillow，不呼叫 ExifTool Shell。

### 3. 分析策略、AI Cache Single-Flight 與計費

```mermaid
flowchart TD
    ITEM["Worker 取得照片"] --> MODE{"執行模式與策略允許？"}
    MODE -->|本機| LOCAL["本機特徵與品質；不讀 Provider"]
    MODE -->|single| SOURCE["驗證來源、預篩與相容繼承"]
    SOURCE --> CACHE{"內容與請求指紋有相容快取？"}
    CACHE -->|是| REUSE["繼承或快取；不新增 API 請求"]
    CACHE -->|否| OWNER["取得有界快取租約；確認預算與未知付費狀態"]
    OWNER --> CHECK{"允許送出？"}
    CHECK -->|否| STOP["停止或等待；不把未知費用當零"]
    CHECK -->|是| STARTED["先保存 billable_operations started"]
    STARTED --> VISION["一次圖片 Vision；預設 1024px"]
    VISION --> OUTCOME{"回應狀態"}
    OUTCOME -->|不確定是否收費| UNKNOWN["保存未知狀態與保留額；阻擋自動重送"]
    OUTCOME -->|收到| SAVE["保存原始回應與 usage；可恢復解析"]
    SAVE --> JSON["本機 JSON 抽取與嚴格 v6 驗證"]
    JSON --> VALID{"有效？"}
    VALID -->|否| FAILED["記錄 Schema 錯誤；不呼叫模型修復"]
    VALID -->|是| SCORE["保存快取、semantic 結果與固定排名"]
    REUSE --> SCORE
    LOCAL --> DONE["Item 完成；不等於有 API 請求"]
    SCORE --> DONE
```

入口：`services/analysis.py` → `repositories/photos.py`／`repositories/usage.py` → `providers/router.py` → `domain/analysis/schema.py`、`scoring.py`。新策略只有 `local`／`single`；舊名稱正規化為 `single`，解析度不是第二階段。快取租約到期不能證明遠端未收費；重啟後仍須核對持久化操作狀態。Provider 診斷、評分測試台與 Benchmark 的受控 repair 是另外的功能，不能拿來推定正常照片工作會追加請求。

### 4. 統一候選照片資格判斷

一般正式發布、歷史選片、Top Ranked、同日重抽與排程都必須通過同一組資格；不因入口不同而放寬。

```mermaid
flowchart TD
    CANDIDATE["🖼️ 候選 Photo ID"] --> S1{"已有有效分析，或執行模式允許本機特徵？"}
    S1 -->|否| REJECT["🚫 不可發布"]
    S1 -->|是| S2{"eligible = 1，且未被禁止顯示／人工排除？"}
    S2 -->|否| REJECT
    S2 -->|是| S3{"lifecycle_status = active？"}
    S3 -->|否：Missing／Archived| REJECT
    S3 -->|是| S4{"所屬 Library enabled？"}
    S4 -->|否| REJECT
    S4 -->|是| S5{"凍結來源為有效 analysis 或完成的 local features？"}
    S5 -->|否| REJECT
    S5 -->|是| S6{"safe_join 後仍位於 Library Root？"}
    S6 -->|否：越界／非法路徑| REJECT
    S6 -->|是| S7{"原始檔目前 is_file？"}
    S7 -->|否| REJECT
    S7 -->|是| ACCEPT["✅ 正式候選"]

    REJECT --> EXPLICIT{"是否為人工明確指定？"}
    EXPLICIT -->|是| ERROR["回傳 RENDER-009；不得偷偷換圖"]
    EXPLICIT -->|否| CONTINUE["自動選片繼續找下一個合格候選"]
```

程式入口：`repositories/render_candidates.py`，由 `services/rendering.py` 與 `services/display_prepare.py` 共用。

每張照片分開保存已確認顯示與系統選定次數；自動選片優先未使用照片，沒有合適的新照片才重用。Web「墨水屏 → 選片與顯示歷史」可查看每次選定照片與完整候選。模型分析失敗會留下未讀警示，並沿用已設定的 Webhook。詳細行為見[選片與通知契約](docs/analysis/PHOTO_SELECTION_AI_FIRST_ZH_TW.md)。

### 5. 歷史選片與同日重抽

```mermaid
flowchart TD
    FILTER["👤 年份、類型、城市、國家、近期與 unseen 篩選"] --> VALIDATE["驗證年份、模式與範圍"]
    VALIDATE --> SQL["🗃️ SQL 套用統一資格與最新分析 JOIN"]
    SQL --> DATES["只讀取符合條件的日期集合"]
    DATES --> PICK_DAY["選擇歷史日期或指定 MM-DD"]
    PICK_DAY --> STREAM["每批最多 500 筆走訪，不一次載入 100,000 筆"]
    STREAM --> MODE{"重抽模式"}
    MODE -->|top_n| TOP["由 SQL final score DESC 排序，只在前 N 名抽選"]
    MODE -->|random| RANDOM["Reservoir sampling；後段照片不會永遠被忽略"]
    MODE -->|weighted| WEIGHT["依 final score 做加權 reservoir"]
    MODE -->|prefer_unseen| UNSEEN["先在未顯示池 reservoir；沒有才用合格 fallback"]
    MODE -->|prefer_travel / person| PREFER["先在偏好類型池抽選；沒有才 fallback"]
    TOP --> CURRENT{"結果是否等於 current_photo_id？"}
    RANDOM --> CURRENT
    WEIGHT --> CURRENT
    UNSEEN --> CURRENT
    PREFER --> CURRENT
    CURRENT -->|是| NEXT["排除目前照片並繼續同月日候選"]
    NEXT --> STREAM
    CURRENT -->|否| RESULT["✅ 回傳選片日期、方法、候選與分數"]
    RESULT --> PUBLISH["交給背景發布；成功後才寫 display_history"]
```

### 6. 排程設定如何真正進入 Worker

```mermaid
sequenceDiagram
    autonumber
    participant U as 👤 管理員
    participant A as 🌐 Schedule API
    participant DB as 🗃️ scheduled_tasks
    participant S as ⏰ Scheduler
    participant J as 🗃️ Job Queue
    participant W as ⚙️ WorkerRunner
    participant P as 🗓️ DisplayPreparationService
    participant R as 🖼️ RenderService

    U->>A: 儲存 display_prepare JSON
    A->>A: DisplayPrepareConfig 驗證全部欄位
    alt 出現未知欄位或不合法值
        A-->>U: DISPLAY-001，明確拒絕
    else 設定合法
        A->>DB: 保存 display_times、lead_minutes、daily_count、device_ids、candidate_years、prefetch_count、AI/Renderer fallback
    end
    S->>DB: 找到到期且啟用的排程
    S->>J: 建立具 dedupe key 的 render maintenance job
    W->>J: claim job item
    W->>P: prepare(display_prepare)
    P->>P: output_count = daily_count × prefetch_count（有上限）
    P->>DB: 將 device_ids 解析為已啟用裝置與唯一 Profile
    P->>R: 依 candidate_years 與統一資格選片
    alt 沒有可用分析
        P-->>W: 依 ai_fallback：skip／fail／use_existing 錯誤
    else 有候選
        P->>R: 對全部 Profile 預渲染並發布
        alt Renderer／Release 失敗
            P-->>W: render_fallback=keep_current 時保留正式 Release；否則失敗
        else 全部 Profile 發布成功
            R-->>P: 真實 Release ID 清單
            P-->>W: photo_ids、目標顯示時間、準備時間與 Release
            W->>J: 只有此時才標記工作成功
        end
    end
```

程式入口：`repositories/schedules.py` → `workers/scheduler.py` → `workers/runner.py` → `services/display_prepare.py` → `services/rendering.py`。

### 7. Server Renderer 與可補償的兩階段 Release

這是「檔案系統操作 + SQLite Transaction + 失敗補償」，不是跨檔案系統與 SQLite 的單一 ACID Transaction。

```mermaid
sequenceDiagram
    autonumber
    participant R as 🖼️ RenderService
    participant F as 📁 AtomicReleasePublisher
    participant C as 📦 ReleaseCoordinator
    participant DB as 🗃️ SQLite
    participant P as 📌 latest Profile pointers

    R->>R: 再次驗證全部 Photo ID 資格
    loop 每個目標 Profile
        R->>R: 480×800 composition、字型覆蓋、調色盤與抖動
        R->>F: publish(..., activate=false)
        F->>F: 寫暫存目錄、BIN、Preview、Manifest、SHA-256
        F->>F: 原子改名為 staged Release 目錄
    end
    R->>C: publish(manifests, photo_ids, history)
    C->>F: validate 每個 Manifest、檔案大小與 SHA-256
    alt staged 檔案驗證失敗
        C-->>R: ❌ 不切換 pointer、不寫 published
    else 全部驗證成功
        C->>DB: Transaction 1：插入全部 releases(status=staged)
        alt Transaction 1 失敗
            C->>F: 標記 filesystem orphan 診斷
            C-->>R: ❌ 結束
        else staged 已入 DB
            C->>P: snapshot 所有舊 pointer
            C->>P: 原子切換全部 Profile pointer
            alt 任一 pointer 更新失敗
                C->>P: 還原全部舊 pointer
                C->>DB: 標記 staged_failed 與 failure_reason
                C-->>R: ❌ 不回報成功
            else pointer 全部成功
                C->>DB: Transaction 2：全部改 published + 寫 display_history
                alt published/history Transaction 失敗
                    C->>P: 還原全部舊 pointer
                    C->>DB: 標記 staged_failed
                    C-->>R: ❌ 不回報成功
                else 全部完成
                    C-->>R: ✅ 回傳每個 Profile 的真實 Release ID
                end
            end
        end
    end
```

### 8. Worker 有界佇列、Timeout 與晚到結果

```mermaid
stateDiagram-v2
    [*] --> Pending: 工作建立
    Pending --> Running: claim + lease + idempotency_key
    Running --> Completed: Future 期限內完成
    Running --> Retrying: 可重試錯誤且未達上限
    Retrying --> Running: available_at 到期後重新 claim
    Running --> TimeoutTracking: 超過 timeout
    TimeoutTracking --> TimeoutTracking: 停止 claim 新 item<br/>stop_event 要求 cooperative cancellation<br/>Future 仍保留追蹤並續租
    TimeoutTracking --> TimedOutCompleted: 原 Thread 真正結束
    TimedOutCompleted --> FailedItem: completion_state=timed_out_completed<br/>不重試、成本只記一次
    Running --> Paused: pausing 且在途 Future 清空
    Running --> Cancelled: 取消後不再 claim
    Completed --> JobFinalized: completed_items 只增加一次
    FailedItem --> JobFinalized: failed_items 只增加一次
    JobFinalized --> [*]
```

Worker 只維持 `concurrency × queue_multiplier` 個 Future。Python Thread 無法安全強制終止，因此 Timeout 後採「停止新增副作用、保留追蹤、等待實際結束、晚到結果只留診斷」；不全面改成 Process。

### 9. ESP32 正式 Release 與一次性裝置測試 Release

```mermaid
sequenceDiagram
    autonumber
    participant E as 📟 ESP32
    participant A as 🌐 Device API
    participant D as 🛡️ DeviceRepository
    participant T as 🧪 DeviceTestReleaseStore
    participant F as 📁 Release files
    participant P as 🖼️ E-Paper

    E->>E: 喚醒、讀取設定與電源狀態
    E->>E: 有界 Wi-Fi 連線
    E->>A: GET /releases/latest + Device Secret／Legacy Bearer
    A->>D: 憑證版本／HMAC 驗證、裝置啟用與失敗限流
    D-->>A: device + panel_profile
    A->>T: 查詢未過期、未達重試上限的 assignment
    alt 有相容的 device-test assignment
        T->>T: assigned → manifest_fetched
        A-->>E: 回傳測試 Release Manifest
    else 沒有測試 assignment
        A->>F: 讀取 latest.panel_profile
        A-->>E: 回傳正式 Release Manifest
    end
    E->>E: 驗證 schema、尺寸、pixel format、Profile
    E->>A: GET Manifest 列出的 .bin + Bearer
    A->>F: safe path、Manifest entry、Profile、size、SHA-256
    F-->>E: 只傳既有靜態 BIN；不觸發 PIL／AI／即時量化
    E->>E: 驗證下載長度與 SHA-256
    alt 傳輸中斷或 SHA 失敗
        E->>E: 保留舊畫面
        Note over T: Assignment 不 consumed，期限／重試內仍可重取
    else Payload 正確
        T->>T: payload_downloaded
        Note over E: 相同內容 skip 已接入正式韌體；實體面板刷新與最小間隔仍待硬體驗收
        E->>P: 目前主流程執行六／七色完整刷新
        P-->>E: BUSY 在 Timeout 內完成
        E->>E: 保存有效 Cache 狀態、power off／hibernate
        E->>A: POST /status + release_id + payload_verified + display_updated=true
        A->>T: 驗證 Release ID、Profile、SHA、display_updated、error_code
        T->>T: payload_verified → display_confirmed → consumed
    end
    E->>E: 關閉網路／SPI／EPD GPIO，進入 💤 Deep Sleep
```

六／七色 Profile 明確為 `supports_partial_refresh=false`、`requires_full_refresh=true`。未有驅動與面板資料表證據前，不加入 Partial Refresh。

### 10. 備份、離線還原與 Release reconciliation

```mermaid
flowchart TD
    BACKUP["👤 建立備份"] --> SNAPSHOT["🗃️ SQLite online backup API 產生一致快照"]
    SNAPSHOT --> SANITIZE["🛡️ 排除 secrets；匯出非敏感 settings"]
    SANITIZE --> MANIFEST["寫 backup manifest、schema version、table counts、SHA-256"]
    MANIFEST --> SCOPE["預設只備份 Metadata DB；不含原始照片與 Release BIN／Preview"]

    RESTORE["👤 要求離線還原"] --> LOCK{"Web／Worker／Scheduler 已停止並取得 exclusive runtime lock？"}
    LOCK -->|否| BLOCK["❌ RESTORE-001；拒絕在線覆寫"]
    LOCK -->|是| VALIDATE["驗證 ZIP 路徑、Manifest、Checksum、Schema"]
    VALIDATE --> TEMP["在暫存 DB 還原、必要 Migration、integrity_check"]
    TEMP --> OK{"全部成功？"}
    OK -->|否| ROLLBACK["保留目前正式 DB；暫存結果不啟用"]
    OK -->|是| SAFETY["先備份目前 DB，再原子替換"]
    SAFETY --> START["重新啟動平台"]
    START --> RECON["📦 ReleaseCoordinator.reconcile"]
    RECON --> DB_MISSING{"DB Release 的 Payload 是否缺失？"}
    DB_MISSING -->|是| MARK_MISSING["標記 payload_missing；禁止下載與回滾"]
    DB_MISSING -->|否| POINTER{"latest 是否指向完整且相容的 published Release？"}
    POINTER -->|否| RECOVER["自動選同 Profile 最新完整 Release 並原子修復 pointer"]
    POINTER -->|是| FS_ORPHAN{"檔案 Release 是否沒有 DB row？"}
    RECOVER --> FS_ORPHAN
    FS_ORPHAN -->|是| ORPHAN["標記 orphan 診斷；不自動刪除"]
    FS_ORPHAN -->|否| READY2["✅ 平台可就緒"]
    ORPHAN --> READY2
    MARK_MISSING --> POINTER
```

### 11. 核心資料關係

```mermaid
erDiagram
    LIBRARIES ||--o{ PHOTOS : contains
    PHOTOS ||--o{ PHOTO_ANALYSIS : analyzed_by
    PHOTOS ||--o{ JOB_ITEMS : processed_as
    JOBS ||--o{ JOB_ITEMS : owns
    PHOTOS ||--o{ DISPLAY_HISTORY : displayed
    RELEASES ||--o{ DISPLAY_HISTORY : records
    DEVICES ||--o{ DEVICE_EVENTS : reports
    DEVICES ||--o{ DEVICE_POWER_SAMPLES : measures
    SCHEDULED_TASKS ||--o{ JOBS : creates
    SCORING_RULE_VERSIONS ||--o{ PHOTO_ANALYSIS : explains

    LIBRARIES {
        string id PK
        string root_path
        boolean enabled
    }
    PHOTOS {
        string id PK
        string library_id FK
        string status
        boolean eligible
        string lifecycle_status
        string relative_path
        string sha256
    }
    PHOTO_ANALYSIS {
        string id PK
        string photo_id FK
        float memory_score
        float ranking_score
        float final_ranking_score
        float local_score
        string score_kind
        string scoring_version_id FK
    }
    JOBS {
        string id PK
        string kind
        string status
        float budget_limit
        float spent
    }
    JOB_ITEMS {
        string id PK
        string job_id FK
        string photo_id FK
        string status
        string idempotency_key UK
        string completion_state
    }
    RELEASES {
        string id PK
        string render_profile
        string status
        string reconciliation_status
    }
    DISPLAY_HISTORY {
        int id PK
        string photo_id FK
        string release_id
        string selection_method
    }
    DEVICES {
        string id PK
        string token_hash
        string panel_profile
        boolean enabled
    }
```

### 12. 安全與信任邊界

```mermaid
flowchart LR
    subgraph BrowserZone["👤 瀏覽器信任邊界"]
        ADMIN["administrator"]
        VIEWER["viewer"]
    end
    subgraph WebZone["🌐 Web 邊界"]
        SESSION["Session + CSRF + 登入限流"]
        ROLE["角色權限"]
        DEVICE_AUTH["Device Secret 版本／Legacy Token HMAC 驗證 + IP HMAC 限流"]
        VALIDATION["JSON／範圍／路徑／Profile 驗證"]
    end
    subgraph RuntimeZone["⚙️ Runtime 邊界"]
        SERVICES["Services 商業規則"]
        SAFE_PATH["safe_join + 唯讀 /photos"]
        DBLOCK["SQLite WAL + busy timeout + writer lock"]
        SECRETS["加密 secrets；UI 只顯示遮罩"]
    end
    subgraph ExternalZone["外部／裝置信任邊界"]
        AI["🧠 Provider：HTTPS、Timeout、Budget、Schema"]
        ESP32B["📟 ESP32：Device Secret／Legacy Bearer + Manifest + SHA-256"]
        NAS["📁 NAS：唯讀原始照片"]
    end

    ADMIN --> SESSION --> ROLE --> VALIDATION --> SERVICES
    VIEWER --> SESSION --> ROLE
    ROLE -. "viewer 禁止寫入" .-> VIEWER_BLOCK["⛔ 不可改設定／建工作／發布／備份"]
    ESP32B --> DEVICE_AUTH --> VALIDATION
    SERVICES --> SAFE_PATH --> NAS
    SERVICES --> DBLOCK
    SERVICES --> SECRETS
    SERVICES --> AI
```

安全重點：Production 不使用 `os.system`、`os.popen`、`shell=True` 或 ExifTool Shell；裝置 API 只提供預先產生並驗證的靜態 Payload。Device Secret／Bearer Token 是認證而不是傳輸加密，HTTP 只適合隔離 IoT VLAN。

### 13. 失敗時系統保留什麼

```mermaid
flowchart TD
    FAILURE{"任何步驟失敗"} --> KIND{"失敗位置"}
    KIND -->|掃描／NAS 暫時離線| KEEP_PHOTO["保留舊照片資料；不大量標 Missing"]
    KIND -->|AI／Budget／Timeout| KEEP_ANALYSIS["保留可診斷狀態與既有分析；未知請求先核帳"]
    KIND -->|Renderer| KEEP_RELEASE["保留目前正式 Release 與電子紙舊畫面"]
    KIND -->|多 Profile pointer／DB history| COMPENSATE["還原全部舊 pointer；標記 staged_failed"]
    KIND -->|裝置下載／SHA／BUSY| KEEP_DISPLAY["不覆寫最後成功顯示狀態；測試 Assignment 可重試"]
    KIND -->|Backup restore| KEEP_DB["未通過驗證前不替換正式 DB"]
    KIND -->|未知 Release 檔案| KEEP_ORPHAN["只標記 orphan；不自動刪除"]
```

更細的錯誤碼與操作步驟請見[錯誤碼](docs/operations/ERROR_CODES_ZH_TW.md)、[疑難排解](docs/operations/TROUBLESHOOTING_ZH_TW.md)、[備份還原](docs/operations/BACKUP_RESTORE_ZH_TW.md)與[最終跨模組稽核（歷史）](docs/archive/reports/FINAL_CROSS_MODULE_HARDENING_REVIEW_ZH_TW.md)。

## Docker 快速安裝

需求：Docker Engine 24+ 與 Compose v2。先選擇正式 NAS 或本機開發流程。

UGREEN Compose 專案可使用預設的 `latest` 與 `pull_policy: always`。先設定 `.env` 和資料／照片路徑。GHCR 套件若要求授權，請在 NAS 的 Registry 設定登入。更新前先備份並保留現有資料掛載、唯讀照片掛載、環境變數和連接埠，穩定版發布後按「重新部署」。需要更新器的前置檢查與 recovery point 時，使用下方 CLI 流程。完整步驟見[NAS 更新指南](docs/operations/NAS_TAG_DEPLOYMENT_ZH_TW.md)。

若要使用更新器的前置驗證與 recovery point，準備同版部署檔、`.env.nas`、已存在且互不巢狀的 canonical 資料／照片目錄與實際 URL，再確認 GHCR 版本已發布後執行：

```bash
# vX.Y.Z 必須換成實際已發布版本；首次納管才加 --initialize。
sudo ./scripts/update_nas.sh --initialize vX.Y.Z
# 日後更新：sudo ./scripts/update_nas.sh vX.Y.Z
```

更新器會檢查 marker、lock、部署契約與 recovery point，再以 `--no-build` 重建。這個 CLI 路徑不要用手動 Compose up 繞過更新器；UGREEN 一鍵路徑則依 NAS 更新指南設定。兩種方式都不在 NAS 使用原始碼 Build。可信任 LAN HTTP 要一併設定 `INKTIME_COOKIE_SECURE=0`、`INKTIME_ALLOW_INSECURE_HTTP=1`、`INKTIME_PROXY_TRUST=0`，並使用實際 LAN IP；此模式會標示 degraded，不能公開至 Internet。HTTPS 使用 Secure Cookie 與正確反向代理。

本機開發／模擬使用：

```bash
cp .env.local.example .env
# 填入實際 INKTIME_DEV_PUBLIC_URL、綁定位址與資料／照片路徑。
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build
```

開發 override 預設向 LAN 開放 Web；只在本機測試時把 `INKTIME_DEV_BIND_ADDRESS` 改成 `127.0.0.1`。以上是部署者操作範例；本儲存庫的一般開發測試與建置由 Hosted CI 執行，見 [AGENTS.md](AGENTS.md)。

三個服務共用同一映像與 `/data`，原始照片掛載為 `/photos:ro`：

- `inktime-web`：Gunicorn 管理介面與裝置 API。
- `inktime-worker`：照片掃描、分析、重試與渲染工作。
- `inktime-scheduler`：排程、租約回收、備份與保留策略。

完整資源上限、Volume 權限、健康檢查、HTTPS 與回滾見 [Docker 部署規格](docs/operations/DOCKER_GUIDE_ZH_TW.md)。

## 首次使用

1. 建立管理員並登入。
2. 尚未準備模型或電子紙時，可將照片放進 `simulation_photos/`，到「維護」按「掃描並送到虛擬墨水屏」，再用獨立的 `/virtual-display` 接收正式 Manifest 與 BIN；這個流程不會呼叫模型。
3. 要啟用 AI 時，到「設定」搜尋「分析執行模式」，選 `automatic_ai`；再到「模型」設定 Provider 專屬模型、Key 與價格。本機選片不必設定模型。
4. 到「維護」輸入容器內照片路徑（Compose 預設 `/photos`），建立背景掃描工作。
5. 到「工作」以少量非敏感照片建立 `single` 分析，確認預算後啟動；從 [Activity／AI Trace](docs/guides/ACTIVITY_AI_TRACE_ZH_TW.md) 與成本核對是否真的呼叫模型。
6. 到「渲染」預覽並選擇內建的手寫／文青繁中字型，測試渲染後發布與面板一致的四色／六色／七色版本；需要時仍可上傳其他字型。
7. 新自製板只需在相框設定 Wi-Fi／InkTime URL：內網自動加入，公開網址在網站按一下核准；不需配對碼或手動 Token。韌體透過可恢復 claim／confirm 自動保存連線憑證，confirm 後建立裝置。Stock PhotoPainter 可在網站手動新增。
8. 到「備份」建立並下載第一份備份。

## 歷史今日與安全換圖

「渲染」頁的「歷史今日／隨機一天」可依年份、人物／旅行／風景、城市、國家、近期顯示紀錄與未顯示狀態選擇歷史日期。候選一律要求為合格、非 Missing、非人工排除且原始檔目前可讀；沒有結果時會保留所有篩選條件並明確提示，不會改選被排除的照片。

選定日期後可同日重抽（跨年份），支援完全隨機、最終分數加權、前 N 名與人物／旅行偏好，且不會立刻抽回目前照片。正式 Release 會經由背景 Worker 與 Server Renderer 建立，完成後才寫入顯示歷史；「傳送到墨水屏測試」同樣由 Server Renderer 產生獨立 device-test Release，不覆寫正式排程。

## 不用修改程式碼的日常設定

一般、分析、Worker 待機、模型、成本、渲染、裝置、Log 層級、安全與備份設定都在「設定」頁。每次修改會記錄時間、使用者、來源 IP、舊值／新值摘要與生效方式；Secret 不會寫入歷史。只有 Volume、Port、映像、HTTPS 與 Docker cgroup／Log 輪替屬於一次性部署邊界。完整欄位、預設值、範圍與風險見 [管理指南](docs/guides/ADMIN_GUIDE_ZH_TW.md)。

## 照片評分與模型調整在哪裡

管理介面的「設定」與「評分」頁提供：

- `model.analysis_model`：全域單次分析模型；Provider 專屬 `model` 非空時優先。`model.low_model`／`model.high_model` 僅保留舊資料相容。
- 「評分」頁：現行 Schema v6 評分規則、固定排名公式、版本歷史與單張測試台。
- `analysis.stage_two_threshold`：舊版兩階段設定的讀取相容欄位，不會恢復第二次圖片請求。
- `render.memory_threshold`：舊設定相容欄位，自動 AI 選片不使用它。

完成現行 v6 或相容 v4/v5 分析的資料列以 `score_kind=semantic` 標記，模型只輸出 `memory_score`、`visual_score` 與特殊程度；Server 以 `ranking-v5-ai-first` 的固定回憶 67%、視覺 33%、本機品質 0% 計算基礎分，再套用特殊程度與最愛提升。本機品質是 candidate qualification／quality gate，不是 ranking weight；本機影像分析以 `score_kind=local_quality` 標記，只保存 `local_score` 與本機特徵，正式語意排名欄位為 `NULL`。`automatic_ai` 要求本機特徵與有效的 v6 semantic 安全分析都完成，不以 local quality 分數補位或與 semantic 分數混比。無法可靠辨識的歷史列標為 `legacy`；v1–v3 歷史分數不直接轉成現行 semantic 排名。測試台照片只在暫存目錄停留，但模型 Token 與費用仍會記入成本頁。完整資料流見 [專案架構與評分流程](docs/architecture/ARCHITECTURE_ZH_TW.md)。

## Token 與成本控制

新工作使用「單次完整分析」：本機預篩後只送一次圖片 Vision，只在本機抽取 JSON 並驗證，不追加模型 JSON 修復。相同 SHA-256 的可相容結果可繼承；短文案與所有分數在同一次圖片請求輸出；不另生成長描述。管理介面提供每日、每月、單工作與單張照片停止值。詳見 [Token 成本指南](docs/reference/TOKEN_COST_GUIDE_ZH_TW.md)。

## ESP32 配對與可靠性

新版韌體不再把金鑰放在 URL。新自製裝置以自動配對取得一次性領取的 Device Secret 與 credential version；既有裝置仍可用 Legacy Bearer Token，PhotoPainter Stock 維持 `/dataUP` 並不進入配對流程。裝置以對應憑證取得專屬面板 Profile 的 Manifest，優先讀取 Offline Queue，嚴格驗證 Item 綁定的相對下載 URL、尺寸、格式、長度與 SHA-256；只有 Queue 404／空白才回退 Latest Release。顯示事件先持久化 NVS，再以 canonical `/api/device/v1/queue/ack` 重送穩定 idempotency key；成功顯示的 SHA／Release／Profile／rotation／board 完全相同時可安全跳過刷新，forced refresh 與狀態損壞會 fail closed。裝置也會回報設定 ACK、firmware、RSSI、Heap／PSRAM 與最後錯誤。既有 EOL GDEY073D46 與新 GDEP073E01 有不同 compile profile；Scheduler 以低頻掃描建立離線／恢復通知，可選去重 Webhook。完整設定見[裝置可靠性與六／七色渲染指南](docs/devices/DEVICE_COLOR_NOTIFICATION_GUIDE_ZH_TW.md)與[ESP32 自動配對與憑證生命週期](docs/devices/ESP32_AUTOMATIC_PAIRING_ZH_TW.md)。

## 原生安裝與相容 CLI

需求為 Python 3.12（套件支援 `>=3.12,<3.13`，與正式映像一致）：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python server.py                 # 僅本機開發；保持此終端執行
# 另開終端，使用相同環境／路徑：
python -m inktime.app.workers.runner
# 再開一個終端：
python -m inktime.app.workers.scheduler
```

正式環境不可使用 Flask Development Server；請使用 Docker 或 `gunicorn server:app`。原生程序不會自動載入 Compose 的 `.env`；使用 `INKTIME_DATA_DIR`／`INKTIME_PHOTO_DIR` 等 RuntimeConfig 環境變數。`analyze_photos.py` 是建立新版持久化工作並執行一輪 Worker 的相容命令；分析、評分、渲染與發布都由 Modern Web／Worker／Scheduler 流程處理。

## 安全注意事項

- 不要 Commit `.env`、`config.py`、資料庫、Session Key、API Key、Device Secret 或 Legacy 裝置 Token。
- 公網部署必須使用 HTTPS、Secure Cookie、反向代理限流與 NAS 最小權限。
- HTTP 模式只可用於可信任 LAN／測試；`INKTIME_COOKIE_SECURE=0` 不適合公開網路。
- Reverse Proxy 必須只傳入可信任來源的 `Host`、`X-Forwarded-Proto` 與 `X-Forwarded-For`，且 `INKTIME_PROXY_TRUST` 要等於實際 Proxy hop 數。
- Webhook 會把通知內容送到外部服務；目的地只允許 DNS-pinned HTTPS、禁止 redirect 與內部位址，Bearer Token 仍應視為高敏感 Secret。
- Device Secret 只在自動配對 claim 回應中交付一次；Legacy Token 仍只存於裝置受保護設定。兩者都不要放進 URL、Log、截圖或文件。
- Legacy Web／Analyzer／Renderer 與 `/static/inktime/<key>/...` 路由已退休；保留的 Legacy Device Token 認證不代表舊 URL 路由仍可啟用。
- viewer 只能查看，不能修改設定、建立／控制工作、管理配對／憑證、發布或備份。

詳見 [安全指南](docs/operations/SECURITY_GUIDE_ZH_TW.md)與[錯誤碼](docs/operations/ERROR_CODES_ZH_TW.md)。

## 更新、遷移與回滾

更新前先從介面建立備份；NAS 依 [Tag 指南](docs/operations/NAS_TAG_DEPLOYMENT_ZH_TW.md)執行更新器，開發環境才依其 Compose 流程重建。Migration 使用版本、狀態歷史、單一交易、升級前備份與完整 `integrity_check`；任何失敗或未完成狀態都會停止啟動。回滾時停止三個服務，使用離線還原工具驗證並原子恢復舊資料庫與映像。詳細步驟見 [遷移指南](docs/operations/MIGRATION_GUIDE_ZH_TW.md)與[備份還原](docs/operations/BACKUP_RESTORE_ZH_TW.md)。

## 如何確認系統真的完成工作

| 看到的狀態 | 可以確認 | 接著核對 |
|---|---|---|
| `/health/ready` 正常 | Web 啟動依賴已就緒 | Worker／Scheduler 心跳與待處理工作 |
| 工作 `completed` | 該策略已結束 | `local`、預篩、繼承、cache 或實際 Provider attempt |
| AI Trace 有請求 | 有模型嘗試的紀錄 | usage、served model、時間戳與完整回應；Trace 可能已過保留期 |
| usage 為 `unknown` | 費用仍無法確定 | Provider 對帳與保留額；不可當作免費或直接重送 |
| Release `published` | Server 已產生並發布可下載版本 | 裝置取得的 Release／SHA、下載與顯示 ACK |
| 設定 ACK 成功 | 裝置確認某一設定版本 | 不是照片已刷新或電池功耗已驗收 |
| 裝置能耗頁空白 | 尚無可呈現樣本 | 實際配對與 `device_power_samples` 遙測，不補造量測 |

管理員常用路徑：`/photos` 照片、`/jobs` 工作、`/providers` 模型、`/settings` 設定、`/rendering` 渲染、`/activity` 活動、`/ai/traces` 分析追蹤、`/help/controls` 功能說明。完整問題分流見[Activity 指南](docs/guides/ACTIVITY_AI_TRACE_ZH_TW.md)。

## 升級後的資料保護

- **付費狀態**：Migration 61 保存請求檢查點、回應、用量與共享預算。未知請求重啟後仍禁止自動重送；未對帳保留額不因逾 24 小時自動失效。
- **密鑰身分**：Migration 62 加入 `runtime_identity`。已記錄指紋的資料庫與錯誤 `session.key` 組合會以 `SESSION-003` 停止；應找回匹配密鑰，不刪指紋繞過保護。舊備份無指紋時仍須另外核實身分。
- **歷史修復**：Migration 63 僅修已知分析 JSON 包裝中的 `types` enum；不把相同文字一律替換到短句、其他欄位或原始 Provider 回應。
- **自動保留**：未自訂的 Decision Trace 180 天、候選 60 天、裝置事件 180 天、Queue Event 90 天、Job Log 30 天政策會由 Scheduler 清理。Shadow 仍為觀察模式，沒有已實作的清理 handler。AI Trace 30 天與 usage 400 天屬各自政策；詳見[資料生命週期](docs/resilience/DATA_RETENTION_ZH_TW.md)。

### 備份範圍不能互換

| 類型 | 包含 | 不代表 |
|---|---|---|
| Web metadata ZIP | 經移除 Secrets 的 DB、非敏感設定、Manifest／雜湊 | 原圖、Release payload 與 session key 已備份 |
| NAS updater recovery point | 更新前 DB、受保護密鑰與映像身分等復原資訊 | 相簿的獨立異地備份 |
| 原圖／Release 檔案備份 | 由部署者以 NAS snapshot 等保存實體檔 | 可在線上覆蓋 SQLite WAL 資料庫 |

還原需停止三個程序、取得 exclusive runtime lock 並驗證 Manifest。一般還原可向前 Migration；`--exact-snapshot` 保留舊 Schema，必須搭配相容舊映像。精確步驟與密鑰復原見[備份還原](docs/operations/BACKUP_RESTORE_ZH_TW.md)、[Secret Recovery](docs/operations/SECRET_RECOVERY_ZH_TW.md)。

## 常見問題

- 沒有照片：到「維護」確認容器路徑是 `/photos` 且 Volume 可讀。
- 工作不動：到「診斷」確認 Worker 與 Queue，再看「錯誤中心」。
- 模型結果無效：確認模型支援 JSON Schema；系統只修復一次，避免無限成本。
- 繁中變方框：到「渲染」確認已選取內建芫荽／霞鶩文楷 TC，或上傳涵蓋短文案所有字元的繁中字型；系統不會靜默改用 PIL 預設字型。
- 裝置 401／403：Device Secret／credential version 已撤銷、Legacy Token 錯誤或裝置被停用；自動模式請由管理員啟用重新配對，Legacy 模式才重新產生並更新 Token。

更多處理方式見 [疑難排解](docs/operations/TROUBLESHOOTING_ZH_TW.md)。效能證據見 [100,000 筆報告](docs/reports/PERFORMANCE_REPORT.md)，歷史完成邊界見 [實作報告](docs/archive/reports/FINAL_IMPLEMENTATION_REPORT_ZH_TW.md)。

## 正式發布與裝置安全邊界

- 一般發布、歷史選片與排程共用候選資格：可選、active、未禁止顯示，且原始檔仍位於啟用的 Library Root。`automatic_ai` 要求有效分析；允許本機來源的模式可使用完成 Scanner 特徵的照片，來源逐張凍結於 Render Plan。
- Release 先產生 staged 檔案並驗證 Manifest／大小／SHA-256，再以補償式流程切換 Profile pointer、提交 DB 與 `display_history`。啟動時標記漂移，失效 pointer 可回復到同 Profile 最新完整版本，但不自動刪除未知 Release。
- 裝置仍使用 `Authorization: Bearer`；自動模式另帶 `X-InkTime-Credential-Version`，Legacy 模式維持相容 Token。Device Secret／Bearer Token 不會加密 HTTP；HTTP 只適合隔離 IoT VLAN，跨網路必須使用已驗證 CA 的 HTTPS 或 VPN。
- 六／七色 Profile 明確宣告不支援 Partial Refresh；正式韌體已實作經驗證的相同內容跳過刷新，但真實面板的 BUSY、方向、殘影、色彩與功耗仍須實體驗收。
- 預設備份只有 Metadata DB，不含原始照片或 Release Payload。還原後會進行 Release reconciliation。

詳見[裝置傳輸安全](docs/devices/DEVICE_TRANSPORT_SECURITY_ZH_TW.md)、[安全 OTA 設計](docs/devices/SECURE_OTA_DESIGN_ZH_TW.md)與[最終跨模組稽核（歷史）](docs/archive/reports/FINAL_CROSS_MODULE_HARDENING_REVIEW_ZH_TW.md)。

## 授權

本專案依原始儲存庫授權條款發布；ESP32 使用的第三方函式庫另依其授權。內建芫荽與霞鶩文楷 TC 均採 SIL Open Font License 1.1，授權全文與固定版本資訊隨字型資產附上。
