# PhotoPainter 交付恢復與安全停機

現行韌體為 2.8.11，局部實板與安全電源依據見[Rev2.0 TG28 交接](PHOTOPAINTER_REV2_TG28_HARDWARE_HANDOFF_ZH_TW.md)。恢復前先辨識實體板、保存完整 flash 本機備份；app-only 寫 `0x10000`，不清除 NVS、不改 GPIO0／5／21。現行 KEY1 電源頁會驗證 Internal Flash 正式 frame 後恢復最後成功照片，無有效 frame 才回正常網路刷新。

[版本依據與實機驗收表](ESP32_GUIDE_ZH_TW.md#原始碼與實機驗收)

本文件只描述可恢復的軟體與資料邊界。它不授權自動刷機、不授權合併 PR，也不把沒有實機觀測的結果標成完成。

## 上線前停機條件

出現以下任一情況時，先停止該裝置的 Stock upload 或 Enhanced day preparation：

- Release Manifest 找不到唯一 `.bin`、大小不符或 SHA-256 不符。
- Stock Host 不是裸 IP／主機名，或 DNS 解析出 public、reserved、loopback 或 mixed 位址。
- Stock 回應未知、timeout、redirect 或非 2xx。不要直接重送同一個 `/dataUP`。
- Enhanced schedule 的 Slot 數量、順序、時區、config version 或 Queue Item identity 不一致。
- Device 回報 `DISPLAY_FAILED`、BUSY timeout、Flash/PSRAM/SD/RTC failure，或顯示結果尚未由實機確認。

## Server 端恢復

1. 在 Web Review Workbench 先確認照片與 Release，不直接從原始路徑手工拷貝檔案。
2. 檢查裝置的 `delivery_mode`、`stock_endpoint_host`、`schedule_times`、`prefetch_lead_minutes` 與 config version。
3. Enhanced 模式只重新建立尚未顯示的 target date；讓單一 transaction 重新產生一組 Slot／Release／Queue Item，不手動插入半套資料。
4. 若 queue version 已改變，讓裝置重新取得 Manifest；不要用舊 version 強行 ACK。只有符合 offline delayed-terminal 規則的 terminal event 才可使用例外。
5. Stock upload 若曾進入「回應未知」，保留人工確認狀態；server 不以 timeout 推定成功，也不做盲目 retry。

若 `GET /api/device/v1/offline-schedule` 的今日資料尚未完成，伺服器回傳 `404`、`schedule_not_ready`、`retry_after_epoch` 與 `next_slot_epoch`。今日第一個 prepare point 尚未到時重試今日；第一個 prepare point 已到但今日仍有 Slot 時，`retry_after_epoch` 必須早於 `next_slot_epoch`；今日所有 Slot 已過才可回明日 prepare point。韌體同時驗證 retry > now、retry < next slot、next slot > now、最大 horizon；缺少、過期、跨 Slot 或格式不合法時使用持久化 bounded retry：15 分鐘、30 分鐘，之後最多 60 分鐘，且不跨過下一個 Slot。成功下載／切換 active schedule 或正式 Slot 顯示會清除 retry state；無 active schedule 或已過期也使用同一策略，不會盲睡 24 小時。

## 裝置端恢復

- `legacy_online` 與 `stock_compat` 維持既有 firmware bring-up；Stock 相容不要求刷入 Enhanced firmware。
- Enhanced local-only wake 只讀已驗證的本地正式 Frame；沒有完整 SHA-256 或 cache/header/CRC 不符時保留舊畫面並進入下一個 exact epoch sleep，不回退成無限制網路重試。
- Enhanced 的 `local_next` 是 cache-only 人工預覽；NVS 保存 `preview_schedule_id` 與 `preview_slot_index`，每按一次前進、到最後 wrap，schedule id 改變時 reset。它不連 Wi-Fi、不消費未來 Slot，也不寫 terminal ACK／ACK journal；全部候選 SHA 相同時不重刷並只留下 bounded diagnostics。正式排程 timer wake 不受 cursor 影響，並以實際 wake event epoch 回報 `DISPLAY_COMPLETED` 或 `DISPLAY_FAILED`。相同 SHA 可略過物理刷新，但不能略過正式 ACK。
- 長按 GPIO4 才可請求 network refresh；短按是本地下一個動作。GPIO0 保留 BOOT，GPIO5 保留原廠 PWR 用途，不能拿來改作一般 output。
- Cache 使用 bounded header、full SHA-256（新格式）與 CRC；`.tmp` → `.bak` → formal file 的原子替換失敗時，刪除不完整檔案並保留可恢復版本。

## 觀測與驗證邊界

伺服器事件可證明的是授權、轉換、HTTP status、Queue 狀態與資料庫原子性；它不能證明 Stock 面板已刷新。Enhanced 韌體會自動回報 firmware、PMIC／SD／RTC 狀態、刷新時間與錯誤碼，使用者可從 Web 判讀，不需要以外接儀器量測電流或電壓。真實畫面結果仍只能由實際顯示確認，不能由 CI 推定。

## 跨日恢復順序

1. 只以 `target=current` 或 `target=next` 取得排程；`target=next` 的 404 必須保留 `target_date`、`retry_after_epoch` 與第一個可服務 `next_slot_epoch`，重試不能跳到 generic `now+15m` 而越過明日第一 Slot。
2. 明日檔案先進 `/inktime/schedule/staged_next.json`。它包含 future schedule、button、rotation、prefetch lead 與 config snapshot，但在午夜前不改 active schedule 或 NVS config。
3. 午夜以可靠 RTC 先做 staged-next revalidation，再執行原子 promote；若 staged 不存在，current schedule 仍可在 target start 後用 due-formal-slot 規則進行 network recovery。lead 大於 0 不得把已到 00:00 的正式 Slot 誤判成只有 prefetch。
4. `local_next` 顯示成功只代表本地預覽，不清除 persisted retry；只有 formal display、正式下載或成功 promote 才能清除相應 retry。若第一個 Slot 距離不到一秒，伺服器以整數 epoch 略過該 Slot，選下一個仍可服務的 future Slot。
