# InkTime 錯誤碼

錯誤碼是穩定的程式介面；訊息可改善，但既有錯誤碼不得任意改名。管理介面、API、工作事件與結構化 Log 使用同一組代碼。

## 使用者畫面的顯示規則

管理畫面以「發生什麼事、影響、可以怎麼處理」為主，不再要求使用者查代碼表。
照片、工作項目、執行監控、AI 追蹤、批次分析、裝置、模型設定、錯誤中心及全站通知
共用 `inktime/app/web/error_messages.py` 的繁體中文說明；瀏覽器使用同一份目錄。
目錄由可快取的同源資源提供，透過 ETag 重新驗證，不在每個頁面重複嵌入整份文字。
原始識別碼與已遮蔽訊息保留在預設收合的「技術資料」，方便維運對照日誌。

- 管理 API 的失敗回應新增 `user_error`，包含 `title`、`detail`、`action`、`message`。
  原本的 `error_code`、`message` 或 `error.code` 不變；HTTP 狀態與 `Retry-After` 不變。
- 裝置通訊及健康檢查 API 不加入畫面欄位，維持原協定；管理頁仍可解釋裝置錯誤。
- 成功 API 回應、原始模型 JSON、Token／成本、重試規則與權限不被這個顯示層修改。
- 同一識別碼依具體回報補充原因，例如圖片適合度格式錯誤、截圖禁止上傳、模型金鑰失效、
  額度不足、頻率限制或沒有相容端點。不能僅由代碼判定的原因，會明確標示尚未分類。
- 已成功工作的舊錯誤只留作歷史；已恢復事件不再顯示成仍需處理的故障。
- 新增錯誤時須同步補上說明與下一步。`tests/unit/test_error_messages.py` 檢查編號型代碼、
  主要具名錯誤家族的覆蓋率、瀏覽器／伺服器一致性、遮蔽及介面相容性。

以下代碼表供維運查詢，不是使用者處理問題的先決條件。

