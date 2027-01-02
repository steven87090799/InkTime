# ESP32-S3 與電子墨水完整指南

從 NAS 到 ESP32 配對與顯示驗收，請先看[完整上線指南](../operations/PRODUCTION_DEPLOYMENT_GUIDE_ZH_TW.md)。

現行共用韌體為 2.8.11、Config Store v5（舊 v1–v4 可讀）；PhotoPainter Enhanced 為 16 slots/day；24-slot payload 讀取相容不代表實際能力。PhotoPainter KEY1 雙擊電源頁／Internal Flash 正式 frame 恢復與 1h→6h→24h 故障退避詳見[PhotoPainter 指南](WAVESHARE_PHOTOPAINTER_ZH_TW.md)。

### 原始碼與實機驗收

版本以 [共用 sketch 的 INKTIME_FIRMWARE_VERSION](../../esp32/ink-display-7C-photo/ink-display-7C-photo.ino) 為準。Config Store 封裝 v2 可讀 v1，payload 版本仍為 v5。歷史量測只適用於當時的 binary。

| 原始碼 | Profile | 此分支建置 | 此分支實機顯示、休眠與恢復 |
| --- | --- | --- | --- |
| 2.8.11 | GDEY／GDEP | 未執行 | 未驗收 |
| 2.8.11 | PhotoPainter／Enhanced | 未執行 | 未驗收 |


## 1. 正式支援範圍

| 組合 | 狀態 | 韌體選項 | InkTime 發布格式 |
|---|---|---|---|
| ESP32-S3＋GDEY073D46 7.3 吋 | 已支援；面板原廠標示 EOL | 預設編譯 | 七色 indexed4、192,000 bytes；亦相容四色 2bpp |
| ESP32-S3＋GDEP073E01 7.3 吋 Spectra 6 | 新採購建議；已加入 GxEPD2 編譯選項 | `INKTIME_PANEL_GDEP073E01=1` | 六色 indexed4、192,000 bytes；亦相容四色 2bpp |
| Waveshare ESP32-S3-PhotoPainter＋7.3 吋 E6 | 已記錄 Rev2.0 冷啟動／KEY1 局部實板結果；其餘逐項驗收 | `DEVICE_PROFILE=DEVICE_PROFILE_WAVESHARE_PHOTOPAINTER` | 既有 480×800 wire payload 轉面板原生 800×480 六色 4bpp |
| `esp32/ink-display-133C-photo` 13.3 吋 | 舊實驗韌體，不是正式安全路徑 | 不建議部署 | 舊 1200×1600 split 4bpp，與新版 Manifest 不相容 |

