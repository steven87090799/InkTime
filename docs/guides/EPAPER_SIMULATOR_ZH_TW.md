# 電子紙模擬器與模型接入指南

## 虛擬墨水屏接收端

`/virtual-display` 是獨立、唯讀的裝置接收頁。它不提供照片上傳、內容編輯或發布操作，而是每 5 秒接收目前 Profile 的正式 Manifest，再下載 Manifest 指定的 `.bin`。接收端會驗證檔案大小與 SHA-256，依 `2bpp`／`indexed4` 和 Manifest 色盤解碼成 480×800 畫面，並顯示輪詢次數、Release 數、資料量、延遲、色彩分布、實際抖動算法與 Debug 紀錄。同一個 Release 有多張照片時，可用「上一張／下一張」或鍵盤左右方向鍵立即切換；輪詢不會跳回第 1 張，新 Release 才會從第 1 張開始。

本機快速流程：

1. 把照片放入專案的 `simulation_photos/`（Docker 容器內固定為 `/photos`）。
2. 到「維護」按「掃描並送到虛擬墨水屏」，再按「開啟本次虛擬畫面」。這只做本機處理，不更新正式發布、回復記錄或實體相框。含文案的顯示模式仍需要既有的 v6 安全與方向資格；缺少時會明示這次沒有產生畫面，不會顯示舊圖。若只想試色盤，不需修改全站設定，可使用下方的 `/simulator`。
3. 本次連結只讀這筆工作產生的畫面；測試畫面最多保留 24 小時、16 筆。沒有工作識別碼的 `/virtual-display` 仍是獨立的正式發布唯讀檢視。

測試畫面使用與 ESP32 正式發布相同的 Manifest／BIN 編碼。瀏覽器驗證不等於實體相框驗收。

## 先不接模型也能測什麼

登入 InkTime 後開啟「模擬器」或 `/simulator`，可直接上傳 JPG、PNG、WebP，或載入內建測試圖。模擬器會：

1. 上傳原始輸入，由背景工作使用正式渲染設定組圖。
2. 可手動輸入短文案，完全不等待模型產生內容。
3. 呼叫本機 `/api/v1/rendering/simulate`，套用正式發布共用的 Profile、OKLab 色差與抖動演算法。
4. 工作完成後下載純面板色 PNG，可比較裁切、留白、色偏、顆粒與文字可讀性。

六色 GDEP 可選「Good Display 原廠相容」重現廠商固定色盤轉換，或選「照片平滑」先消除局部色塊與雜點，再套用相同固定色盤 Floyd–Steinberg。前者適合建立原廠基準，後者適合人像與 JPG 壓縮照片；兩者都應再以同一張照片做實體面板 A/B。

模擬器不呼叫 Provider。上傳原始輸入後建立背景工作，以 Job／結果網址取得預覽；不再保證同步回傳影像。輸入以 lease 保留，待工作終態及保留規則允許才回收，不能宣稱請求完成即刪除。上傳上限與像素限制見[共用圖片 contract](../architecture/IMAGE_FORMAT_CONTRACT_ZH_TW.md)。正式相框發布另須 v6 安全與方向確認；photo_only 本機預覽不等於正式資格。Caption 是至多20字的一句完整文句，沒有固定下限。

CSS 電子紙外框、紙張紋理與刷新動畫只協助觀察；下載的 PNG 不含這些裝飾。真正寫入面板的色彩與資料量則使用 `inktime/app/domain/rendering/palette.py` 的相同編碼器。

## 接入模型時不需要改模擬器

模型的責任是「理解與選擇照片」，電子紙渲染器的責任是「把已決定的照片轉成面板格式」。兩條流程最後在 RenderService 會合：

```mermaid
flowchart LR
    MANUAL["模擬器上傳／手動文案"] --> PALETTE["480×800 色盤與抖動"] --> PREVIEW["瀏覽器 PNG 預覽"]
    LIBRARY["掃描照片庫"] --> MODEL["視覺模型分析"] --> RESULT["分數／分類／短文案"] --> PICK["門檻與綜合分選片"] --> RENDER["RenderService"] --> PALETTE
```

### 從 Web UI 啟用模型

1. 到「模型」新增 Provider：填名稱、完整 Base URL、API Key、優先順序與限制，儲存後先執行連線測試。
2. 到「設定」把「分析執行模式」設為 `automatic_ai`，設定預算；Provider 專屬模型優先，留白才沿用 `model.analysis_model`。
3. 到「評分」以單張測試台確認模型能回傳符合 Schema 的繁體中文描述、回憶／視覺兩項分數、內容分類與必要方向欄位與 `side_caption`。
4. 到「維護」掃描照片資料夾；掃描只做本地 EXIF、雜湊與影像特徵，不會自行開始付費分析。
5. 到「工作」先用 10～100 張建立 `single` 工作。每張照片最多一次圖片模型請求；Worker 會依設定呼叫 Provider，並將分析與用量寫入 SQLite。
6. 到「照片」檢查實際分數與文案；到「成本」確認 Token 與費用。
7. 到「渲染」檢查智慧裁切、E6 六色適合度與版型後發布。預設先選過去年度同月同日的照片，不足才依設定取鄰近日或綜合排名；E6 分數也可加入排序，最後產生裝置可下載的版本。

若只想離線測流程，可在「工作」選擇 `local` 策略。它不呼叫模型，但只使用本地固定公式，不能產生與視覺模型同等的語意描述；排版與色盤仍可先在模擬器完成除錯。

## 要接新的模型供應商時看哪些程式

| 目的 | 主要位置 |
|---|---|
| 新增 OpenAI 相容端點 | Web「模型」頁；通常不必改程式 |
| 改 Provider HTTP／Schema 行為 | `inktime/app/providers/openai_compatible.py` |
| 改路由、優先順序、限流與熔斷 | `inktime/app/providers/router.py`、`inktime/app/services/providers.py` |
| 改模型輸出欄位與驗證 | `inktime/app/domain/analysis/schema.py` |
| 改單次分析與預算流程 | `inktime/app/services/analysis.py`、`inktime/app/services/budgets.py` |
| 改背景工作的模型選擇 | `inktime/app/workers/runner.py` |
| 改最終電子紙排版與選片 | `inktime/app/services/rendering.py` |
| 改色盤、抖動或二進位格式 | `inktime/app/domain/rendering/palette.py` |

Provider 必須至少提供 OpenAI 相容的 Chat Completions 回應：`choices[].message.content` 放分析 JSON，`usage` 提供 Token 數。正常照片分析以一次 Vision 回應進行本機 JSON 抽取與嚴格 Schema v5 驗證，失敗不追加模型 JSON 修復。模擬器本身可使用本機分析／已發布內容，不需要模型請求。詳細規格見 [模型與 API Provider 指南](API_PROVIDER_GUIDE_ZH_TW.md)及 [Token 成本指南](../reference/TOKEN_COST_GUIDE_ZH_TW.md)。