| 錯誤碼 | 說明 | 建議處理 |
|---|---|---|
| `AUTH-001` | 登入失敗 | 確認帳號密碼；連續失敗後等待 15 分鐘 |
| `AUTH-002` | CSRF 驗證失敗 | 重新整理頁面後再操作；勿重送過期表單 |
| `AUTH-003` | 尚未登入或 Session 過期 | 重新登入 |
| `AUTH-004` | 角色權限不足 | 使用 administrator 或改由管理員操作 |
| `PATH-001` | 路徑超出允許範圍 | 檢查相片庫、輸出目錄與請求路徑 |
| `DB-001` | 資料庫連線失敗 | 檢查 Volume 權限、磁碟與 SQLite Lock |
| `DB-002` | Migration 失敗 | 停止服務，保留備份並查看 Migration 原始錯誤 |
| `MIGRATION-002` | 偵測到未完成 Migration | 禁止啟動 Worker；停止三服務並由訊息指定的 pre-migration 備份離線還原 |
| `MIGRATION-003` | 資料庫 Schema 高於程式版本 | 切回相容映像或升級程式；不可用舊程式降級寫入 |
| `MIGRATION-004` | Schema 已提交但 Migration 歷史收尾失敗 | 保持服務停止並由升級前備份回復；不可把此狀態誤當成已 rollback |
| `SCAN-001` | 無法讀取照片 | 檢查 NAS 掛載、檔案權限或檔案是否仍存在 |
| `SCAN-PATH-001` | 檔名或路徑格式不支援 | 掃描略過處理並保留檔案存在紀錄。可用一般檔名的副本重掃 |
| `SCAN-IO-002` | 完整走訪或批次資料庫寫入有重大錯誤 | 不執行 Missing reconciliation；修復掛載／磁碟後重掃 |
| `SCAN-MISSING-THRESHOLD` | 預計 Missing 超過安全比例 | 保留掃描結果且不更新照片；確認掛載與數量後由管理員人工確認 |
| `SCAN-MISSING-004` | 欲確認的 Missing 結果已有較新掃描 | 只確認同一照片庫最新一次等待確認的掃描，避免舊候選覆寫新狀態 |
| `THUMB-001` | 單張縮圖建立失敗 | 原照片與掃描繼續保留；修復圖片／權限後重試 |
| `IMG-001` | 圖片解碼失敗 | 檢查格式與檔案完整性 |
| `IMG-002` | 字型缺失、損壞、格式不合法或缺少短文案字元 | 到「渲染」選取內建繁中字型，或上傳涵蓋所需字元的 TTF／OTF／TTC |
| `VLM-001` | Provider API 逾時 | 檢查端點、調高逾時或等待重試 |
| `VLM-002` | Provider Rate Limit | 依 Retry-After 等待或降低並行數 |
| `VLM-003` | 模型回傳無效 JSON | 工作會進行一次修復；仍失敗則進錯誤佇列 |
| `VLM-004` | 模型輸出不符合 Schema | 檢查模型 JSON Schema 能力與允許類型 |
| `VLM-005` | Provider 熔斷 | 等候冷卻或確認故障轉移 Provider |
| `CONFIG_INVALID` | Provider／模型設定不符合契約，例如 OpenRouter 短模型 ID | 在 Provider 填入該端點完整模型 ID，再做分級測試 |
| `RETENTION-003` | Photo Analysis 清理 inventory 已改變 | 重新 dry-run 並檢查 digest；不沿用舊確認送出刪除 |
| `AI-TRACE-404` | 找不到指定 Trace | 核對 Trace ID、保留期與分析路徑；不推定模型未執行 |
| `BUDGET-001` | 工作預算超限 | 工作已暫停，不會再送出新請求 |
| `BUDGET-002` | 每日或每月預算超限 | 調整預算或等候下一週期 |
| `JOB-001` | 工作狀態轉換不合法 | 重新整理工作狀態後再操作 |
| `JOB-002` | Worker 租約逾時 | 系統會安全地回收項目並重試 |
| `RENDER-001` | 渲染失敗 | 檢查來源照片、字型、版型與輸出權限 |
| `RENDER-002` | 發布校驗失敗 | 不會更新 latest；舊版本仍可使用 |
| `RENDER-003` | 顯示 Profile 不支援 | 從 Web 選擇內建四色／GDEP 六色／GDEY 七色 Profile |
| `RENDER-004` | 抖動、色差或強度不合法 | 檢查 Web 渲染設定範圍 |
| `DEVICE-001` | 裝置驗證失敗 | 自動模式確認 Device Secret／credential version 與啟用狀態；Legacy 模式才確認 Bearer Token，必要時重新配對 |
| `DEVICE-002` | 發布檔案校驗失敗 | 裝置應保留舊畫面並回報失敗 |
| `DEVICE-CONFIG-PROFILE` | 設定版本倒退或面板 Profile 不相容 | 核對面板、韌體 compile flag 與 Web 裝置設定 |
| `DEVICE-QUEUE-SCHEMA`／`DEVICE-QUEUE-INTEGER`／`DEVICE-QUEUE-ITEM` | Queue Manifest schema、JSON 型別、Item 歸屬或 URL 不合法 | 核對 Server／Firmware 版本；不得放寬 strict parser |
| `DEVICE-QUEUE-DOWNLOAD`／`DEVICE-QUEUE-HASH` | Queue body、Content-Type／Length 或 SHA-256 不符 | 保留舊畫面，檢查 Release、代理與檔案完整性 |
| `DEVICE-QUEUE-ACK-KEY`／`DEVICE-QUEUE-ACK-RETRY` | 無法持久化 idempotency key，或 ACK timeout／5xx 等待重送 | 檢查 NVS 與網路；不得清除未獲 2xx 的 pending event |
| `DEVICE-QUEUE-STALE` | ACK 回 409，Queue version 已失效 | 重新取得 Manifest，不顯示或完成舊 Item |
| `DEVICE-QUEUE-AUTH` | Queue／ACK 回 401 或 403 | 自動模式由管理員啟用重新配對；Legacy 模式才更新相容 Token；不可匿名 fallback |
| `DEVICE-OFFLINE` | 裝置超過門檻未連線 | 檢查電源、Wi-Fi、對應 credential、刷新週期與 N100 可達性 |
| `NOTIFY-WEBHOOK` | Webhook 暫時或永久失敗 | 查看裝置頁嘗試次數、HTTP 狀態與端點 Log |
| `BACKUP-001` | 備份建立或驗證失敗 | 檢查空間、權限與資料庫完整性 |
| `BACKUP-002`／`BACKUP-003` | 備份格式或 SHA-256 損壞 | 不會覆蓋現有資料庫；改用另一份已驗證備份 |
| `RESTORE-001` | 仍有 InkTime 程序持有資料庫 | 停止 Web、Worker、Scheduler 後再執行離線還原 |
| `RESTORE-002`～`RESTORE-006` | 還原內容、Schema 或驗收失敗 | 工具會自動保持／回復原資料庫；保留安全副本並查看明確錯誤 |
| `PREFLIGHT-CONFIG-001` | LAN／HTTPS production transport、URL 或 runtime 設定不一致 | 依輸出的 `fix` 修正 `.env` 後重跑 preflight |
| `PREFLIGHT-PATH-001` | 正式資料／照片路徑為 placeholder、相對路徑、相同路徑或模擬照片 | 換成不同的實際絕對路徑 |
| `PREFLIGHT-MOUNT-001` | `/photos` 非唯讀、SQLite 不在 `/data`，或資料庫位於未允許的 network filesystem | 修正 Compose mount；SQLite 改放本機 POSIX filesystem |
| `PREFLIGHT-BUILD-001` | image tag／Git revision／build time 仍是 local、placeholder 或彼此不一致 | 用 clean exact Git SHA 執行 release image build |

API 錯誤回應至少包含 `error_code` 與繁體中文 `message`；內部例外堆疊只寫入受保護的記錄，不傳送給 viewer 或裝置。