GDEY073D46 原廠資料為 800×480、7 色、3.3 V、50-pin FPC、SPI、15–35°C、全刷約 32 秒，且頁面已標示 EOL。[Good Display GDEY073D46](https://www.good-display.com/product/442.html)

未來新採購建議 GDEP073E01＋DESPI-C73 或原廠 ESP32E6-E01。GDEP073E01 為 800×480、6 色 Spectra 6、3.3 V、50-pin SPI、0–50°C、全刷約 15–22 秒；韌體已可選用 GxEPD2 的 `GxEPD2_730c_GDEP073E01` 類別。[Good Display GDEP073E01](https://www.good-display.com/product/533.html) [DESPI-C73 adapter](https://www.good-display.com/product/522.html) [GxEPD2 支援清單](https://github.com/ZinggJM/GxEPD2)

伺服器、Manifest schema v2 與目前韌體 2.8.11 已共同支援完整六／七色、Offline Queue ACK 與相同內容安全 skip；色盤、抖動、混合面板發布、設定 ACK 與離線通知詳見[裝置可靠性與六／七色渲染指南](DEVICE_COLOR_NOTIFICATION_GUIDE_ZH_TW.md)。目前韌體 2.8.11 的新自製裝置使用自動配對；既有 Legacy Token 與 PhotoPainter Stock 相容路徑仍分流保留，完整流程見[ESP32 自動配對與憑證生命週期](ESP32_AUTOMATIC_PAIRING_ZH_TW.md)。

Waveshare 整合的中央 Profile、SD／PMIC／RTC／SHTC3、安全 BUSY timeout、授權與
實機檢查與證據邊界見 [PhotoPainter 支援與實機驗收](WAVESHARE_PHOTOPAINTER_ZH_TW.md)。

## 2. 建議硬體清單

- ESP32-S3 開發板或模組，建議 8 MiB PSRAM、8 MiB 以上 Flash。
- GDEP073E01＋DESPI-C73（新採購），或既有 GDEY073D46 相容驅動板。
- 穩定 3.3 V 電源與共地；SPI data line 也必須是 3.3 V，不可直接接 5 V。
- USB 線、瞬時電流足夠的電源、短且固定良好的 SPI 線。
- 若使用電池：低靜態電流 regulator、電池保護、正確充電 IC；不要把裸 Li-ion 直接接 3.3 V rail。
- Factory reset 按鍵：GPIO38 對 GND，使用內部 pull-up。

ESP32-S3 官方資料列出的 Wi-Fi TX 峰值最高可到約 340 mA；SoC deep sleep 在特定 RTC domain 條件下約 7–8 µA，但模組 PSRAM、regulator、LED、USB bridge 與電子紙驅動板會增加整板耗電。不要把 7 µA 當成成品保證值。[ESP32-S3 datasheet](https://documentation.espressif.com/esp32-s3_datasheet_en.pdf)

工程建議是讓 3.3 V rail 對 Wi-Fi 峰值、面板 boost 與裕量都有空間；若自製電源，1 A 等級是保守起點，但最後必須以你的 ESP32 模組、adapter datasheet 與實測波形決定。大尺寸面板不可只靠訊號腳供電，也不要把裸 50-pin FPC 直接接 ESP32；必須使用對應 adapter／boost 與 waveform 電路。

## 3. 本專案 7.3 吋接線

以下 GPIO 來自 `ink-display-7C-photo.ino`，適用目前 PCB／線路；換開發板前先查 strapping、Flash／PSRAM 占用與原理圖。

| 電子紙訊號 | ESP32-S3 GPIO | 說明 |
|---|---:|---|
| BUSY | 14 | 面板忙碌輸出 |
| RST | 13 | 面板 reset |
| D/C | 12 | data／command |
| CS | 11 | SPI chip select |
| SCLK | 10 | SPI clock |
| DIN／SDI | 9 | SPI MOSI |
| GND | GND | 必須共地 |
| 3.3V | 3.3V supply | 依 adapter 規格供電 |
| Factory reset | GPIO38 → GND | 開機按住清除 NVS，進入 AP 配對 |

DESPI-C73 對 MCU 暴露 BUSY、RES、D/C、CS、SCK、SDI、GND、3.3V；FPC 方向接反可能損傷面板。斷電後再插拔 FPC，鎖緊 connector，再上電。

## 4. 編譯

以下為 Hosted CI 固定依賴與編譯設定的重現參考；一般開發不可在本機編譯，依[AGENTS.md](../../AGENTS.md)執行。操作 PhotoPainter 前必讀[Rev2.0 硬體交接](PHOTOPAINTER_REV2_TG28_HARDWARE_HANDOFF_ZH_TW.md)。

Arduino CLI：

```bash
arduino-cli core update-index
arduino-cli core install esp32:esp32@3.3.10
arduino-cli lib install GxEPD2@1.6.9 ArduinoJson@7.4.3

# The repository-owned 512 KiB NVS table is sketch-local.  Arduino-ESP32
# automatically selects `partitions.csv` from the sketch directory.  Arduino
# CLI still uses the board's default size guard unless the custom app size is
# supplied explicitly below.  The table keeps otadata/app0 at 0xE000/0x10000
# to match the pinned Arduino-ESP32 upload recipe and places NVS after app1.
cp esp32/ink-display-7C-photo/inktime_default_4M.csv \
  esp32/ink-display-7C-photo/partitions.csv

# 既有 GDEY073D46
arduino-cli compile \
  --fqbn 'esp32:esp32:esp32s3:FlashSize=4M' \
  --build-property 'upload.maximum_size=1441792' \
  esp32/ink-display-7C-photo

# 新 GDEP073E01
arduino-cli compile \
  --fqbn 'esp32:esp32:esp32s3:FlashSize=4M' \
  --build-property 'upload.maximum_size=1441792' \
  --build-property "compiler.cpp.extra_flags=-DINKTIME_PANEL_GDEP073E01=1" \
  esp32/ink-display-7C-photo

# Waveshare PhotoPainter（可信任 LAN，預設只允許 HTTPS）
cp esp32/ink-display-7C-photo/inktime_photopainter_3M_16MB.csv \
  esp32/ink-display-7C-photo/partitions.csv
arduino-cli compile \
  --fqbn 'esp32:esp32:esp32s3:FlashSize=16M,PSRAM=opi,CDCOnBoot=cdc' \
  --build-property 'upload.maximum_size=3145728' \
  --build-property 'compiler.cpp.extra_flags=-DINKTIME_ALLOW_INSECURE_DEVICE_HTTP=1 -DDEVICE_PROFILE=DEVICE_PROFILE_WAVESHARE_PHOTOPAINTER' \
  esp32/ink-display-7C-photo

rm -f esp32/ink-display-7C-photo/partitions.csv
```

Board 選 ESP32-S3，啟用 OPI PSRAM。正式版 `INKTIME_DEBUG_LOG=0`；短期硬體除錯才加入 `-DINKTIME_DEBUG_LOG=1`。序列 Log 不輸出 Device Secret、配對碼或 Legacy Token，但正式環境仍不應長期開啟。PhotoPainter 的 `CDCOnBoot=cdc` 會讓 Arduino `Serial` 指向 Type-C 原生 USB CDC／JTAG；既有未啟用 CDC 的板則仍指向 UART0。PhotoPainter 必須使用 16 MiB Flash／OPI PSRAM 與中央 `DEVICE_PROFILE`，完整命令見上方專用指南。

2026-07-30 以 Arduino CLI 1.5.1、ESP32 core 3.3.10、GxEPD2 1.6.9、ArduinoJson 7.4.3 實際編譯 2.5.0：secure GDEY 使用 1,228,261 bytes，LAN GDEY 1,228,545 bytes，LAN GDEP 1,228,645 bytes，均為預設 1,310,720-byte app partition 的 93%；LAN PhotoPainter 使用 1,177,311 bytes（其 3 MiB app partition 的 37%）。GDEY／GDEP 全域變數約 96.6 KiB，PhotoPainter 約 49.2 KiB。這只表示當時版本可編譯，不是目前 2.8.7 的大小或實體燒錄、Heap、PSRAM、BUSY 或功耗證據；新增 OTA、TLS certificate 或大型 Web UI 前仍須重新檢查 partition 與實板餘裕。

2026-08-10 exact Hosted CI 以 ESP32 core 3.3.10 編譯當時分支時，GDEY release image 為 1,319,629 bytes、default debug image 為 1,382,925 bytes；因此 repository-owned 4 MiB table 已將雙 OTA app slot 擴為 1,441,792 bytes（0x160000），debug image 約使用 96%，保留 58,867 bytes headroom。這是 compile/partition evidence，不是實體燒錄、Heap、PSRAM、BUSY 或功耗證據。

新硬體首次驗收可先用原廠 sample／GxEPD2 Example 驗證「面板型號＋adapter＋供電＋引腳」能完整刷新，再燒 InkTime 韌體。不同面板 driver class 不可混用。已完成 A/B 的 PhotoPainter 不重做官方恢復；先讀交接並保留 full-flash 備份，app-only 必須寫入 `0x10000`。

## 5. 首次 AP 配網與自動加入

新自製 ESP32 不再要求使用者複製或手動輸入 Device Token。流程如下：

1. 既有 PCB 首次開機或按住 GPIO38 再上電（PhotoPainter 改依 GPIO4 recovery 流程，GPIO38 是 SD CS），裝置建立 `InkTime-XXXXXX` AP；5 分鐘未儲存會睡眠。
2. AP 密碼為每個 AP session 重新產生的 8 位隨機數字，不由 SSID 尾碼推導；裝置畫面、
   SoftAP 與 Portal 顯示的是同一值，不使用共用密碼。
3. 連到 AP，瀏覽 `192.168.4.1`，只填 Wi-Fi SSID／密碼與 InkTime Server（例如
   `192.168.1.20:8765`）；韌體會自動補上 `http://`，不要填 Token。HTTPS 與 Root CA
   留在進階設定。
4. 儲存後裝置連 Wi-Fi 並自動加入內網網站，不需要抄碼或網站核准。公開網址只需管理員在網站按一下核准，同樣不需配對碼。
5. 裝置自動完成 request／claim，把連線憑證先寫入 A/B NVS，再以 Bearer Secret／version confirm。只有 confirm 成功才建立並啟用正式裝置，之後開始受保護的 Manifest／Queue／Status 流程。
6. 裝置重啟或下一次喚醒時不需要登入或 Session；使用 Device Secret 加上 credential version 直接呼叫裝置 API，完成下載、驗證、刷新後 deep sleep。

Wi-Fi、伺服器 URL 與裝置識別是尚未連網前的 bootstrap，無法從 InkTime Web 遠端設定。面板 Profile、時區、每日 HH:MM、0°／180°旋轉與啟停仍在 InkTime「裝置」頁管理；下一次取得 Manifest 時自動套用並寫入 NVS，再以設定版本 ACK 證明已生效。

Device Secret 只在 claim 成功回應中交給裝置，短效 envelope 允許同一 pairing retry 取回相同值；confirm 後 server 只保存雜湊。完整值不進 URL、HTML、序列 Log、Activity 或照片。管理員撤銷或啟用重新配對後，舊 Secret 立即失效，裝置必須重新完成註冊；內網自動完成，公開網址按一下核准。既有 Legacy 裝置仍可依相容路徑使用 Bearer Token；PhotoPainter Stock 模式維持 `/dataUP`，不參與自動配對。

## 6. 網路協定

1. 優先 `GET /api/device/v1/queue/manifest`；只有 404 或 Queue 空白才回退 `GET /api/device/v1/releases/latest`。自動配對裝置帶 `Authorization: Bearer <device-secret>` 與 `X-InkTime-Credential-Version`；Legacy 裝置維持 Bearer Token 相容格式。
2. Queue Manifest 僅接受 bounded top-level JSON object、真正 JSON integer、Item 綁定的同源相對 URL；拒絕 absolute／cross-origin／traversal／NUL／backslash。
3. 驗證 Manifest schema、`pixel_format=2bpp`／`indexed4`、Profile、`width=480`、`height=800`。
4. 套用 `device_config` schema v2 的設定版本、面板 Profile、IANA 時區換算後的 UTC offset、`HH:MM` 與 rotation。支援新版排程的韌體以 `?refresh_epoch=1` 要求舊連線模式的 `next_refresh_epoch`，再按該時間喚醒。遇到切回標準時間造成兩次更新相隔超過一天，韌體保留 24 小時睡眠上限，第一次喚醒後再等到目標時間。
5. 四色檔必須剛好 96,000 bytes、六／七色必須 192,000 bytes；Content-Type、Content-Length、實際長度與 SHA-256 都須相符。
6. Queue 事件先持久化 NVS，再送 canonical `POST /api/device/v1/queue/ack`；timeout／5xx／restart 重用同一 idempotency key，2xx 才清除，409 重新取得 Manifest。
7. 只有已驗證的 SHA、Release、render profile、rotation、board profile 與先前成功狀態完全相同才 skip；forced refresh 或 NVS 損壞不可 skip。
8. 完整成功才刷新面板；全部失敗保留舊畫面並回報 `DISPLAY_FAILED`。
9. `POST /api/device/v1/status` 回報 firmware、transport、Queue、面板／渲染 Profile、release、設定 ACK、RSSI、free heap／PSRAM、wake reason、`display_skipped` 與錯誤碼。

Web 裝置頁會顯示最後狀態、下載成功／失敗、韌體、訊號、Heap、PSRAM 與最近事件；Docker INFO Log 只記每日狀態，檔案下載細節在 DEBUG 才出現。

## 7. 低功耗行為

- 開機 CPU 設為 80 MHz；Wi-Fi TX power 降低並啟用 Wi-Fi sleep。
- 只有下載與刷新期間保持清醒；之後關閉 Wi-Fi／Bluetooth、釋放 96,000／192,000-byte 壓縮索引。
- 既有面板依 driver 執行 `hibernate()`；PhotoPainter 嚴格依原廠流程完成 `POWER_OFF`
  與 BUSY 後進入 ESP32 timer deep sleep，不另加原廠未使用的 GPIO pulldown／hold。
- NTP 失敗時最多睡 24 小時，不進入高頻重試迴圈。
- AP 配對 5 分鐘逾時後睡眠，避免未配置裝置永久開 AP。
- 電子紙為 bistable，斷電仍保留畫面；不要為「維持畫面」保持 ESP32 清醒。

能源頁只顯示裝置自動回報的診斷資料，不要求使用者量測整板電流，也不以未校正的
電流／電壓推算續航或阻擋刷新。較少的排程刷新通常會減少喚醒與網路工作時間。

## 8. 電子紙注意事項

- GDEY073D46 正常操作溫度只有 15–35°C；GDEP073E01 為 0–50°C。超出範圍不要硬刷，低溫 waveform、刷新時間與顏色都可能異常。
- 全彩電子紙刷新慢是正常現象；BUSY 期間不可斷電、reset 或重送 frame。
- 不支援把同一張 480×800 payload 直接拿去 13.3 吋；尺寸、pixel format、driver、split layout 都不同。
- 面板脆弱，避免彎折、點壓、扭曲與 FPC 拉扯；不要撕除非原廠指示可移除的保護層。
- 電子紙可能有 ghosting／色偏；本韌體採 full refresh，不把 GxEPD2 partial window API 當成 GDEY 可用的快速局刷。
- 強烈建議用 SHA-256 驗證與「成功才刷新」；不要為省幾秒移除。
- 完整六／七色 Queue 流程需 server、裝置 Profile 與目前 2.8.11 韌體契約配對；舊韌體升級期間使用 `safe_4c`。
- 歷史編譯占用率不可當成目前餘裕；每次變更依相同 source／Profile 的 Hosted compile artifact 核對 partition 與記憶體。

## 9. 常見錯誤

| Web／Docker 錯誤 | 原因 | 處理 |
|---|---|---|
| `DEVICE-CONFIG` | URL 或 Device Secret／Legacy Token 未設定 | 重新進 AP 配網或依模式重新配對 |
| `DEVICE-MANIFEST-HTTP` | 401／404／網路／代理 | 查配對狀態／credential version、是否已發布、N100 IP 與防火牆 |
| `DEVICE-MANIFEST` | schema／pixel format 不相容 | Server 與 firmware 版本配對 |
| `DEVICE-DISPLAY-MISMATCH` | 不是 480×800／無檔案 | 重新發布正確 profile |
| `DEVICE-CONFIG-PROFILE` | 設定版本倒退或面板 Profile 與韌體不符 | 核對面板型號、編譯 flag、裝置頁 Profile |
| `DEVICE-MEMORY` | PSRAM 未啟用或不足 | Arduino 啟用 PSRAM、檢查板型／供電 |
| `DEVICE-DOWNLOAD` | 長度或 SHA-256 失敗 | 查 RSSI、代理快取、N100 Log |
| `DEVICE-QUEUE-SCHEMA`／`INTEGER`／`ITEM` | Queue JSON、型別、歸屬或 URL 不合法 | 核對 Server／Firmware 版本，不得放寬驗證 |
| `DEVICE-QUEUE-DOWNLOAD`／`HASH` | Queue body、Content-Type／Length 或 SHA 不符 | 保留舊畫面；檢查 Release 與代理 |
| `DEVICE-QUEUE-ACK-RETRY` | ACK timeout 或 5xx，NVS 仍保留 pending event | 保持網路可達；下次 wake 會以同一 Key 重送 |
| `DEVICE-QUEUE-STALE` | ACK 409，Queue version 已更新 | 下次重新讀取 Manifest；不可把舊 Item 當成功 |
| `DEVICE-QUEUE-AUTH` | ACK 401／403 | 自動模式啟用重新配對或 Legacy 模式更新 Token；不可匿名 fallback |
| 畫面不刷新 | BUSY／接線／供電／driver class 錯 | 先跑原廠 sample，量 3.3 V，核對面板型號 |
| 顏色錯誤 | 面板類別或 palette 不符 | 核對 GDEY／GDEP compile flag，不混用 13.3 driver |

## 10. 公網安全邊界

PhotoPainter 明確啟用 LAN build 後可用 literal RFC1918 IP 的 HTTP 連接家用 Mac／NAS；公開 IP 與 hostname HTTP
會拒絕。HTTPS 可使用 compile-time CA，或在 Portal「進階設定」貼入 Root CA。跨網路請用
有可驗證 CA 的 HTTPS、VPN／IoT VLAN；不要使用 `setInsecure()`，也不要重新啟用 URL key
舊 API。
