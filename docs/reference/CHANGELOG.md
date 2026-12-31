# InkTime 版本紀錄

## 未發行 · PR #329

追蹤問題以 GitHub issue 編號為準。歷史代號必須連同報告名稱及版本引用，例如 #222 對應本輪上線審查 D-03，#261 對應本輪 F-02。不同報告的同名 F 編號不代表同一項問題。未能核對的外部編號不推定為已修復。

- Migration 84「依原付費操作及預留補回可確定的 OpenAI 帳戶收據」也更新顯示確認觸發器、內容識別、時間與索引、工作及裝置狀態、預覽確認與登入撤銷。保留原登錄名稱供升級核對。
- Migration 85 保護錯誤活動時鐘的單筆紀錄並新增分析分頁索引，截圖與疑似敏感內容仍可分析，另由本機與模型決定顯示。明確禁止上傳的內容及副本仍受保護。未知單價沿用預算預留，平台可停止請求。

本頁依 Git 標籤整理每版的功能、修正、部署方式與已知驗證範圍。版本日期採台灣時間，以 GitHub 發布日為準。只有標籤的版本另列提交日期。每版的來源提交及差異連結可追溯完整 Git 歷史。

- 穩定 NAS 部署可使用 `ghcr.io/steven87090799/inktime:latest`，並在發布後確認 [GitHub 最新正式版](https://github.com/steven87090799/InkTime/releases/latest) 的安裝包與映像。
- 固定版本部署使用已發布的 `vX.Y.Z`，試用候選版使用明確的 `vX.Y.Z-rc.N`。發布完成後可由 Release 附件的 `release.json` 與 `SHA256SUMS` 核對來源與產物。
- NAS 映像、ESP32 韌體及相框的內容 Release 各有自己的生命週期。遇到韌體修正，依板型選擇產物並在實體相框驗證。[NAS 更新指南](../operations/NAS_TAG_DEPLOYMENT_ZH_TW.md) · [PhotoPainter 指南](../devices/WAVESHARE_PHOTOPAINTER_ZH_TW.md)

## [v2.6.2]

**類型** 正式版

### 主要變更

- 收錄 `v2.6.2-rc.1` 的第二輪上線修正。裝置管理顯示相框回報的電量，Playlist 預覽與模擬器換圖會核對回應的新舊，掃描詳情可查實際檔案統計與失敗項目。[PR #205](https://github.com/steven87090799/InkTime/pull/205)
- 16 字相框文案依照片中的具體細節，用自然的台灣口語寫出生活觀察與溫度，適合時帶點幽默。回看評分更看重有照片證據的故事，沿用既有模型輸出 Schema。地點採 GPS 優先，在視覺地標信心至少 0.90 時可接在地名後，例如「信義區・臺北101」。[PR #203](https://github.com/steven87090799/InkTime/pull/203)
- 整理中英文 README 的版本、部署及韌體更新入口。版本紀錄補齊歷史標籤、各版變更與已知驗證範圍。

### 可靠性與修正

- 修正固定同步的有效網路重試及今日、明日排程的未就緒訊息。PhotoPainter 的缺圖提示會跟著照片方向，涵蓋橫向 0°／180°、空白畫面及從電量頁回復。[PR #205](https://github.com/steven87090799/InkTime/pull/205) · [PR #206](https://github.com/steven87090799/InkTime/pull/206)
- 更新 NumPy 2.5.5、charset-normalizer 3.5.3、Pydantic 2.14.4、pydantic-core 2.50.5、httpx2／httpcore2 2.18.0 與 idna 3.21。amd64 及 arm64 依賴鎖檔保存確切版本及 wheel 檔雜湊。瀏覽器回歸使用 Playwright 1.65.2。[PR #202](https://github.com/steven87090799/InkTime/pull/202) · [PR #198](https://github.com/steven87090799/InkTime/pull/198)
- Migration 83 關閉 Shadow 尚未支援的預覽產出並保留抽樣設定。PR 轉為可審查時，兩道 CI 可在來源提交、基底、合併樹及測試計畫相符時重用已通過的結果。[PR #204](https://github.com/steven87090799/InkTime/pull/204)

### 部署與驗證

- 發布流程核對來源提交的 Repository gate 與 Container security gate，從同一提交建置雙架構映像，並以同一 digest 打包 NAS 安裝檔。Release 的 `release.json` 和 `SHA256SUMS` 可用於更新前核對。
- 固定部署指定 `v2.6.2`，穩定更新使用 `latest`。相框端的電量回報、醒來重試及提示旋轉需要對應韌體和硬體驗證。[NAS 更新指南](../operations/NAS_TAG_DEPLOYMENT_ZH_TW.md)

## [v2.6.2-rc.1]

**發布日期** 2026-12-09　**類型** 預發布版　**來源** [9fe0401](https://github.com/steven87090799/InkTime/commit/9fe04017d475876fb0fef73dc1fe94935b50be94)

### 主要變更

- PhotoPainter 連線並取得有效認證狀態時，會在關閉 Wi-Fi 前透過既有裝置狀態送出電量。裝置管理顯示電量百分比或尚未回報。[PR #205](https://github.com/steven87090799/InkTime/pull/205)
- 掃描詳情提供檔案統計與遮罩後的失敗明細。還沒有分析結果的照片仍可單獨更新最愛或拍攝日期。Playlist 預覽顯示裝置名稱。模擬器儲存 Preset 後立即可選。
- 草稿轉為可審查時，通過的 CI 在來源、基底、合併樹及測試計畫相同時可重用。Benchmark schema 走對應驗證，保留兩道必要檢查。[PR #204](https://github.com/steven87090799/InkTime/pull/204)

### 可靠性與修正

- 固定同步在重試期限內可以重新連網；今日與明日排程分別顯示未就緒狀態。Playlist 與模擬器避免失敗或較晚回來的舊資料覆蓋新結果。
- Migration 83 停用 Shadow 尚未支援的預覽產出，保留原有抽樣設定。另改善裝置設定撞版提示、窄版導覽、長路徑及全部日誌下載標籤。
- PhotoPainter 缺乏可替換照片時，底部文字會跟著照片旋轉。驗證涵蓋橫向 0°／180°、空白畫面與從電量頁回復。更新韌體後，已顯示的舊提示會在下一次收到有效缺圖狀態時重畫。[PR #206](https://github.com/steven87090799/InkTime/pull/206)

### 部署與驗證

- 已確認 `main` 兩道必要檢查、雙架構映像及 NAS 安裝包發布成功，安裝包與 GHCR 指向同一 digest。預覽部署指定 `v2.6.2-rc.1`。
- 實體相框仍需驗證喚醒後的連網重試、電量回報及提示方向。[Release 與安裝包](https://github.com/steven87090799/InkTime/releases/tag/v2.6.2-rc.1) · [完整差異](https://github.com/steven87090799/InkTime/compare/v2.6.1...v2.6.2-rc.1)

## [v2.6.1]

**發布日期** 2026-11-27　**類型** 正式版　**來源** [92866f9](https://github.com/steven87090799/InkTime/commit/92866f9a8ee7ec35c4a8a0fc99f850a1cc7bec7e)

### 主要變更

- OpenAI 每月補齊可優先分析今天起七天內的歷年同期照片，參考顯示次數與本機分數，再補其餘合格照片。也可選僅按顯示次數及本機分數排序。
- 新增共用或分開的 OpenAI 帳戶預算，保留目標帳戶、分片與結果。Migration 82 保存補齊進度、個別帳戶的暫停週期及管理員校準差額。
- A2 文案依畫面中的可見細節產出一句生活觀察，分析仍沿用相容的既有照片結果。

### 可靠性與修正

- 明確的帳戶額度拒絕可保存到下個週期，另一組已設定的帳戶可繼續尚未執行的照片。待查證或已準備的 Batch 保留原帳戶與證據。
- 送出縮圖前重新檢查圖庫狀態和工作授權；累計預算依 InkTime 帳本估算，可在管理頁校準其他服務或額度按比例發放的差異。
- 收錄 `v2.6.1-rc.1` 的照片掛載保護、付費紀錄重用及 Batch 恢復修正。[PR #199](https://github.com/steven87090799/InkTime/pull/199)

### 部署與驗證

- 可使用 `v2.6.1` 固定映像或按正式版發布流程更新。部署後可在診斷核對來源提交，再以合適帳戶驗證預算與補齊策略。[Release 與安裝包](https://github.com/steven87090799/InkTime/releases/tag/v2.6.1) · [完整差異](https://github.com/steven87090799/InkTime/compare/v2.6.0...v2.6.1)

## [v2.6.1-rc.1]

**發布日期** 2026-11-21　**類型** 預發布版　**來源** [eac3e4a](https://github.com/steven87090799/InkTime/commit/eac3e4af3bf3cd31d44993eece9a7fcc99bfae16)

### 主要變更

- NAS 啟動先驗證真實掛載。資料庫、快取、備份或發布目錄若與唯讀原始相簿樹重疊，會在建立應用程式資料前中止。
- 即時分析先依照片內容重用已保存文案。照片頁可復原持久保存的 Chat Completions 或 Responses 回應，沿用原操作的帳務。
- 排除照片篩選保留跨頁選項；單張渲染沿用排程文案。Batch 詳情分頁，成本摘要仍按整批計算。[PR #196](https://github.com/steven87090799/InkTime/pull/196)

### 可靠性與修正

- Batch 匯入沿用原送件計畫。曾下載的本機結果與舊收據可恢復；再次下載會核對原帳戶、端點與專案。
- 已知費用預留可安全結算；評分與 Provider 測試共用重送保護。時限以工作實際完成時間判斷。
- 今日設定不會被明日排程的未就緒回應覆寫；排程暫時失敗時可使用符合條件的已驗證快取。重新配對、發布目標與重覆備份的邊界亦補上檢查。[PR #192](https://github.com/steven87090799/InkTime/pull/192)

### 部署與驗證

- 候選版以 `v2.6.1-rc.1` 固定映像提供。合成資料測試涵蓋掛載、付費回應恢復、Batch 分頁及重試邊界；正式 NAS 及相框是獨立驗收項目。[Release 與安裝包](https://github.com/steven87090799/InkTime/releases/tag/v2.6.1-rc.1) · [完整差異](https://github.com/steven87090799/InkTime/compare/v2.6.0...v2.6.1-rc.1)

## [v2.6.0]

**發布日期** 2026-10-31　**類型** 正式版　**來源** [6c010e9](https://github.com/steven87090799/InkTime/commit/6c010e9b420052616c96e6eda30a820702973698)

### 主要變更

- 新增 OpenAI Direct API，使用官方 SDK、單圖片請求與 Structured Outputs。可獨立設定模型、Key、組織／專案與推理強度。
- 補齊工作可由 OpenAI 處理從最舊開始的缺少結果照片，由 OpenRouter 免費路由補隔日歷年同期。跨 Provider 依照片內容 SHA 重用有效結果。
- 預算可按日、按週期自訂，並設定提醒和暫停百分比、自動續行及並行數。成本頁顯示每張 Token、延遲和實測樣本外推。
- 改善橫向相框的雙直式照片文字配置。[PR #185](https://github.com/steven87090799/InkTime/pull/185)

### 可靠性與修正

- 持久帳本與序列化預留保護即時、Batch 及重試。清理舊使用紀錄不會重置本期費用。不明提交保留對帳狀態。
- 明確同意 Files 暫存後才啟用自動 Batch，處理亂序／部分結果、取消及恢復。明確的預算或額度拒絕保留原候選與分片。

### 部署與驗證

- 本版包含既有 OpenRouter 及 Chat Completions 相容設定。開啟 OpenAI 或 Batch 前核對帳戶、隱私和預算。來源回歸使用離線資料，涵蓋跨期帳務與雙路佇列。[Release 與安裝包](https://github.com/steven87090799/InkTime/releases/tag/v2.6.0) · [完整差異](https://github.com/steven87090799/InkTime/compare/v2.5.0...v2.6.0)

## [v2.5.0]

**發布日期** 2026-10-28　**類型** 正式版　**來源** [c882867](https://github.com/steven87090799/InkTime/commit/c8828679f1ce34e442b8d137adad99fb66b7af24)

### 主要變更

- 管理員可一鍵補齊缺少的模型資訊。預設關閉，預設並行 2、每分鐘 20 次，從最舊照片開始，只走驗證過的免費路由。已有有效結果的同一份照片內容會沿用結果。
- 可切換模型只重試原失敗照片。補齊頁顯示項目狀態、速度與剩餘時間估算。照片頁新增掃描入口及頻率控制。
- 裝置提供明確的重新配對修復操作，保留既有預設配置。[PR #184](https://github.com/steven87090799/InkTime/pull/184)

### 可靠性與修正

- 價格未知、模型下架、輸出不明或付費狀態待對帳時保存證據與佇列。一般完整分析維持 512 output tokens，可明確手動調高。
- 評分測試新增冪等、持久回應檢查點與預算保護。批次成本採增量更新，並將渲染清理移出長寫入交易。
- SQLite 升至 Migration 77，保存依內容索引的模型結果、補齊佇列與操作簽章。更新 psutil 7.2.2、Playwright 1.64.1 與 setup-python v7.1.0，保留兩架構鎖檔和雜湊。

### 部署與驗證

- Release 記錄了 amd64／arm64 來源復核、安裝包 SHA-256 與部署契約 3。裝置端重新配對修正需對應韌體 2.8.10。[Release、安裝包及原驗證紀錄](https://github.com/steven87090799/InkTime/releases/tag/v2.5.0) · [完整差異](https://github.com/steven87090799/InkTime/compare/v2.4.1...v2.5.0)

## [v2.4.1]

**發布日期** 2026-10-28　**類型** 正式版　**來源** [80eb6e7](https://github.com/steven87090799/InkTime/commit/80eb6e7d9f2d45059d05a61f422c456294e2d352)

### 主要變更

- 以 16 字短句、完整地名及重新配置的日期改善相框文字。單張橫圖有一行較大的日期；橫雙圖與單張直圖以兩行區分年份和月日。[PR #180](https://github.com/steven87090799/InkTime/pull/180) · [PR #181](https://github.com/steven87090799/InkTime/pull/181)

### 可靠性與修正

- 底部文案與地點一起估算字級，較長地名可依可用寬度排成兩行。直雙圖先選合適的日期字級，再把剩餘空間分給文句和地點，保留原輸入的日期與地標。

### 部署與驗證

- 固定部署用 `v2.4.1`。依需要重新發布相框內容，再核對長地點、雙圖短句與日期在面板上的顯示。[Release 與安裝包](https://github.com/steven87090799/InkTime/releases/tag/v2.4.1) · [完整差異](https://github.com/steven87090799/InkTime/compare/v2.4.0...v2.4.1)

## [v2.4.0]

**發布日期** 2026-10-27　**類型** 正式版　**來源** [81ab3a7](https://github.com/steven87090799/InkTime/commit/81ab3a7a299a8bc6f8375cb85421597e6fcdb67d)

### 主要變更

- 加入照片 GPS 位置證據、行政區快取及可見地標欄。掃描／分析可從離線地點資料補行政區，視覺地標跟原分析一起送出並可以留空。[PR #168](https://github.com/steven87090799/InkTime/pull/168)
- 歷年同期排程依真的交付狀態準備隔日，記錄選片候選和已確認顯示的次數。同期無合格結果時可選標示為候補的高分照片。[PR #170](https://github.com/steven87090799/InkTime/pull/170)
- 純照片內容的換圖與背景分析工作分開。版面新增較清楚的日期及短句排法，照片原本的幾何配置仍按各版型處理。[PR #172](https://github.com/steven87090799/InkTime/pull/172)

### 可靠性與修正

- 保留匯入與快取中的地標證據，避免同張照片的標籤在重用舊分析時遺失。
- 新版渲染快取區分日期排版、文字間距及地點證據變動。短句以 16 字為準，並保留完整地點標籤的處理。
- 可區分審核保留與內容排除；隔離的單張 HTTP 400 不會讓已在正常運行的分析工作全面暫停。供應商等待期間保留佇列，免費配額政策與已付費分析的快取身分分開。

### 部署與驗證

- 使用 `v2.4.0` 安裝包。升級後依目標版型核對日期與地標，並核對排程畫面中候補、未下載和已顯示的狀態。[Release 與安裝包](https://github.com/steven87090799/InkTime/releases/tag/v2.4.0) · [完整差異](https://github.com/steven87090799/InkTime/compare/v2.3.0...v2.4.0)

## [v2.3.0]

**發布日期** 2026-10-21　**類型** 正式版　**來源** [17563d7](https://github.com/steven87090799/InkTime/commit/17563d7d0ffd24632cf46bce20d4b97cab78ef71)

### 主要變更

- 導入 Schema v6 的安全審核。一般模型分析以一張照片及一次請求取得分類、評分、短句、排除與旋轉資料。
- 明確不適合相框的照片自動排除。不確定的分類或方向先進入待審，網頁支持角度預覽和人工旋轉。[PR #167](https://github.com/steven87090799/InkTime/pull/167)

### 可靠性與修正

- 相框下載前重新確認照片內容 SHA、審核狀態及渲染角度。既有核准只有在證據一致時沿用，風險資訊改變會重新進入審核。
- 保留 v4／v5 的歷史結果與原有請求規格，歷史結果可供閱讀。v6 新增的安全證據由對應規格取得。

### 部署與驗證

- 升級後可由照片審核頁確認待審與旋轉。現行發布和安全條件依所使用的版本和模式核對。[Release 與安裝包](https://github.com/steven87090799/InkTime/releases/tag/v2.3.0) · [完整差異](https://github.com/steven87090799/InkTime/compare/v2.2.0...v2.3.0)

## [v2.2.0]

**發布日期** 2026-10-21　**類型** 正式版　**來源** [5908c28](https://github.com/steven87090799/InkTime/commit/5908c28d1e437766c592f47206f9a314b3f7ae84)

### 主要變更

- 將 C 色彩模式「微暖增豔」設為預設，仍可選原本的電子紙色彩模式。預設相框配置改用自動照片版型、橫向及填滿保留比例。
- 自動版型依相框與來源照片方向決定單張或雙張，底部可顯示左側文案及右側日期。日期缺少時留空，僅本機工作也可配對照片。[PR #161](https://github.com/steven87090799/InkTime/pull/161)

### 可靠性與修正

- 更新預設版型與色彩的遷移，保留裝置關聯。修正自動選片、正式下載、儀表板候補與渲染預覽的邊界，新增色彩參考結果回歸。

### 部署與驗證

- 部署後可在模擬器比對色彩及面板畫面；如需復現舊色彩，可依渲染設定固定所用模式。[Release 與安裝包](https://github.com/steven87090799/InkTime/releases/tag/v2.2.0) · [完整差異](https://github.com/steven87090799/InkTime/compare/v2.1.1...v2.2.0)

## [v2.1.1]

**發布日期** 2026-10-18　**類型** 正式版　**來源** [6422a24](https://github.com/steven87090799/InkTime/commit/6422a24e917bad6b892445a21443f67c63241591)

### 主要變更

- 開始提供固定標籤的 NAS 安裝 ZIP、部署環境範例、Compose 和檢核表。UGREEN 現有專案可透過 `latest` 更新。
- 大型相簿採串流掃描及每批 500 張選取。隱藏相簿、含百分比的檔名及逐檔格式錯誤都可辨識，錯誤清單支援游標分頁。
- Migration 68 保存照片內容替換前後的模型證據與付費請求檢查點。雙圖附說明按各自內容顯示文句和拍攝日期。[PR #162](https://github.com/steven87090799/InkTime/pull/162)

### 可靠性與修正

- 在 API、單張、Batch 和實際提交時核對內容排除與照片隱私。重算需要明確確認，原有付費結果可以恢復。
- 強化裝置無密碼加入、配對與登入處理。PhotoPainter 改用有界的完整 HTTP JSON 回應讀取，修復 TLS 分段造成的空輸入。[PR #150](https://github.com/steven87090799/InkTime/pull/150)
- 依賴更新包含分架構輪檔驗證。CI 增加可驗證的 PR 中繼資料重用、時間資料與自動修復 Dependabot 鎖檔。[PR #156](https://github.com/steven87090799/InkTime/pull/156)

### 部署與驗證

- 照片／文案內容 SHA 不符時停止渲染。需要新的日期和文句畫面時，依新版渲染後重新發布。韌體端的接收修正需用對應韌體驗證。[Release 與安裝包](https://github.com/steven87090799/InkTime/releases/tag/v2.1.1) · [完整差異](https://github.com/steven87090799/InkTime/compare/v2.1.0...v2.1.1)

## [v2.1.0]

**提交日期** 2026-09-26　**類型** 歷史版本標籤　**來源** [27fcff4](https://github.com/steven87090799/InkTime/commit/27fcff47b8283b17d648e8817f7c3ccee94dd972)

### 主要變更

- Schema v5 將評分、單行短句、內容篩選和方向合為一次圖片請求，預設最多 512 output tokens；v4 仍可讀取。[PR #130](https://github.com/steven87090799/InkTime/pull/130)
- 強化已送付費請求的持久狀態、預算預留、Batch 收據和秘密身分核對。未能確認的請求保留帳務證據。[PR #134](https://github.com/steven87090799/InkTime/pull/134)

### 可靠性與修正

- Migration 63 修復已知 `types` enum 結構，保留文字及原始 Provider 回應。備份改在目標掛載處產出緊湊副本，並補 Worker 超時後的重啟保護。[PR #139](https://github.com/steven87090799/InkTime/pull/139)
- PhotoPainter 保留 ALDO3 供電並維護 ACK 持久狀態，減少有界喚醒工作。[PR #131](https://github.com/steven87090799/InkTime/pull/131) · [PR #140](https://github.com/steven87090799/InkTime/pull/140)
- 測試更新至實際產品契約，並更新 requests、Pillow HEIF、OpenCV、cryptography、fonttools 與容器工作流程依賴。

### 部署與驗證

- 歷史版本具有 `v2.1.0` Git 標籤和可讀取的 amd64／arm64 GHCR manifest。原始 NAS 安裝 ZIP 無附檔紀錄。精確映像 digest 為 `sha256:7269931bf9e5b50c570e3358f1aa3a9738a1f891998c426efedb3c5427867ec6`。[歷史標籤](https://github.com/steven87090799/InkTime/tree/v2.1.0) · [完整差異](https://github.com/steven87090799/InkTime/compare/v2.0.0...v2.1.0)

## [v2.0.0]

**發布日期** 2026-09-08　**類型** 首個版本化容器發布　**來源** [027bbd8](https://github.com/steven87090799/InkTime/commit/027bbd8c09edd8234f990d28b62196f7e1e663a7)

### 主要變更

- 建立雙架構 NAS 容器發布。PhotoPainter 支援內部 FFat 快取及 16 個預排顯示時段，提供快取狀態與儲存遙測。[PR #122](https://github.com/steven87090799/InkTime/pull/122)
- 基線包含三程序 Docker、繁體中文管理介面、照片匯入、持久工作、成本紀錄、裝置管理，以及當時的 v4 內容篩選與排名。[PR #113](https://github.com/steven87090799/InkTime/pull/113)

### 可靠性與修正

- 保護批次快取儲存預留、路徑與掛載、NAS 備份恢復及經認證的裝置能力降級隔離。
- 整理傳統圖片格式與 HEIC 預覽，保留本機候補與旅行分數的相容行為。[PR #111](https://github.com/steven87090799/InkTime/pull/111) · [PR #112](https://github.com/steven87090799/InkTime/pull/112)

### 部署與驗證

- 原 Release 記錄精確來源的兩道必要 CI 均通過。可查到 amd64／arm64 的歷史映像 manifest。該筆 Release 未附 NAS 安裝 ZIP，實際 NAS 重啟也沒有在原 Release 中驗收。[歷史 Release](https://github.com/steven87090799/InkTime/releases/tag/v2.0.0)

## 第一個正式標籤之前

### 2026-09-03 現行文件與升級設定修復

- 文件依 main `51309e2` 校正至 Migration 57、Vision v4、當時的設定頁與部署契約。
- 整合 NAS、Web、ESP32 上線指南及 7C 韌體入口。
- 設定快照略過退休項目，修復舊資料庫無法儲存一般設定。
- 恢復照片庫的舊模型歷史顯示與搜尋，詳情保留原始分數。儀表板區分本機完成、當時的 v4 與歷史模型張數。

### 2026-08-31 主線文件同步（程式基準 `48d2b8d`）

- 同步 README、部署、架構、韌體指南及文件索引，修正早期分析流程、ExifTool 及 13.3 吋配置說明。
- 補上本機模式、AI 啟用流程、Activity、AI Trace 與費用紀錄判讀，保留歷史報告的原量測日期。

### 2026-08-19 至 2026-08-31 主線摘要

- NAS 改以 Git 標籤發布 GHCR，加入路徑、marker、lock、部署契約 3 與唯讀 recovery point 保護。
- PhotoPainter Rev2.0 TG28 修正 ALDO4，加入 KEY1 電源頁、顯示後恢復原圖與 Portal timeout 保護。
- Legacy Web、Analyzer、Renderer 退休，保留舊資料庫表與 Device Token 相容路徑。
- 加入安全清理未引用的照片分析歷史；Activity 增量輪詢保留事件與工作控制更新。
- Migration 52 加入 Provider 專屬模型欄位、OpenRouter 完整模型 ID 驗證及 `reasoning.effort=none`。
- 新增截圖和嚴重模糊選片門檻與容器 SQLite 安全更新。測試及驗收以當次來源紀錄為準。

### 2026-07-17｜2.0.0-dev

- 建立版本化 Migration、WAL、備份與完整性檢查，以及登入、角色、CSRF、登入限制、加密 Secret 和裝置 Bearer Token。
- 建立持久 Job、有界 Worker、暫停／續跑／取消／重試及重啟恢復。
- 新增本地指紋、品質特徵、縮圖快取、早期兩階段 Schema 分析、Batch 及費用紀錄。
- 加入繁體中文管理介面、錯誤中心、診斷、備份、渲染、裝置及能源歷史。
- 內建芫荽及霞鶩文楷 TC，提供預覽、切換、字型驗證與缺字阻擋。
- 建立 2bpp 原子發布、Manifest、SHA-256、ESP32 下載、Docker 三個服務及安全、整合和瀏覽器驗證。

## 後續版本與提交的寫法

- 每版同樣記錄「主要變更」、「可靠性與修正」、「部署與驗證」。列明標籤、發布日期、類型和來源提交。相關 PR 用於追溯使用情境，版間差異連結用於核對完整提交。
- 新提交用繁體中文說清楚變更對象與結果，例如「修正相框旋轉後的缺圖提示方向」。影響相容、部署、資料或計費的修改，在內文補上原因及實際驗證。
- 建立正式標籤前確認目標提交已進 `main` 且兩道必要 CI 通過。發布完成後核對 Git tag、GHCR digest、安裝包 metadata 及預期的穩定別名。

[v2.6.2]: https://github.com/steven87090799/InkTime/releases/tag/v2.6.2
[v2.6.2-rc.1]: https://github.com/steven87090799/InkTime/releases/tag/v2.6.2-rc.1
[v2.6.1]: https://github.com/steven87090799/InkTime/releases/tag/v2.6.1
[v2.6.1-rc.1]: https://github.com/steven87090799/InkTime/releases/tag/v2.6.1-rc.1
[v2.6.0]: https://github.com/steven87090799/InkTime/releases/tag/v2.6.0
[v2.5.0]: https://github.com/steven87090799/InkTime/releases/tag/v2.5.0
[v2.4.1]: https://github.com/steven87090799/InkTime/releases/tag/v2.4.1
[v2.4.0]: https://github.com/steven87090799/InkTime/releases/tag/v2.4.0
[v2.3.0]: https://github.com/steven87090799/InkTime/releases/tag/v2.3.0
[v2.2.0]: https://github.com/steven87090799/InkTime/releases/tag/v2.2.0
[v2.1.1]: https://github.com/steven87090799/InkTime/releases/tag/v2.1.1
[v2.1.0]: https://github.com/steven87090799/InkTime/tree/v2.1.0
[v2.0.0]: https://github.com/steven87090799/InkTime/releases/tag/v2.0.0
