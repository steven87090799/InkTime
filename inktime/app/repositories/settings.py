from __future__ import annotations

from inktime.app.domain.photos.formats import MAX_FILE_BYTES, MAX_SOURCE_PIXELS, MAX_SOURCE_EDGE

from contextlib import nullcontext
from datetime import datetime, timezone
import base64
import builtins
from hashlib import sha256
import json
import math
import re
import time
from threading import RLock
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cryptography.fernet import Fernet, InvalidToken

from inktime import __version__
from inktime.app.db import Database
from inktime.app.core.security import register_secret
from inktime.app.domain.analysis.scoring import (
    DEFAULT_SCORING_RULES,
)
from inktime.app.domain.analysis.schema import (
    DEFAULT_SIDE_CAPTION_MAX_CHARS,
    SIDE_CAPTION_MAX_CHARS,
    SIDE_CAPTION_MIN_CHARS,
    normalize_caption_controls,
)


SETTING_DEFINITIONS: dict[str, dict[str, Any]] = {
    "general.timezone": {
        "category": "一般設定",
        "default": "Asia/Taipei",
        "type": "string",
        "description": "歷史今日與排程使用的時區",
        "risk": "錯誤時區會造成跨日選片偏移",
        "restart": False,
    },
    "observability.debug_enabled": {
        "category": "系統監控與除錯",
        "default": False,
        "type": "boolean",
        "description": "Debug 事件記錄；到期自動關閉",
        "risk": "只用於短期診斷，避免增加 SQLite 寫入",
        "restart": False,
    },
    "observability.debug_level": {
        "category": "系統監控與除錯",
        "default": "normal",
        "type": "string",
        "description": "Debug 詳細程度",
        "risk": "detailed 只限短期使用",
        "choices": ["normal", "detailed"],
        "restart": False,
    },
    "observability.debug_components": {
        "category": "系統監控與除錯",
        "default": "",
        "type": "string",
        "description": "Debug 元件，每行一項；留空為全部",
        "risk": "不記錄密鑰、Token、未遮蔽路徑或 GPS",
        "multiline": True,
        "rows": 4,
        "max_length": 2000,
        "restart": False,
    },
    "observability.debug_auto_disable_minutes": {
        "category": "系統監控與除錯",
        "default": 60,
        "type": "integer",
        "description": "Debug 自動關閉分鐘數",
        "risk": "到期後僅保留 WARNING 以上與重要工作狀態",
        "min": 1,
        "max": 1440,
        "restart": False,
    },
    "observability.activity_retention_days": {
        "category": "系統監控與除錯",
        "default": 14,
        "type": "integer",
        "description": "WARNING 以上與重要事件至少保留 7 天",
        "risk": "DEBUG 採較短保留，避免資料庫膨脹",
        "min": 7,
        "max": 365,
        "restart": False,
    },
    "observability.debug_retention_hours": {
        "category": "系統監控與除錯",
        "default": 24,
        "type": "integer",
        "description": "DEBUG 事件保留小時",
        "risk": "短期診斷完成後自動清理",
        "min": 1,
        "max": 168,
        "restart": False,
    },
    "observability.activity_max_rows": {
        "category": "系統監控與除錯",
        "default": 50000,
        "type": "integer",
        "description": "Activity 最大列數",
        "risk": "超過時優先清理最舊 DEBUG/INFO",
        "min": 1000,
        "max": 500000,
        "restart": False,
    },
    "observability.activity_poll_seconds": {
        "category": "系統監控與除錯",
        "default": 5,
        "type": "integer",
        "description": "監控頁有界輪詢秒數",
        "risk": "最小 3 秒以避免 NAS 待機寫入或 CPU 壓力",
        "min": 3,
        "max": 60,
        "restart": False,
    },
    "observability.stuck_job_minutes": {
        "category": "系統監控與除錯",
        "default": 5,
        "type": "integer",
        "description": "工作 heartbeat 過期告警門檻",
        "risk": "過低可能誤判長時間模型請求",
        "min": 1,
        "max": 120,
        "restart": False,
    },
    "observability.ai_trace_enabled": {
        "category": "系統監控與除錯",
        "default": True,
        "type": "boolean",
        "description": "保存已遮蔽且有界的 AI 實際請求與回應追蹤",
        "risk": "停用後不影響模型、帳務、快取、重試或分析結果",
        "restart": False,
    },
    "analysis.strategy": {
        "category": "分析設定",
        "default": "single",
        "type": "string",
        "description": "新工作的預設分析策略；每張照片最多一次圖片模型請求",
        "risk": "模型請求仍受本機預篩選、預算與每日上限約束",
        "choices": ["local", "single"],
        "restart": False,
    },
    "analysis.side_caption_min_chars": {
        "category": "照片描述與相框文案",
        "default": SIDE_CAPTION_MIN_CHARS,
        "type": "integer",
        "description": "相框一句話最少字元數",
        "risk": "必須與上限保持 min ≤ max",
        "min": SIDE_CAPTION_MIN_CHARS,
        "max": SIDE_CAPTION_MAX_CHARS,
        "restart": False,
    },
    "analysis.side_caption_max_chars": {
        "category": "照片描述與相框文案",
        "default": DEFAULT_SIDE_CAPTION_MAX_CHARS,
        "type": "integer",
        "description": "相框一句話最多字元數",
        "risk": "必須與最少字數保持 min ≤ max",
        "min": SIDE_CAPTION_MIN_CHARS,
        "max": SIDE_CAPTION_MAX_CHARS,
        "restart": False,
    },
    "analysis.side_caption_custom_rules": {
        "category": "照片描述與相框文案",
        "default": "",
        "type": "string",
        "description": "額外的電子紙短文案規則；非空時才傳給模型",
        "risk": "不可要求模型猜測人物關係、地點或事件",
        "multiline": True,
        "rows": 6,
        "max_length": 1000,
        "restart": False,
    },
    "analysis.execution_mode": {
        "category": "分析執行模式",
        "default": "seasonal_ai",
        "type": "string",
        "description": "分析執行模式；本機選片不會讀取 Provider 或產生模型費用",
        "risk": "自動 AI 或歷年同期按需模式會依 Provider 設定執行付費模型工作",
        "choices": ["disabled", "local_only", "local_with_manual_ai", "automatic_ai", "seasonal_ai"],
        "choice_labels": {
            "disabled": "完全停用（不建立任何照片分析流程；既有結果仍保留）",
            "local_only": "僅使用本機選片（只做本機特徵與品質判斷；不使用 Provider、不產生模型費用）",
            "local_with_manual_ai": "本機選片＋手動 AI（平時只做本機分析；只有手動送入 AI 時才呼叫模型）",
            "automatic_ai": "自動 AI 分析（排程與新工作可自動使用已啟用的 Provider；可能產生 Token 與費用）",
            "seasonal_ai": "歷年同期按日期分批",
        },
        "restart": False,
    },
    "analysis.ai_mode": {
        "category": "AI 模式",
        "default": "on_demand",
        "type": "string",
        "description": "預設僅分析本機候選分最高的前 N 張；關閉時絕不呼叫模型",
        "risk": "完整照片庫必須在工作建立時確認，並依年份或資料夾分批處理",
        "choices": ["off", "top_candidates", "eligible", "full_library", "on_demand"],
        "choice_labels": {
            "off": "關閉 AI",
            "top_candidates": "只分析前 N 張候選",
            "eligible": "分析所有 eligible",
            "full_library": "分析完整照片庫",
            "on_demand": "按需分析",
        },
        "restart": False,
    },
    "display.weekly_schedule_enabled": {"category": "隔日圖片準備", "default": True, "type": "boolean", "description": "依目標日期區分平日與週末離線顯示時段", "restart": False},
    "display.weekday_times": {"category": "隔日圖片準備", "default": '08:00,18:00,20:00,22:00', "type": "string", "description": "週一至週五顯示時刻，使用逗號分隔 HH:MM", "restart": False},
    "display.weekend_times": {"category": "隔日圖片準備", "default": '08:00,10:00,12:00,14:00,16:00,18:00,20:00,22:00', "type": "string", "description": "週六日顯示時刻；國定假日未另套行事曆", "restart": False},
    "analysis.prepare_ahead_days": {"category": "隔日圖片準備", "default": 1, "type": "integer", "description": "按日期分批分析的目標提前天數", "restart": False, "min": 1, "max": 1},
    "analysis.require_delivery_ack": {"category": "隔日圖片準備", "default": True, "type": "boolean", "description": "八點後確認當日首張已下載校驗或已顯示，再開始隔日分析", "restart": False},
    "analysis.seasonal_window_days": {
        "category": "分析執行模式",
        "default": 5,
        "type": "integer",
        "description": "歷年同期按需模式：顯示日期前後幾天的照片需要補齊模型資料",
        "risk": "範圍越大，首次分析的照片與費用越多；已有結果不會因模型升級重送",
        "min": 0,
        "max": 31,
        "restart": False,
    },
    "analysis.ai_top_n": {
        "category": "AI 模式",
        "default": 50,
        "type": "integer",
        "description": "僅前 N 張候選模式的上限；歷年同期按日期分批不受此值限制",
        "risk": "提高數值會增加 Token 與成本；不會影響已快取結果",
        "min": 1,
        "max": 10000,
        "restart": False,
    },
    "analysis.ai_daily_photo_limit": {
        "category": "AI 模式",
        "default": 0,
        "type": "integer",
        "description": "0 表示不限制張數；每日可實際送往 AI 的不同照片上限，快取命中不計入",
        "risk": "達到上限時會退回本機選片，隔日可續跑",
        "min": 0,
        "max": 100000,
        "restart": False,
    },
    "analysis.ai_monthly_photo_limit": {
        "category": "AI 模式",
        "default": 0,
        "type": "integer",
        "description": "0 表示不限制張數；每月可實際送往 AI 的不同照片上限",
        "risk": "達到上限時會退回本機選片，需調整後才會再送出",
        "min": 0,
        "max": 1000000,
        "restart": False,
    },
    "analysis.stage_two_threshold": {
        "category": "分析設定",
        "default": 65,
        "type": "number",
        "description": "舊版兩階段工作的讀取相容欄位；新工作不再使用",
        "risk": "僅保留歷史設定，不會增加新照片的圖片模型請求",
        "min": 0,
        "max": 100,
        "restart": False,
    },
    "analysis.high_image_max_side": {
        "category": "分析設定",
        "default": 1024,
        "type": "integer",
        "description": "高品質 Vision 輸入最長邊",
        "risk": "1600 會增加成本與延遲",
        "choices": [1024, 1600],
        "restart": False,
    },
    "analysis.image_max_side": {
        "category": "分析設定",
        "default": 1024,
        "type": "integer",
        "description": "單次完整 Vision 分析輸入圖片最長邊",
        "risk": "1600 會增加成本、記憶體與延遲",
        "choices": [1024, 1600],
        "restart": False,
    },
    'analysis.exclude_sexualized_content': {'category': '舊版 AI 內容排除', 'default': True, 'type': 'boolean', 'description': 'v4/v5 排除偏色情／性感照片；v6 固定排除', 'label': '舊版色情化內容排除', 'risk': '只影響舊版分析；v6 安全排除不可關閉，明確命中也不可人工恢復。', 'restart': False},
    'analysis.exclude_explicit_nudity': {'category': '舊版 AI 內容排除', 'default': True, 'type': 'boolean', 'description': 'v4/v5 排除成人裸露照片；v6 固定排除', 'label': '舊版裸露內容排除', 'risk': '只影響舊版分析；v6 安全排除不可關閉，明確命中也不可人工恢復。', 'restart': False},
    'analysis.exclude_female_glamour_portraits': {'category': '舊版 AI 內容排除', 'default': True, 'type': 'boolean', 'description': 'v4/v5 排除女性寫真；v6 固定排除', 'label': '舊版女性寫真排除', 'risk': '只影響舊版分析；v6 同時辨識不限性別的商業模特照。', 'restart': False},
    'analysis.content_filter_min_confidence': {'category': '舊版 AI 內容排除', 'default': 0.85, 'type': 'number', 'description': 'v4/v5 內容排除信心門檻', 'label': '舊版內容信心門檻', 'risk': '只影響舊版分析；v6 直接採模型是／否判斷，信心值僅供查閱。', 'restart': False, 'min': 0, 'max': 1},
    'analysis.female_glamour_min_confidence': {'category': '舊版 AI 內容排除', 'default': 0.9, 'type': 'number', 'description': 'v4/v5 女性寫真信心門檻', 'label': '舊版寫真信心門檻', 'risk': '只影響舊版分析；v6 直接採模型是／否判斷，信心值僅供查閱。', 'restart': False, 'min': 0, 'max': 1},
    "analysis.prefilter_enabled": {
        "category": "本機預篩選",
        "default": True,
        "type": "boolean",
        "description": "呼叫模型前先用本機特徵排除截圖與明顯低品質照片",
        "risk": "最愛略過可調規則，明確截圖即使手動要求也不會送入模型；排除結果保留在照片分析紀錄且不會刪除原檔",
        "restart": False,
    },
    "analysis.prefilter_screenshots": {
        "category": "本機預篩選",
        "default": True,
        "type": "boolean",
        "description": "調整疑似截圖的多重訊號篩選，明確截圖規則無法停用",
        "risk": "裁切成手機螢幕尺寸的相機照片可能被判定為截圖；可降低敏感度或停用",
        "restart": False,
    },
    "analysis.prefilter_low_quality": {
        "category": "本機預篩選",
        "default": True,
        "type": "boolean",
        "description": "短邊不足 240 px 可直接排除。嚴重模糊或極端曝光須合併低對比判斷，文件需佐證",
        "risk": "本機規則只能判斷技術缺陷，不能可靠理解構圖、人物或回憶價值",
        "restart": False,
    },
    "analysis.prefilter_sensitivity": {
        "category": "本機預篩選",
        "default": "conservative",
        "type": "string",
        "description": "預篩選敏感度：conservative 保守、balanced 平衡、aggressive 積極",
        "risk": "越積極可節省更多 Token，但誤排除夜景、極簡構圖或舊照片的機率越高",
        "choices": ["conservative", "balanced", "aggressive"],
        "restart": False,
    },
    "analysis.e6_prefilter_enabled": {
        "category": "本機預篩選",
        "default": True,
        "type": "boolean",
        "description": "舊版設定；E6 保留作為顯示參考，不參與 AI 排名或排除",
        "risk": "保留供既有設定與歷史版本查閱；目前不影響自動選片",
        "restart": False,
    },
    "analysis.e6_min_score": {
        "category": "本機預篩選",
        "default": 25,
        "type": "number",
        "description": "舊版門檻；目前不依 E6 分數自動排除照片",
        "risk": "保留供既有設定與歷史版本查閱；目前不影響自動選片",
        "min": 0,
        "max": 100,
        "restart": False,
    },
    "analysis.scoring_rules": {
        "category": "照片評分規則",
        "default": DEFAULT_SCORING_RULES,
        "type": "string",
        "description": "模型判斷哪些照片應取得較高或較低分的規則",
        "risk": "修改後會影響新分析結果；既有照片分數不會自動重算",
        "restart": False,
        "multiline": True,
        "rows": 26,
        "min_length": 1,
        "max_length": 12000,
        "full_width": True,
        "control_center": True,
    },
    "analysis.concurrency": {
        "category": "分析設定",
        "default": 1,
        "type": "integer",
        "description": "Worker 最大並行數",
        "risk": "Intel N100 建議 1；過高可能觸發 Rate Limit 或造成圖片解碼記憶體尖峰",
        "min": 1,
        "max": 8,
        "restart": False,
    },
    "worker.queue_multiplier": {
        "category": "效能與待機",
        "default": 1,
        "type": "integer",
        "description": "每個並行槽預先排入記憶體的工作數",
        "risk": "數值越高吞吐可能略增，但同時保留更多圖片與 Future",
        "min": 1,
        "max": 4,
        "restart": False,
    },
    "worker.poll_seconds": {
        "category": "效能與待機",
        "default": 15,
        "type": "number",
        "description": "沒有工作時 Worker 的自適應檢查基準秒數（15→30→60，上限 60）",
        "risk": "數值越小反應越快，但會增加待機喚醒與 SQLite 讀取；沒有跨程序 wake signal 時不可超過 60 秒",
        "min": 1,
        "max": 60,
        "restart": False,
    },
    "worker.progress_items": {
        "category": "效能與待機",
        "default": 50,
        "type": "integer",
        "description": "每完成多少項目輸出一次彙總進度 Log",
        "risk": "設為太小會產生大量 Docker Log；不會逐張輸出",
        "min": 5,
        "max": 10000,
        "restart": False,
    },
    "worker.progress_seconds": {
        "category": "效能與待機",
        "default": 300,
        "type": "integer",
        "description": "工作進行時兩次彙總進度 Log 的最長秒數",
        "risk": "設為太小會增加 Log 量",
        "min": 30,
        "max": 3600,
        "restart": False,
    },
    "scanner.disk_batch_size": {
        "category": "效能與待機",
        "default": 1000,
        "type": "integer",
        "description": "照片掃描每批從磁碟送入比對的路徑數",
        "risk": "N100／16 GB 建議 1,000；提高會增加單批記憶體，降低會增加 SQL 次數",
        "min": 100,
        "max": 10000,
        "restart": False,
    },
    "scanner.write_batch_size": {
        "category": "效能與待機",
        "default": 200,
        "type": "integer",
        "description": "Scanner 單一 SQLite 批次交易的照片數",
        "risk": "建議 200；提高會延長單次 writer 鎖時間",
        "min": 100,
        "max": 2000,
        "restart": False,
    },
    "scanner.max_file_bytes": {
        "category": "效能與待機",
        "default": MAX_FILE_BYTES,
        "type": "integer",
        "description": "Scanner 接受的單張檔案最大位元組數",
        "risk": "過大檔案會增加記憶體風險",
        "min": 1048576,
        "max": MAX_FILE_BYTES,
        "restart": False,
    },
    "scanner.max_pixels": {
        "category": "效能與待機",
        "default": MAX_SOURCE_PIXELS,
        "type": "integer",
        "description": "Scanner 接受的單張像素上限",
        "risk": "提高會增加解壓縮炸彈風險",
        "min": 1000000,
        "max": MAX_SOURCE_PIXELS,
        "restart": False,
    },
    "scanner.max_edge_px": {
        "category": "效能與待機",
        "default": MAX_SOURCE_EDGE,
        "type": "integer",
        "description": "Scanner 接受的單張影像邊長上限",
        "risk": "提高會增加記憶體風險",
        "min": 1000,
        "max": MAX_SOURCE_EDGE,
        "restart": False,
    },
    "scanner.thumbnail_capacity_check_interval": {
        "category": "效能與待機",
        "default": 500,
        "type": "integer",
        "description": "建立縮圖後檢查容量的間隔",
        "risk": "過低會增加檔案系統讀取",
        "min": 50,
        "max": 10000,
        "restart": False,
    },
    "thumbnail_cache.max_bytes": {
        "category": "效能與待機",
        "default": 5368709120,
        "type": "integer",
        "description": "縮圖快取容量上限",
        "risk": "超過上限只清理縮圖",
        "min": 104857600,
        "max": 107374182400,
        "restart": False,
    },
    "thumbnail_cache.retention_days": {
        "category": "效能與待機",
        "default": 30,
        "type": "integer",
        "description": "縮圖快取保留天數",
        "risk": "較短會增加重新生成頻率",
        "min": 1,
        "max": 3650,
        "restart": False,
    },
    "scanner.missing_threshold_percent": {
        "category": "效能與待機",
        "default": 10,
        "type": "number",
        "description": "單次完整掃描可自動標記 Missing 的最大照片比例（%）",
        "risk": "超過此比例會停止更新並要求管理員確認；不建議高於 10%",
        "min": 0,
        "max": 100,
        "restart": False,
    },
    "scheduler.poll_seconds": {
        "category": "效能與待機",
        "default": 60,
        "type": "integer",
        "description": "Scheduler 檢查備份與逾期租約的秒數",
        "risk": "數值越小會增加待機喚醒；不建議低於 30 秒",
        "min": 30,
        "max": 3600,
        "restart": False,
    },
    "offline.server_prefetch_margin_minutes": {
        "category": "效能與待機",
        "default": 15,
        "type": "integer",
        "description": "離線排程在裝置 Prefetch 前預留的伺服器準備緩衝（分鐘）",
        "risk": "過短可能來不及完成渲染；過長會增加暫存內容保留時間",
        "min": 0,
        "max": 60,
        "restart": False,
    },
    "offline.future_schedule_prepare_hour_local": {
        "category": "效能與待機",
        "default": 8,
        "type": "integer",
        "description": "裝置本地時間到達此時後，Scheduler 預先準備下一個本地日排程",
        "risk": "過晚可能縮短渲染緩衝；過早會增加未來 Slot 暫存時間",
        "min": 0,
        "max": 23,
        "restart": False,
    },
    "analysis.max_retries": {
        "category": "分析設定",
        "default": 3,
        "type": "integer",
        "description": "單一項目最大嘗試次數",
        "risk": "重試會增加成本",
        "min": 0,
        "max": 10,
        "restart": False,
    },
    "model.low_model": {
        "category": "模型設定",
        "default": "gpt-4o-mini",
        "type": "string",
        "description": "第一階段低成本模型",
        "risk": "模型必須支援圖片與 JSON Schema",
        "restart": False,
    },
    "model.analysis_model": {
        "category": "模型設定",
        "default": "gpt-4o",
        "type": "string",
        "description": "新單次照片分析使用的 Vision 模型",
        "risk": "模型必須支援圖片與 JSON Schema；價格與上下文限制由管理員確認",
        "restart": False,
    },
    "model.repair_model": {
        "category": "模型設定",
        "default": "gpt-4o-mini",
        "type": "string",
        "description": "只接收文字的 JSON 修復模型；不會收到圖片",
        "risk": "修復模型不可取代主 Vision 分析，也不可重新上傳照片",
        "restart": False,
    },
    "model.high_model": {
        "category": "模型設定",
        "default": "gpt-4o",
        "type": "string",
        "description": "舊版高品質模型的讀取相容欄位；新工作由 model.analysis_model 取代",
        "risk": "僅保留歷史工作相容性，不會啟用第二次圖片請求",
        "restart": False,
    },
    "batch.model": {
        "category": "Batch 分析",
        "default": "gpt-5.6-luna",
        "type": "string",
        "description": "OpenAI Batch 完整照片分析模型",
        "risk": "模型必須在已啟用且支援 Batch 的 Provider 上可用",
        "restart": False,
    },
    "batch.reasoning_effort": {
        "category": "Batch 分析",
        "default": "none",
        "type": "string",
        "description": "官方 OpenAI GPT-5.6 Luna 的推理強度",
        "risk": "提高推理強度會增加成本與延遲；相容 Provider 不會收到此欄位",
        "choices": ["none", "low", "medium", "high", "xhigh", "max"],
        "restart": False,
    },
    "batch.max_items_per_shard": {
        "category": "Batch 分析",
        "default": 500,
        "type": "integer",
        "description": "單一本機 JSONL 分片最多請求數",
        "risk": "較大值會增加 NAS 記憶體與磁碟壓力",
        "min": 1,
        "max": 50000,
        "restart": False,
    },
    "batch.max_jsonl_bytes": {
        "category": "Batch 分析",
        "default": 157286400,
        "type": "integer",
        "description": "單一本機 JSONL 分片最多 bytes（預設 150 MiB）",
        "risk": "不可超過 OpenAI 200 MB 硬限制",
        "min": 1048576,
        "max": 209715200,
        "restart": False,
    },
    "batch.poll_seconds": {
        "category": "Batch 分析",
        "default": 300,
        "type": "integer",
        "description": "Batch 遠端狀態輪詢間隔秒數",
        "risk": "過小會增加 API 請求；過大會延遲匯入",
        "min": 60,
        "max": 3600,
        "restart": False,
    },
    "batch.output_expires_after_seconds": {
        "category": "Batch 分析",
        "default": 86400,
        "type": "integer",
        "description": "請求遠端結果檔保留秒數",
        "risk": "必須足夠讓 Worker 完成匯入",
        "min": 3600,
        "max": 2592000,
        "restart": False,
    },
    "batch.local_retention_days": {
        "category": "Batch 分析",
        "default": 0,
        "type": "integer",
        "description": "本機 Batch 輸入／輸出 JSONL 保留天數；0 表示永久保存",
        "risk": "建議保留 0 以保存模型與帳務證據；永久保存需預留 NAS 空間並備份 /data",
        "min": 0,
        "max": 3650,
        "restart": False,
    },
    "budget.daily_warning": {
        "category": "成本設定",
        "default": 5.0,
        "type": "number",
        "description": "每日成本警告值（美元）",
        "risk": "只警告，不會停止",
        "min": 0,
        "max": 100000,
        "restart": False,
    },
    "budget.daily_stop": {
        "category": "成本設定",
        "default": 10.0,
        "type": "number",
        "description": "每日成本停止值（美元）",
        "risk": "達到後新模型請求會暫停",
        "min": 0,
        "max": 100000,
        "restart": False,
    },
    "budget.monthly_warning": {
        "category": "成本設定",
        "default": 50.0,
        "type": "number",
        "description": "每月成本警告值（美元）",
        "risk": "只警告，不會停止",
        "min": 0,
        "max": 1000000,
        "restart": False,
    },
    "budget.monthly_stop": {
        "category": "成本設定",
        "default": 100.0,
        "type": "number",
        "description": "每月成本停止值（美元）",
        "risk": "達到後新模型請求會暫停",
        "min": 0,
        "max": 1000000,
        "restart": False,
    },
    "budget.job_default": {
        "category": "成本設定",
        "default": 10.0,
        "type": "number",
        "description": "單一工作的預設預算",
        "risk": "工作達到後自動暫停",
        "min": 0,
        "max": 100000,
        "restart": False,
    },
    "budget.photo_max": {
        "category": "成本設定",
        "default": 0.25,
        "type": "number",
        "description": "單張照片成本上限",
        "risk": "過低可能使高品質分析無法執行",
        "min": 0,
        "max": 1000,
        "restart": False,
    },
    "budget.unknown_request_reserve": {
        "category": "成本設定",
        "default": 0.25,
        "type": "number",
        "description": "每筆尚未完成成本定價的請求預留金額（美元）",
        "risk": "只對有可計費證據的 unknown 請求計入；同照片或同工作仍會阻擋重試",
        "min": 0.01,
        "max": 100,
        "restart": False,
    },
    "budget.max_tokens": {
        "category": "成本設定",
        "default": 8000,
        "type": "integer",
        "description": "單次請求最大 Token 估算上限",
        "risk": "需與 Provider 模型能力相容",
        "min": 256,
        "max": 1000000,
        "restart": False,
    },
    "budget.full_analysis_max_tokens": {
        "category": "成本設定",
        "default": 512,
        "type": "integer",
        "description": "完整 Vision 回應 Token 上限；預設 512，截斷不自動重送",
        "risk": "過高會增加成本；實際值仍受 budget.max_tokens 夾制",
        "min": 256,
        "max": 1200,
        "restart": False,
    },
    "budget.caption_variants_max_tokens": {
        "category": "成本設定",
        "default": 1200,
        "type": "integer",
        "description": "Schema v4 相框短句輸出上限",
        "risk": "固定只產生一個 side_caption，實際值仍受 budget.max_tokens 夾制",
        "min": 256,
        "max": 1200,
        "restart": False,
    },
    "budget.repair_max_tokens": {
        "category": "成本設定",
        "default": 1200,
        "type": "integer",
        "description": "文字 JSON 修復請求的硬上限",
        "risk": "修復不可重新上傳圖片；實際值仍受 budget.max_tokens 夾制",
        "min": 256,
        "max": 1200,
        "restart": False,
    },
    "render.memory_threshold": {
        "category": "渲染設定",
        "default": 70,
        "type": "number",
        "description": "舊版設定；AI-first 直接依完整模型選片分排序",
        "risk": "保留供既有設定與歷史版本查閱；目前不影響自動選片",
        "min": 0,
        "max": 100,
        "restart": False,
    },
    "render.seasonal_priority_min_score": {
        "category": "渲染設定",
        "default": 60,
        "type": "number",
        "description": "歷年同期選片的日期優先門檻；未達分數者排在同一使用次數的合格同期照片之後",
        "risk": "不改模型原分數；安全排除仍優先。低分照片排在使用次數相同的合格照片之後",
        "min": 0,
        "max": 100,
        "restart": False,
    },
    "render.content_mode": {
        "category": "渲染設定",
        "default": "photo_caption",
        "type": "string",
        "description": "相框顯示內容；與背景模型分析模式分開設定",
        "risk": "照片版先使用通過本機檢查的照片，不等待模型；已判定排除的照片仍不顯示。背景分析依原設定執行，拍攝日期另由日期開關控制。",
        "choices": ["photo_only", "photo_caption"],
        "choice_labels": {
            "photo_only": "照片版（不顯示一句話，不等待模型）",
            "photo_caption": "照片＋一句話（使用模型分析結果）",
        },
        "restart": False,
    },
    "render.caption_wrap_enabled": {
        "category": "照片描述與相框文案",
        "default": False,
        "type": "boolean",
        "description": "相框文案依實際字型像素寬度換行；預設關閉並維持既有單行截斷",
        "risk": "啟用後最多兩行，必要時縮小字型；完整原文不會被修改",
        "restart": False,
    },
    "render.caption_max_lines": {
        "category": "照片描述與相框文案",
        "default": 2,
        "type": "integer",
        "description": "相框文案開啟換行時的最大行數",
        "risk": "Footer 空間不足時仍會縮小或截斷",
        "min": 1,
        "max": 2,
        "restart": False,
    },
    "render.caption_min_font_size": {
        "category": "照片描述與相框文案",
        "default": 17,
        "type": "integer",
        "description": "相框文案開啟換行時可縮小到的最小字型大小",
        "risk": "字型過小會影響電子紙可讀性",
        "min": 10,
        "max": 24,
        "restart": False,
    },
    "render.quantity": {
        "category": "渲染設定",
        "default": 5,
        "type": "integer",
        "description": "每次發布畫面數",
        "risk": "增加數量會增加裝置下載量；雙照片拼版每個畫面會使用兩張候選照片",
        "min": 1,
        "max": 50,
        "restart": False,
    },
    "render.selection_mode": {
        "category": "渲染設定",
        "default": "history_today",
        "type": "string",
        "description": "自動發布的選片方式；history_today 先選歷年同月同日",
        "risk": "照片缺少拍攝日期時只能依回退規則補足",
        "choices": ["history_today", "top_ranked"],
        "restart": False,
    },
    "render.repeat_high_score": {"category": "渲染設定", "default": 75, "type": "number", "min": 0, "max": 100, "description": "高分照片可再次入選的加權門檻；仍保留已顯示與近期顯示懲罰", "restart": False},
    "render.seasonal_outside_fallback": {"category": "渲染設定", "default": True, "type": "boolean", "description": "同期範圍沒有合格照片時，使用範圍外已分析的高分照片並記錄補圖標示", "restart": False},
    "render.history_today_window_days": {
        "category": "渲染設定",
        "default": 5,
        "type": "integer",
        "description": "歷年同日不足時，可向前後尋找的日數",
        "risk": "設為 0 只接受完全相同月日",
        "min": 0,
        "max": 31,
        "restart": False,
    },
    "render.history_today_fallback": {
        "category": "渲染設定",
        "default": "nearby_then_ranked",
        "type": "string",
        "description": "歷年同日數量不足時的補圖規則",
        "risk": "none 可能產生沒有照片可發布的工作",
        "choices": ["nearby_then_ranked", "nearby_only", "ranked", "none"],
        "restart": False,
    },
    "render.local_candidate_limit": {
        "category": "渲染設定",
        "default": 200,
        "type": "integer",
        "description": "本機選片每次最多由 SQLite 取出的候選數",
        "risk": "提高數值會增加本機排序與配對成本，不會呼叫模型",
        "min": 20,
        "max": 1000,
        "restart": False,
    },
    "render.e6_weight": {
        "category": "渲染設定",
        "default": 20,
        "type": "number",
        "description": "舊版設定；AI-first 排名不再混合 E6 分數",
        "risk": "保留供既有設定與歷史版本查閱；目前不影響自動選片",
        "min": 0,
        "max": 60,
        "restart": False,
    },
    "render.layout": {
        "category": "渲染設定",
        "default": "auto_photo",
        "type": "string",
        "description": "正式發布使用的相框版型",
        "risk": "雙照片均保留各自一句話與日期區；日曆與天氣版型會縮小照片顯示區域",
        "choices": [
            "full",
            "auto_photo",
            "postcard",
            "photo_info",
            "photo_pair",
            "photo_pair_caption",
            "adaptive_memory",
            "calendar",
            "weather_sensor",
        ],
        "choice_labels": {
            "full": "單張照片",
            "auto_photo": "自動照片（橫單直雙；雙圖左側短句）",
            "postcard": "明信片",
            "photo_info": "單張照片＋資訊",
            "photo_pair": "雙照片拼版・一句話與日期",
            "photo_pair_caption": "雙照片・各自一句話與日期",
            "adaptive_memory": "智慧自適應回憶（建議）",
            "calendar": "月曆相框（直向）",
            "weather_sensor": "天氣與室內溫溼度（直向）",
        },
        "restart": False,
    },
    "render.frame_orientation": {
        "category": "渲染設定",
        "default": "landscape",
        "type": "string",
        "description": "相框實際擺放方向",
        "risk": "月曆與天氣版型固定使用直向；其他版型會依此重新排版",
        "choices": ["portrait", "landscape"],
        "choice_labels": {"portrait": "直向", "landscape": "橫向"},
        "restart": False,
    },
    "render.fit_mode": {
        "category": "渲染設定",
        "default": "cover",
        "type": "string",
        "description": "照片縮放方式",
        "risk": "填滿照片區不裁切但可能微變形；完整顯示會保留留白；填滿裁切可能裁掉照片邊緣",
        "choices": ["stretch_fill", "contain", "cover"],
        "choice_labels": {
            "stretch_fill": "填滿照片區（不裁切，可微變形）",
            "contain": "完整顯示",
            "cover": "填滿並裁切",
        },
        "restart": False,
    },
    "render.show_capture_date": {
        "category": "渲染設定",
        "default": True,
        "type": "boolean",
        "description": "在支援文字的版型顯示照片拍攝日期",
        "risk": "照片 EXIF 日期錯誤時會顯示錯誤日期，可在照片詳情人工修正",
        "restart": False,
    },
    "render.weather_enabled": {
        "category": "相框天氣與感測",
        "default": False,
        "type": "boolean",
        "description": "天氣版型從 Open-Meteo 取得所在地目前天氣與今日高低溫",
        "risk": "需要 Worker 可連外；失敗時仍會發布，但畫面標示天氣暫時無法取得",
        "restart": False,
    },
    "render.weather_latitude": {
        "category": "相框天氣與感測",
        "default": 25.033,
        "type": "number",
        "description": "天氣位置緯度（預設臺北市中心，啟用前請修改）",
        "risk": "位置不正確會取得錯誤天氣",
        "min": -90,
        "max": 90,
        "restart": False,
    },
    "render.weather_longitude": {
        "category": "相框天氣與感測",
        "default": 121.5654,
        "type": "number",
        "description": "天氣位置經度（預設臺北市中心，啟用前請修改）",
        "risk": "位置不正確會取得錯誤天氣",
        "min": -180,
        "max": 180,
        "restart": False,
    },
    "render.weather_location_name": {
        "category": "相框天氣與感測",
        "default": "所在地",
        "type": "string",
        "description": "天氣版型顯示的地點名稱",
        "risk": "只影響畫面標示，不會自動修改經緯度",
        "restart": False,
    },
    "render.sensor_device_id": {
        "category": "相框天氣與感測",
        "default": "",
        "type": "string",
        "description": "室內溫溼度使用的裝置 ID；留空時採用最近回報的裝置",
        "risk": "多台裝置時建議指定，避免顯示另一個房間的感測值",
        "restart": False,
    },
    "render.font_path": {
        "category": "渲染設定",
        "default": "builtin:iansui",
        "type": "string",
        "description": "繁體中文字型；可選內建手寫／文青風格或管理員上傳字型",
        "risk": "正式渲染會逐段檢查字元，缺字時禁止發布且不使用預設字型替代",
        "restart": False,
    },
    "location.auto_enrich": {"category": "地區資料", "default": True, "type": "boolean", "description": "掃描與分析時自動補齊地區並快取；臺灣使用離線行政區界線，其他地區保留粗略城市", "restart": False},
    "render.show_location": {
        "category": "渲染設定",
        "default": True,
        "type": "boolean",
        "description": "頁尾顯示 GPS 對應的行政區與辨識地標。無 GPS 仍可顯示地標，關閉後兩者均隱藏",
        "risk": "優先使用行政區；無區界資料時顯示粗略城市。無 GPS 時仍可能顯示高信心地標",
        "restart": False,
    },
    "render.location_max_distance_km": {
        "category": "渲染設定",
        "default": 80,
        "type": "number",
        "description": "GPS 距離最近城市在此公里數內才顯示地名",
        "risk": "數值過大可能顯示不夠準確的鄰近城市",
        "min": 1,
        "max": 500,
        "restart": False,
    },
    "render.profile": {
        "category": "渲染設定",
        "default": "gdep073e01_6c",
        "type": "string",
        "description": "正式發布使用的電子紙面板色彩 Profile",
        "risk": "必須與裝置頁設定的面板型號一致；不一致時韌體會拒絕更新",
        "choices": ["safe_4c", "gdep073e01_6c", "gdey073d46_7c"],
        "restart": False,
    },
    "render.dither": {
        "category": "渲染設定",
        "default": "natural_d",
        "type": "string",
        "description": "電子紙色彩模式；預設 D 自然膚色，飽和度微降 5%，並輕微修正白平衡與亮部",
        "risk": "D、C 與原廠相容固定使用標準強度；D 亮部保白可能減少細微明暗，可切回原版或 C",
        "choices": [
            "none",
            "floyd_steinberg",
            "gooddisplay",
            "warm_vivid_c",
            "natural_d",
            "photo_smooth",
            "atkinson",
            "bayer4",
            "bayer8",
            "nearest",
            "bayer_ordered",
            "serpentine_floyd_steinberg",
        ],
        "choice_labels": {
            "none": "不抖動",
            "floyd_steinberg": "Floyd–Steinberg（InkTime）",
            "gooddisplay": "原版（Good Display 原廠相容）",
            "warm_vivid_c": "C 微暖增豔",
            "natural_d": "D 自然膚色（預設）",
            "photo_smooth": "照片平滑（減少色塊／雜點）",
            "atkinson": "Atkinson（較柔和）",
            "bayer4": "Bayer 4×4（規律顆粒）",
            "bayer8": "Bayer 8×8（細緻顆粒）",
            "nearest": "最近色（新 Renderer）",
            "bayer_ordered": "Bayer Ordered（新 Renderer）",
            "serpentine_floyd_steinberg": "蛇形 Floyd–Steinberg（新 Renderer）",
        },
        "restart": False,
    },
    "render.auto_photo_smooth_enabled": {
        "category": "渲染設定",
        "default": False,
        "type": "boolean",
        "description": "高暗部風險照片自動使用 photo_smooth",
        "risk": "需待 Spectra 6 實機校正",
        "restart": False,
    },
    "render.dither_strength": {
        "category": "渲染設定",
        "default": 1.0,
        "type": "number",
        "description": "抖動誤差或閾值強度；0 為關閉、1 為標準；原廠相容與照片平滑固定為 1",
        "risk": "過高會增加顆粒與色點；Good Display 原廠相容與照片平滑不使用此值",
        "min": 0,
        "max": 2,
        "restart": False,
    },
    "render.color_distance": {
        "category": "渲染設定",
        "default": "oklab",
        "type": "string",
        "description": "一般算法的色盤映射距離；OKLab 較符合人眼感知，RGB 較接近舊版",
        "risk": "照片平滑與原廠相容固定使用 RGB；其他模式切換後色彩分布會不同",
        "choices": ["oklab", "rgb"],
        "restart": False,
    },
    "render.custom_photo_presets": {
        "category": "渲染設定",
        "default": "{}",
        "type": "string",
        "description": "六色照片 Renderer 的自訂 Preset（由 A/B 預覽頁管理）",
        "risk": "內建 Preset 不會被覆寫；修改內建值時會另存自訂副本",
        "max_length": 50000,
        "restart": False,
    },
    "device.legacy_api_enabled": {
        "category": "裝置設定",
        "default": False,
        "type": "boolean",
        "description": "舊版 URL 金鑰下載模式",
        "risk": "不安全；Token 可能進入 URL 與 Log",
        "restart": True,
    },
    "device.default_timezone": {
        "category": "裝置設定",
        "default": "Asia/Taipei",
        "type": "string",
        "description": "新增 ESP32 裝置時套用的 IANA 時區",
        "risk": "錯誤時區會使每日喚醒時間偏移",
        "restart": False,
    },
    "device.default_schedule": {
        "category": "裝置設定",
        "default": "08:00",
        "type": "string",
        "description": "新增 ESP32 裝置時套用的每日刷新時間（HH:MM）",
        "risk": "刷新時電子紙與 Wi-Fi 會短暫提高耗電",
        "pattern": "time_hhmm",
        "restart": False,
    },
    "device.default_rotation": {
        "category": "裝置設定",
        "default": 0,
        "type": "integer",
        "description": "新增 7.3 吋裝置時套用的畫面方向",
        "risk": "目前正式韌體只支援 0° 與 180°",
        "choices": [0, 180],
        "restart": False,
    },
    "device.default_panel_profile": {
        "category": "裝置設定",
        "default": "gdep073e01_6c",
        "type": "string",
        "description": "新增 ESP32 裝置時套用的面板 Profile",
        "risk": "請依實際面板型號選擇；選錯會由韌體安全拒絕",
        "choices": ["safe_4c", "gdep073e01_6c", "gdey073d46_7c"],
        "restart": False,
    },
    "notification.device_offline_enabled": {
        "category": "裝置通知",
        "default": True,
        "type": "boolean",
        "description": "裝置超過門檻未連線時建立站內通知",
        "risk": "若裝置刷新週期長於離線門檻會誤報",
        "restart": False,
    },
    "notification.device_offline_hours": {
        "category": "裝置通知",
        "default": 30,
        "type": "number",
        "description": "距離最後連線多久後判定離線（小時）",
        "risk": "每日喚醒裝置建議至少 26–30 小時",
        "min": 1,
        "max": 720,
        "restart": False,
    },
    "notification.device_recovery_enabled": {
        "category": "裝置通知",
        "default": True,
        "type": "boolean",
        "description": "曾離線的裝置重新回報後建立恢復通知",
        "risk": "停用後仍會清除離線狀態，但不建立恢復訊息",
        "restart": False,
    },
    "notification.device_offline_repeat_enabled": {
        "category": "裝置通知",
        "default": False,
        "type": "boolean",
        "description": "離線期間是否依冷卻時間重複提醒",
        "risk": "啟用可能增加外部 Webhook 通知量",
        "restart": False,
    },
    "notification.device_offline_cooldown_hours": {
        "category": "裝置通知",
        "default": 24,
        "type": "number",
        "description": "同一裝置重複離線提醒的最短間隔（小時）",
        "risk": "過短會造成通知轟炸",
        "min": 1,
        "max": 720,
        "restart": False,
    },
    "notification.scan_seconds": {
        "category": "裝置通知",
        "default": 300,
        "type": "integer",
        "description": "Scheduler 掃描裝置離線與恢復狀態的秒數",
        "risk": "過短會增加待機 SQLite 讀取",
        "min": 60,
        "max": 3600,
        "restart": False,
    },
    "notification.webhook_enabled": {
        "category": "裝置通知",
        "default": False,
        "type": "boolean",
        "description": "將新通知以 JSON POST 到外部 Webhook",
        "risk": "Webhook 端點會收到裝置名稱與狀態；Token 另以加密欄位保存",
        "restart": False,
    },
    "notification.webhook_url": {
        "category": "裝置通知",
        "default": "",
        "type": "string",
        "description": "接收通知的完整 https:// URL",
        "risk": "只允許 DNS-pinned HTTPS；內部位址需明確 Allowlist",
        "pattern": "optional_https_url",
        "max_length": 2048,
        "restart": False,
    },
    "notification.webhook_timeout_seconds": {
        "category": "裝置通知",
        "default": 10,
        "type": "integer",
        "description": "Webhook 單次連線與回應逾時秒數",
        "risk": "過長會延後 Scheduler 的其他低頻工作",
        "min": 2,
        "max": 30,
        "restart": False,
    },
    "system.log_level": {
        "category": "Log 與診斷",
        "default": "INFO",
        "type": "string",
        "description": "應用程式最低 Log 層級；建議正式環境使用 INFO 或 WARNING",
        "risk": "DEBUG 可能包含大量技術細節並增加磁碟寫入",
        "choices": ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        "restart": False,
    },
    "system.log_format": {
        "category": "Log 與診斷",
        "default": "json",
        "type": "string",
        "description": "Console Log 格式（human/json）",
        "risk": "JSON 適合集中式 Log",
        "choices": ["human", "json"],
        "restart": False,
    },
    "system.diagnostics_cache_seconds": {
        "category": "Log 與診斷",
        "default": 21600,
        "type": "integer",
        "description": "診斷頁重算縮圖目錄大小前的快取秒數；預設 6 小時",
        "risk": "數值太小會在大型快取目錄產生頻繁磁碟掃描",
        "min": 30,
        "max": 86400,
        "restart": False,
    },
    "security.session_minutes": {
        "category": "安全設定",
        "default": 30,
        "type": "integer",
        "description": "管理介面閒置 Session 分鐘數",
        "risk": "過長會增加共用裝置風險",
        "min": 5,
        "max": 1440,
        "restart": False,
    },
    "backup.schedule_enabled": {
        "category": "備份設定",
        "default": True,
        "type": "boolean",
        "description": "每日自動建立資料庫備份",
        "risk": "需預留備份空間",
        "restart": False,
    },
    "backup.hour": {
        "category": "備份設定",
        "default": 3,
        "type": "integer",
        "description": "依系統時區執行備份的小時",
        "risk": "請避開大量分析時段",
        "min": 0,
        "max": 23,
        "restart": False,
    },
    "backup.retention": {
        "category": "備份設定",
        "default": 14,
        "type": "integer",
        "description": "保留的自動備份數量",
        "risk": "過低會縮短可回復時間",
        "min": 1,
        "max": 365,
        "restart": False,
    },
}


SETTINGS_SCHEMA_VERSION = 1
SETTINGS_SNAPSHOT_LIMIT = 100
PRIVATE_LOCATION_KEYS = {
    "home_latitude",
    "home_longitude",
    "render.weather_latitude",
    "render.weather_longitude",
}
SENSITIVE_STATUS_KEYS = PRIVATE_LOCATION_KEYS | {
    "render.font_path",
    "notification.webhook_url",
}
RUNTIME_UNWIRED_KEYS = {
    "observability.debug_level",
    "observability.debug_components",
    "observability.activity_poll_seconds",
    "budget.daily_warning",
    "budget.monthly_warning",
    "budget.job_default",
    "device.legacy_api_enabled",
}
DEVICE_OVERRIDE_KEYS = {
    "render.layout",
    "render.frame_orientation",
    "render.fit_mode",
    "render.profile",
    "device.default_timezone",
    "device.default_schedule",
    "device.default_rotation",
    "device.default_panel_profile",
}
_BASIC_KEYS = {
    "render.content_mode",
    "general.timezone",
    "analysis.strategy",
    "analysis.execution_mode",
    "analysis.ai_mode",
    "analysis.ai_top_n",
    "analysis.ai_daily_photo_limit",
    "analysis.ai_monthly_photo_limit",
    "analysis.prefilter_enabled",
    "analysis.prefilter_sensitivity",
    "render.layout",
    "render.frame_orientation",
    "render.fit_mode",
    "render.caption_wrap_enabled",
    "render.show_capture_date",
    "render.show_location",
    "render.profile",
    "render.dither",
    "offline.server_prefetch_margin_minutes",
    "device.default_schedule",
    "notification.device_offline_enabled",
    "backup.schedule_enabled",
    "backup.retention",
}
_HIGH_RISK_KEYS = {
    "analysis.execution_mode",
    "analysis.ai_mode",
    "analysis.ai_daily_photo_limit",
    "analysis.ai_monthly_photo_limit",
    "analysis.concurrency",
    "analysis.max_retries",
    "model.low_model",
    "model.analysis_model",
    "model.high_model",
    "budget.daily_warning",
    "budget.daily_stop",
    "budget.monthly_warning",
    "budget.monthly_stop",
    "budget.job_default",
    "budget.photo_max",
    "budget.unknown_request_reserve",
    "budget.max_tokens",
    "security.session_minutes",
    "notification.webhook_url",
    "render.font_path",
    "device.legacy_api_enabled",
} | PRIVATE_LOCATION_KEYS
_LABEL_OVERRIDES = {
    "general.timezone": "系統時區",
    "analysis.strategy": "新工作分析策略",
    "analysis.execution_mode": "分析執行模式",
    "analysis.seasonal_window_days": "同期日期範圍（前後天數）",
    "render.seasonal_priority_min_score": "同期日期優先最低 AI 選片分",
    "analysis.ai_mode": "AI 分析模式",
    "analysis.ai_top_n": "AI 候選照片上限",
    "analysis.ai_daily_photo_limit": "每日 AI 分析照片上限",
    "analysis.ai_monthly_photo_limit": "每月 AI 分析照片上限",
    "analysis.side_caption_min_chars": "相框短文最少字數",
    "analysis.side_caption_max_chars": "相框短文最多字數",
    "analysis.side_caption_custom_rules": "相框短文自訂規則",
    "analysis.exclude_sexualized_content": "舊版色情化內容排除",
    "analysis.exclude_explicit_nudity": "舊版裸露內容排除",
    "analysis.exclude_female_glamour_portraits": "舊版女性寫真排除",
    "analysis.content_filter_min_confidence": "舊版內容信心門檻",
    "analysis.female_glamour_min_confidence": "舊版寫真信心門檻",
    "render.caption_wrap_enabled": "Footer 多行文案",
    "render.content_mode": "相框顯示內容",
    "render.caption_max_lines": "Footer 最多行數",
    "render.caption_min_font_size": "Footer 最小字體",
    "observability.debug_enabled": "暫時啟用 Debug 記錄",
    "observability.activity_retention_days": "重要 Activity 保留天數",
    "observability.activity_max_rows": "Activity 最大列數",
    "observability.stuck_job_minutes": "工作卡住判定時間",
    "analysis.concurrency": "AI 分析並行數",
    "analysis.max_retries": "AI 分析重試次數",
    "render.layout": "相框版型",
    "render.frame_orientation": "相框方向",
    "render.fit_mode": "照片填入方式",
    "render.profile": "電子紙顯示 Profile",
    "render.dither": "抖色演算法",
    "render.dither_strength": "抖色強度",
    "render.color_distance": "色差計算方式",
    "security.session_minutes": "登入工作階段時間",
}


def _risk_level(description: str, key: str) -> str:
    if key in _HIGH_RISK_KEYS:
        return "high"
    text = f"{key} {description}"
    if any(
        marker in text
        for marker in (
            "敏感",
            "完整照片庫",
            "密鑰",
            "Token",
            "並行",
            "重試",
            "刪除",
            "安全",
            "成本",
            "預算",
            "legacy",
        )
    ):
        return "high"
    if any(marker in text for marker in ("模型", "分析", "保留", "快取", "通知", "渲染", "排程", "裝置")):
        return "medium"
    return "low"


def _effective_scope(key: str, definition: dict[str, Any]) -> str:
    if key in RUNTIME_UNWIRED_KEYS:
        return "not_wired"
    if definition.get("restart"):
        return "restart"
    if key.startswith(("analysis.", "model.", "budget.", "scanner.", "worker.", "scheduler.")):
        return "next_job"
    if key.startswith("render."):
        return "next_render"
    if key.startswith("device.default_"):
        return "future_device_only"
    return "dynamic"


def _metadata_dependencies(key: str) -> list[dict[str, Any]]:
    if key in {"render.caption_max_lines", "render.caption_min_font_size"}:
        return [{"key": "render.caption_wrap_enabled", "equals": True}]
    if key.startswith(("model.", "budget.")) or key in {
        "analysis.ai_top_n",
        "analysis.ai_daily_photo_limit",
        "analysis.ai_monthly_photo_limit",
        "analysis.stage_two_threshold",
        "analysis.max_retries",
        "analysis.concurrency",
    }:
        return [{"key": "analysis.execution_mode", "one_of": ["local_with_manual_ai", "automatic_ai", "seasonal_ai"]}]
    return []


def _validation_group(key: str) -> str | None:
    if key in {"analysis.side_caption_min_chars", "analysis.side_caption_max_chars"}:
        return "caption_ranges"
    if key.startswith("budget."):
        return "budget_limits"
    if key.startswith("observability."):
        return "activity_retention"
    return None


def _govern_definition(key: str, definition: dict[str, Any]) -> None:
    risk_description = str(definition.get("risk", "依安全範圍調整"))
    risk = _risk_level(risk_description, key)
    cache_impact = key.startswith(("analysis.side_caption_", "model."))
    definition.update(
        {
            "label_zh_tw": _LABEL_OVERRIDES.get(
                key, str(definition.get("description", key)).split("；", 1)[0]
            ),
            "risk": risk,
            "risk_description": risk_description,
            "safe_fallback": definition["default"],
            "visibility": "sensitive" if key in SENSITIVE_STATUS_KEYS else "public",
            "advanced": key not in _BASIC_KEYS or risk == "high",
            "secret": False,
            "restart_required": bool(definition.get("restart", False)),
            "effective_scope": _effective_scope(key, definition),
            "cache_impact": cache_impact,
            "reanalysis_impact": cache_impact
            or key.startswith(("analysis.prefilter_", "analysis.e6_", "analysis.scoring_")),
            "rerender_impact": key.startswith("render."),
            "device_override_allowed": key in DEVICE_OVERRIDE_KEYS,
            "dependencies": _metadata_dependencies(key),
            "conflicts": [],
            "validation_group": _validation_group(key),
            "runtime_wired": key not in RUNTIME_UNWIRED_KEYS,
            "snapshot_allowed": key not in SENSITIVE_STATUS_KEYS,
            "export_allowed": key not in SENSITIVE_STATUS_KEYS,
            "existing_release_unchanged": key.startswith("render."),
            "effective_note": (
                "不支援且不可修改；此值不是有效的 Security Switch，Runtime 一律不讀取"
                if key == "device.legacy_api_enabled"
                else
                "只影響下一次渲染；既有 Release 不會改變，必須建立新 Release"
                if key.startswith("render.")
                else "只套用到之後新增的裝置"
                if key.startswith("device.default_")
                else "已儲存但尚未生效"
                if key in RUNTIME_UNWIRED_KEYS
                else None
            ),
        }
    )


SETTING_DEFINITIONS.update({
    "analysis.complementary_enabled": {"type": "boolean", "default": False, "description": "啟用 OpenAI 照片庫補齊與 OpenRouter 歷年明天分工"},
    "analysis.openai_provider_id": {"type": "string", "default": "", "max_length": 200, "description": "照片庫補齊使用的 OpenAI Provider ID（Key 與模型在模型與 API 管理）"},
    "analysis.openai_backfill_policy": {"type": "string", "default": "oldest", "choices": ["oldest", "monthly_shared", "monthly_split"], "choice_labels": {"oldest": "由舊到新，自訂預算", "monthly_shared": "近期顯示優先，每月共用 US$40", "monthly_split": "近期顯示優先，每月兩個帳戶各 US$20"}, "description": "OpenAI 全庫補齊順序與每月額度的計算方式"},
    "analysis.openai_secondary_provider_id": {"type": "string", "default": "", "max_length": 200, "description": "分開計費時使用的第二個 OpenAI 帳戶"},
    "openai_budget.secondary_anchor": {"type": "string", "default": "", "max_length": 10, "description": "第二個帳戶的補發日期，留空時與主帳戶相同"},
    "analysis.daily_openrouter_provider_id": {"type": "string", "default": "", "max_length": 200, "description": "每日歷年明天使用的免費 OpenRouter Provider ID"},
    "analysis.openai_backfill_enabled": {"type": "boolean", "default": False, "description": "開啟 OpenAI 由舊到新補齊；關閉後保留進度"},
    "analysis.openai_backfill_concurrency": {"type": "integer", "default": 1, "min": 1, "max": 8, "description": "OpenAI 補齊並行數（也受 Provider 與 Worker 限制）"},
    "analysis.openai_backfill_mode": {"type": "string", "default": "realtime", "choices": ["realtime", "batch"], "choice_labels": {"realtime": "即時 API", "batch": "Batch API"}, "description": "OpenAI 補齊處理方式；Batch 須另同意 Files 暫存"},
    "analysis.openai_backfill_chunk": {"type": "integer", "default": 50, "min": 1, "max": 500, "description": "每輪最多照片數；每日任務會在各輪之間優先執行"},
    "analysis.openai_batch_consent": {"type": "boolean", "default": False, "description": "明確同意自動 Batch 將私人照片縮圖上傳至 Files 並暫存；停用不會取消已送出批次"},
    "openai_budget.cycle_limit": {"type": "number", "default": 20, "min": 0.01, "max": 100000, "description": "OpenAI 每期預估 API 費用上限（美元，包含即時、Batch 與重試，並非實際付款額）"},
    "openai_budget.daily_limit": {"type": "number", "default": 0, "min": 0, "max": 100000, "description": "OpenAI 每日預估 API 費用上限（美元；0 不另限制每日）"},
    "openai_budget.cycle_anchor": {"type": "string", "default": "2026-01-01", "max_length": 10, "description": "OpenAI 預算週期起算日期 YYYY-MM-DD，依一般設定時區午夜重置；請對照實際補發日期"},
    "openai_budget.cycle_months": {"type": "integer", "default": 1, "min": 1, "max": 12, "description": "OpenAI 每幾個月重置預算（年繳額度可選 12）"},
    "openai_budget.stop_percent": {"type": "number", "default": 98, "min": 1, "max": 100, "description": "OpenAI 達預算百分之幾時提前暫停，保留在途請求空間"},
    "openai_budget.warning_percent": {"type": "number", "default": 80, "min": 1, "max": 100, "description": "OpenAI 預算用量提醒百分比，顯示在補齊頁"},
    "openai_budget.auto_resume": {"type": "boolean", "default": True, "description": "預算暫停後下期自動繼續；遠端額度用完每期最多試一張，手動暫停與待對帳不自動恢復"},
})
for _complementary_key in SETTING_DEFINITIONS:
    if _complementary_key.startswith("openai_budget.") or _complementary_key.startswith(("analysis.complementary_", "analysis.openai_", "analysis.daily_openrouter_")):
        SETTING_DEFINITIONS[_complementary_key].update(category="雙 Provider 分工", restart=False)

for _setting_key, _setting_definition in SETTING_DEFINITIONS.items():
    _govern_definition(_setting_key, _setting_definition)


class SettingsRepository:
    _RUNTIME_CACHE_TTL_SECONDS = 5.0

    def __init__(self, database: Database) -> None:
        self.database = database
        self._runtime_cache_lock = RLock()
        self._runtime_cache: dict[str, Any] = {}
        self._runtime_cache_at = 0.0

    def ensure_defaults(self) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction(operation="settings_defaults") as connection:
            # Determine upgrade intent before inserting the new key.  A fresh
            # database starts seasonal; an existing installation keeps the
            # old ai_mode policy through the compatibility adapter.
            existing_rows = connection.execute(
                "SELECT key,value_json,updated_by FROM settings"
            ).fetchall()
            existing = {
                str(row["key"]): json.loads(row["value_json"])
                for row in existing_rows
            }
            connection.executemany(
                "INSERT OR IGNORE INTO settings(key,category,value_json,value_type,requires_restart,updated_at) VALUES (?,?,?,?,?,?)",
                [
                    (
                        key,
                        definition["category"],
                        json.dumps(definition["default"], ensure_ascii=False, allow_nan=False),
                        definition["type"],
                        int(definition.get("restart", False)),
                        now,
                    )
                    for key, definition in SETTING_DEFINITIONS.items()
                    if key != "analysis.execution_mode"
                ],
            )
            if "analysis.execution_mode" not in existing:
                from inktime.app.domain.analysis.execution_mode import legacy_execution_mode

                mode = (
                    "seasonal_ai"
                    if not existing
                    else legacy_execution_mode(
                        existing.get("analysis.ai_mode", "off"),
                        local_processing_enabled=bool(existing.get("analysis.prefilter_enabled", True)),
                    )
                )
                # An interrupted legacy bootstrap can leave defaults without a
                # policy. Never infer paid consent from an unowned partial set.
                if (mode == "automatic_ai" and not any(row["updated_by"] for row in existing_rows)
                        and not {"analysis.strategy", "analysis.prefilter_enabled", "render.profile"} <= existing.keys()):
                    mode = "local_with_manual_ai"
                    connection.execute(
                        "INSERT INTO activity_events(source,source_id,severity,component,event,message,details_json,created_at) "
                        "VALUES ('settings','partial-defaults','WARNING','settings','review_execution_mode',"
                        "'初始化資料不完整，請人工確認 AI 執行模式','{}',?)", (now,)
                    )
                definition = SETTING_DEFINITIONS["analysis.execution_mode"]
                connection.execute(
                    "INSERT OR IGNORE INTO settings(key,category,value_json,value_type,requires_restart,updated_at) VALUES (?,?,?,?,?,?)",
                    (
                        "analysis.execution_mode",
                        definition["category"],
                        json.dumps(mode),
                        definition["type"],
                        0,
                        now,
                    ),
                )
            connection.executemany(
                "UPDATE settings SET category=?,value_type=?,requires_restart=? WHERE key=?",
                [
                    (
                        definition["category"],
                        definition["type"],
                        int(definition.get("restart", False)),
                        key,
                    )
                    for key, definition in SETTING_DEFINITIONS.items()
                ],
            )
            # Normalize active side-caption ranges without deleting legacy rows.
            caption_keys = (
                "analysis.side_caption_min_chars",
                "analysis.side_caption_max_chars",
            )
            caption_rows = connection.execute(
                "SELECT key,value_json FROM settings WHERE key IN (?,?)",
                caption_keys,
            ).fetchall()
            stored_caption_values = {
                str(row["key"]): json.loads(row["value_json"])
                for row in caption_rows
            }
            normalized_caption_values = normalize_caption_controls(
                {
                    key.removeprefix("analysis."): stored_caption_values[key]
                    for key in caption_keys
                }
            )
            connection.executemany(
                "UPDATE settings SET value_json=?,updated_at=? WHERE key=?",
                [
                    (
                        json.dumps(normalized_caption_values[key.removeprefix("analysis.")]),
                        now,
                        key,
                    )
                    for key in caption_keys
                    if stored_caption_values[key]
                    != normalized_caption_values[key.removeprefix("analysis.")]
                ],
            )
            connection.execute(
                "UPDATE settings SET value_json='1024',updated_at=? "
                "WHERE key='analysis.image_max_side' AND value_json='512'",
                (now,),
            )
        self.invalidate_runtime_cache()

    def all(self, *, redact_sensitive: bool = False):
        with self.database.session() as connection:
            rows = connection.execute("SELECT * FROM settings ORDER BY category,key").fetchall()
        result = []
        for row in rows:
            definition = SETTING_DEFINITIONS.get(row["key"])
            if definition is None:
                # Retired rows remain in the database for rollback safety but
                # are no longer part of the active settings surface.
                continue
            public_definition = (
                self.public_metadata(str(row["key"]))
                if redact_sensitive and row["key"] in SENSITIVE_STATUS_KEYS
                else definition
            )
            value = json.loads(row["value_json"])
            source = "System" if row["updated_by"] else "Default"
            public_value = (
                self._status_value(value)
                if redact_sensitive and row["key"] in SENSITIVE_STATUS_KEYS
                else value
            )
            runtime_wired = bool(definition.get("runtime_wired", True))
            result.append(
                dict(row)
                | {
                    "value_json": (
                        json.dumps(
                            public_value,
                            ensure_ascii=False,
                            allow_nan=False,
                        )
                        if redact_sensitive and row["key"] in SENSITIVE_STATUS_KEYS
                        else row["value_json"]
                    ),
                    "value": public_value,
                    "stored_value": public_value if source == "System" else None,
                    "effective_value": public_value if runtime_wired else None,
                    "effective_source": source if runtime_wired else "NotWired",
                    "definition": public_definition,
                }
            )
        return result

    def get(self, key: str, default=None):
        return self.get_many([key], defaults={key: default})[str(key)]

    def invalidate_runtime_cache(self) -> None:
        with self._runtime_cache_lock:
            self._runtime_cache.clear()
            self._runtime_cache_at = 0.0

    def get_many(self, keys, *, defaults: dict[str, Any] | None = None, fresh: bool = False) -> dict[str, Any]:
        # Readers, refreshes and invalidation share one lock, including the DB
        # read, so an older refresh cannot republish after an invalidation.
        with self._runtime_cache_lock:
            return self._get_many_locked(keys, defaults=defaults, fresh=fresh)

    def _get_many_locked(self, keys, *, defaults: dict[str, Any] | None, fresh: bool) -> dict[str, Any]:
        normalized = tuple(dict.fromkeys(str(key) for key in keys))
        if not normalized:
            return {}
        now = time.monotonic()
        cache_fresh = now - self._runtime_cache_at < self._RUNTIME_CACHE_TTL_SECONDS
        if not fresh and cache_fresh and all(key in self._runtime_cache for key in normalized):
            return {key: self._runtime_cache[key] for key in normalized}
        placeholders = ",".join("?" for _ in normalized)
        with self.database.session() as connection:
            rows = connection.execute(
                f"SELECT key,value_json FROM settings WHERE key IN ({placeholders})",  # noqa: S608 -- placeholders are generated from keys
                normalized,
            ).fetchall()
        values = {str(row["key"]): json.loads(row["value_json"]) for row in rows}
        fallback = defaults or {}
        if fresh:
            # Side-effect permission gates must observe another process's
            # committed edits without mutating the shared runtime cache.
            return {key: values.get(key, fallback.get(key)) for key in normalized}
        self._runtime_cache.clear()
        self._runtime_cache.update(values)
        self._runtime_cache_at = now
        return {key: values.get(key, fallback.get(key)) for key in normalized}

    def is_explicit(self, key: str) -> bool:
        """Whether an operator has stored a non-default value for ``key``."""
        with self.database.session() as connection:
            row = connection.execute("SELECT updated_by FROM settings WHERE key=?", (key,)).fetchone()
        return bool(row and row["updated_by"])

    def history(self, limit: int = 100, *, redact_source_ip: bool = False):
        with self.database.session() as connection:
            rows = connection.execute(
                "SELECT * FROM setting_history ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 500)),),
            ).fetchall()
        if not redact_source_ip:
            return rows
        return [dict(row) | {"source_ip": "已遮蔽"} for row in rows]

    def snapshots(self, limit: int = 50):
        with self.database.session() as connection:
            rows = connection.execute(
                """
                    SELECT id,created_at,actor_id,reason,changed_keys_json,
                           schema_version,application_version,rollback_source_snapshot_id
                    FROM settings_snapshots ORDER BY created_at DESC,id DESC LIMIT ?
                    """,
                (max(1, min(int(limit), 200)),),
            ).fetchall()
        return [dict(row) | {"changed_keys_count": len(json.loads(row["changed_keys_json"]))} for row in rows]

    def merge_render_preset(self, preset, *, changed_by, source_ip, only_new=False):
        key = "render.custom_photo_presets"
        with self.database.transaction() as connection:
            values = json.loads(self._values_from_connection(connection)[key])
            if not isinstance(values, dict):
                raise ValueError("RENDER-007 自訂 Preset 格式不合法")
            if only_new and preset["id"] in values:
                return values[preset["id"]]
            values[preset["id"]] = preset
            encoded = json.dumps(values, ensure_ascii=False, separators=(",", ":"))
            if len(encoded) > 50_000:
                raise ValueError("RENDER-007 自訂 Preset 總資料量超過 50000 字元")
            self.update_many_in_transaction(connection, {key: encoded}, changed_by=changed_by, source_ip=source_ip)
        self.invalidate_runtime_cache()
        return preset

    def _snapshot_record(self, snapshot_id: str, *, connection=None) -> dict[str, Any]:
        context = nullcontext(connection) if connection is not None else self.database.session()
        with context as active_connection:
            row = active_connection.execute(
                "SELECT * FROM settings_snapshots WHERE id=?", (snapshot_id,)
            ).fetchone()
            if row is None:
                raise KeyError(snapshot_id)
            items = active_connection.execute(
                """
                SELECT key,old_value_json,new_value_json,restored_default
                FROM settings_snapshot_items WHERE snapshot_id=? ORDER BY key
                """,
                (snapshot_id,),
            ).fetchall()
        result = dict(row)
        result["changed_keys"] = json.loads(result.pop("changed_keys_json"))
        result["before"] = json.loads(result.pop("before_json"))
        result["after"] = json.loads(result.pop("after_json"))
        result["items"] = [
            {
                "key": item["key"],
                "old_value": json.loads(item["old_value_json"]),
                "new_value": json.loads(item["new_value_json"]),
                "restored_default": bool(item["restored_default"]),
            }
            for item in items
        ]
        item_keys = {str(item["key"]) for item in result["items"]}
        result["items"].extend(
            {
                "key": key,
                "old_value": result["before"].get(key),
                "new_value": result["after"].get(key),
                "restored_default": False,
            }
            for key in result["changed_keys"]
            if key not in item_keys
        )
        result["items"].sort(key=lambda item: str(item["key"]))
        return result

    def snapshot(self, snapshot_id: str) -> dict[str, Any]:
        result = self._snapshot_record(snapshot_id)
        result.pop("source_ip", None)
        result["before"] = {
            key: value
            for key, value in result["before"].items()
            if key in SETTING_DEFINITIONS and key not in SENSITIVE_STATUS_KEYS
        }
        result["after"] = {
            key: value
            for key, value in result["after"].items()
            if key in SETTING_DEFINITIONS and key not in SENSITIVE_STATUS_KEYS
        }
        result["items"] = [
            {
                **item,
                "old_value": self._public_snapshot_value(str(item["key"]), item["old_value"]),
                "new_value": self._public_snapshot_value(str(item["key"]), item["new_value"], changed=True),
                "metadata": self.public_metadata(str(item["key"])),
            }
            for item in result["items"]
        ]
        return result

    @staticmethod
    def public_metadata(key: str) -> dict[str, Any]:
        definition = SETTING_DEFINITIONS.get(key)
        if definition is None:
            return {
                "key": key,
                "label_zh_tw": "已移除設定",
                "category": "已移除設定",
                "description": "此設定已從目前版本移除，僅保留歷史紀錄",
                "risk": "high",
                "risk_description": "Rollback 會安全跳過此設定",
                "type": "removed",
                "default": None,
                "min": None,
                "max": None,
                "choices": None,
                "choice_labels": None,
                "safe_fallback": None,
                "visibility": "removed",
                "advanced": True,
                "secret": False,
                "restart_required": False,
                "effective_scope": "not_wired",
                "cache_impact": False,
                "reanalysis_impact": False,
                "rerender_impact": False,
                "device_override_allowed": False,
                "dependencies": [],
                "conflicts": [],
                "validation_group": None,
                "runtime_wired": False,
                "existing_release_unchanged": True,
                "effective_note": "已移除設定；Rollback 會安全跳過",
                "removed": True,
            }
        fields = (
            "label_zh_tw",
            "category",
            "description",
            "risk",
            "risk_description",
            "type",
            "default",
            "min",
            "max",
            "choices",
            "choice_labels",
            "safe_fallback",
            "visibility",
            "advanced",
            "secret",
            "restart_required",
            "effective_scope",
            "cache_impact",
            "reanalysis_impact",
            "rerender_impact",
            "device_override_allowed",
            "dependencies",
            "conflicts",
            "validation_group",
            "runtime_wired",
            "existing_release_unchanged",
            "effective_note",
        )
        metadata = {"key": key} | {field: definition.get(field) for field in fields}
        if key in SENSITIVE_STATUS_KEYS:
            metadata["default"] = SettingsRepository._status_value(definition.get("default"))
            metadata["safe_fallback"] = metadata["default"]
        return metadata

    @staticmethod
    def _status_value(value: Any, *, changed: bool = False) -> dict[str, str]:
        configured = value is not None and value != ""
        if changed:
            return {"status": "已變更" if configured else "已清除"}
        return {"status": "已設定" if configured else "未設定"}

    @staticmethod
    def _public_snapshot_value(key: str, value: Any, *, changed: bool = False) -> Any:
        if key not in SETTING_DEFINITIONS:
            return {"status": "已移除設定"}
        if key in SENSITIVE_STATUS_KEYS:
            if isinstance(value, dict) and value.get("status") in {"未設定", "已設定", "已變更", "已清除"}:
                return {"status": str(value["status"])}
            return SettingsRepository._status_value(value, changed=changed)
        return value

    @staticmethod
    def _coerce(key: str, value: Any) -> Any:
        definition = SETTING_DEFINITIONS.get(key)
        if definition is None:
            raise KeyError(key)
        value_type = definition["type"]
        if value_type == "integer":
            if isinstance(value, bool):
                raise ValueError(f"{key} 必須是整數")
            if isinstance(value, int):
                pass
            elif isinstance(value, float):
                if not math.isfinite(value) or not value.is_integer():
                    raise ValueError(f"{key} 必須是整數")
                value = int(value)
            elif isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
                value = int(value.strip())
            else:
                raise ValueError(f"{key} 必須是整數")
        elif value_type == "number":
            if isinstance(value, bool):
                raise ValueError(f"{key} 必須是數字")
            try:
                value = float(value)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"{key} 必須是數字") from exc
            if not math.isfinite(value):
                raise ValueError(f"{key} 必須是有限數字")
        elif value_type == "boolean":
            if isinstance(value, bool):
                pass
            elif isinstance(value, str) and value.lower() in {"1", "true", "on", "yes"}:
                value = True
            elif isinstance(value, str) and value.lower() in {"0", "false", "off", "no"}:
                value = False
            else:
                raise ValueError(f"{key} 必須是布林值")
        elif not isinstance(value, str):
            raise ValueError(f"{key} 必須是文字")

        if isinstance(value, str):
            if "min_length" in definition and len(value.strip()) < definition["min_length"]:
                raise ValueError(f"{key} 內容不可少於 {definition['min_length']} 個字元")
            if "max_length" in definition and len(value) > definition["max_length"]:
                raise ValueError(f"{key} 內容不可超過 {definition['max_length']} 個字元")
        if "choices" in definition and value not in definition["choices"]:
            choices = "、".join(str(item) for item in definition["choices"])
            raise ValueError(f"{key} 只允許：{choices}")
        if definition.get("pattern") == "time_hhmm":
            parts = str(value).split(":")
            if (
                len(parts) != 2
                or not all(part.isdigit() for part in parts)
                or not 0 <= int(parts[0]) <= 23
                or not 0 <= int(parts[1]) <= 59
                or len(parts[0]) != 2
                or len(parts[1]) != 2
            ):
                raise ValueError(f"{key} 必須使用 00:00 到 23:59 格式")
        if definition.get("pattern") == "optional_https_url" and value:
            parsed = urlparse(str(value))
            if (
                parsed.scheme != "https"
                or not parsed.netloc
                or parsed.username is not None
                or parsed.password is not None
                or bool(parsed.fragment)
            ):
                raise ValueError(f"{key} 必須是無帳密與 Fragment 的完整 https:// URL")
        if key in {"display.weekday_times", "display.weekend_times"}:
            from inktime.app.domain.photopainter.offline_schedule import validate_offline_schedule
            validate_offline_schedule(str(value).split(","), maximum=16, minimum_gap_minutes=30)
        if key in {"general.timezone", "device.default_timezone"}:
            try:
                ZoneInfo(str(value))
            except ZoneInfoNotFoundError as exc:
                raise ValueError(f"{key} 不是有效的 IANA 時區") from exc
        if (
            "min" in definition
            and value < definition["min"]
            or "max" in definition
            and value > definition["max"]
        ):
            raise ValueError(f"{key} 超出合法範圍")
        return value

    @staticmethod
    def _validate_all(values: dict[str, Any]) -> None:
        SettingsRepository._validate_caption_ranges(values)
        try:
            for anchor in (values["openai_budget.cycle_anchor"], values["openai_budget.secondary_anchor"] or values["openai_budget.cycle_anchor"]):
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", anchor):
                    raise ValueError("invalid date format")
                datetime.strptime(anchor, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError("OpenAI 週期起算日須為有效的 YYYY-MM-DD 日期") from exc
        if values["analysis.openai_backfill_policy"] == "oldest" and values["openai_budget.warning_percent"] > values["openai_budget.stop_percent"]:
            raise ValueError("OpenAI 提醒比例不可高於暫停比例")
        if values["analysis.complementary_enabled"] and values["analysis.openai_backfill_policy"] == "monthly_split":
            primary = values["analysis.openai_provider_id"]
            secondary = values["analysis.openai_secondary_provider_id"]
            if not primary or not secondary or primary == secondary:
                raise ValueError("分開計費須選擇兩個不同帳戶的 OpenAI API Key")
        if values["analysis.openai_backfill_mode"] == "batch" and values["analysis.openai_backfill_enabled"] and not values["analysis.openai_batch_consent"]:
            raise ValueError("開啟自動 Batch 前須明確同意 Files 暫存私人縮圖")
        # Read-only, unwired warning thresholds must not prevent operators
        # from lowering the enforced daily or monthly spending ceiling.
        if int(values["observability.activity_retention_days"]) < 7:
            raise ValueError("重要 Activity 至少保留 7 天，以保護錯誤追蹤與安全回復")
        if int(values["observability.activity_max_rows"]) < 1000:
            raise ValueError("Activity 最大列數不得低於 1000")

    @staticmethod
    def _values_from_connection(connection) -> dict[str, Any]:
        rows = connection.execute("SELECT key,value_json FROM settings").fetchall()
        values = {key: definition["default"] for key, definition in SETTING_DEFINITIONS.items()}
        values.update({str(row["key"]): json.loads(row["value_json"]) for row in rows})
        return values

    def prepare_updates(
        self,
        updates: dict[str, Any],
        *,
        reject_control_center: bool = False,
        connection=None,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        if not isinstance(updates, dict):
            raise ValueError("設定更新必須是 JSON 物件")
        normalized: dict[str, Any] = {}
        for raw_key, value in updates.items():
            key = str(raw_key)
            definition = SETTING_DEFINITIONS.get(key)
            if definition is None:
                raise KeyError(key)
            if reject_control_center and definition.get("control_center"):
                raise PermissionError(key)
            if not definition.get("runtime_wired", True):
                raise PermissionError(f"{key} 尚未接上 Runtime，僅供唯讀")
            normalized[key] = self._coerce(key, value)
        context = nullcontext(connection) if connection is not None else self.database.session()
        with context as active_connection:
            current = self._values_from_connection(active_connection)
        # Older API clients still submit analysis.ai_mode.  Treat that as an
        # explicit compatibility request for the new authority, never as an
        # implicit provider discovery rule.
        if "analysis.ai_mode" in normalized and "analysis.execution_mode" not in normalized:
            from inktime.app.domain.analysis.execution_mode import legacy_execution_mode

            normalized["analysis.execution_mode"] = legacy_execution_mode(
                normalized["analysis.ai_mode"],
                local_processing_enabled=bool(normalized.get("analysis.prefilter_enabled", current.get("analysis.prefilter_enabled", True))),
            )
        merged = current | normalized
        self._validate_all(merged)
        changed = {key: value for key, value in normalized.items() if current.get(key) != value}
        return changed, current, merged

    @staticmethod
    def _validate_caption_ranges(values: dict[str, Any]) -> None:
        side_minimum = int(values["analysis.side_caption_min_chars"])
        side_upper = int(values["analysis.side_caption_max_chars"])
        if not (
            SIDE_CAPTION_MIN_CHARS
            <= side_minimum
            <= side_upper
            <= SIDE_CAPTION_MAX_CHARS
        ):
            raise ValueError(
                "analysis.side_caption 長度必須符合 "
                f"{SIDE_CAPTION_MIN_CHARS} ≤ min ≤ max ≤ {SIDE_CAPTION_MAX_CHARS}"
            )

    def _caption_range_values(self, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
        keys = (
            "analysis.side_caption_min_chars",
            "analysis.side_caption_max_chars",
        )
        with self.database.session() as connection:
            rows = connection.execute(
                "SELECT key,value_json FROM settings WHERE key IN (?,?)", keys
            ).fetchall()
        values = {row["key"]: json.loads(row["value_json"]) for row in rows}
        values.update(overrides or {})
        return values

    def validate_caption_updates(self, updates: dict[str, Any]) -> None:
        self.prepare_updates(updates)

    @staticmethod
    def _snapshot_value(key: str, value: Any, *, changed: bool = False) -> Any:
        if not SETTING_DEFINITIONS[key].get("snapshot_allowed", True):
            return SettingsRepository._status_value(value, changed=changed)
        return value

    def _create_snapshot(
        self,
        connection,
        *,
        before: dict[str, Any],
        after: dict[str, Any],
        changed: dict[str, Any],
        actor_id: str,
        source_ip: str,
        reason: str | None,
        rollback_source_snapshot_id: str | None,
    ) -> str:
        snapshot_id = str(uuid4())
        now = datetime.now(timezone.utc).isoformat()
        safe_before = {
            key: value
            for key, value in before.items()
            if key in SETTING_DEFINITIONS
            and SETTING_DEFINITIONS[key].get("snapshot_allowed", True)
        }
        safe_after = {
            key: value
            for key, value in after.items()
            if key in SETTING_DEFINITIONS
            and SETTING_DEFINITIONS[key].get("snapshot_allowed", True)
        }
        changed_keys = sorted(changed)
        connection.execute(
            """
            INSERT INTO settings_snapshots(
                id,created_at,actor_id,source_ip,reason,before_json,after_json,changed_keys_json,
                schema_version,application_version,rollback_source_snapshot_id
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                snapshot_id,
                now,
                actor_id,
                source_ip[:64],
                (reason or "").strip()[:500] or None,
                json.dumps(
                    safe_before,
                    ensure_ascii=False,
                    sort_keys=True,
                    allow_nan=False,
                ),
                json.dumps(
                    safe_after,
                    ensure_ascii=False,
                    sort_keys=True,
                    allow_nan=False,
                ),
                json.dumps(changed_keys, ensure_ascii=False, allow_nan=False),
                SETTINGS_SCHEMA_VERSION,
                __version__,
                rollback_source_snapshot_id,
            ),
        )
        connection.executemany(
            """
            INSERT INTO settings_snapshot_items(
                snapshot_id,key,old_value_json,new_value_json,restored_default
            ) VALUES (?,?,?,?,?)
            """,
            [
                (
                    snapshot_id,
                    key,
                    json.dumps(
                        self._snapshot_value(key, before[key]),
                        ensure_ascii=False,
                        allow_nan=False,
                    ),
                    json.dumps(
                        self._snapshot_value(key, after[key], changed=True),
                        ensure_ascii=False,
                        allow_nan=False,
                    ),
                    int(after[key] == SETTING_DEFINITIONS[key]["default"]),
                )
                for key in changed_keys
            ],
        )
        snapshot_rows = connection.execute(
            """
            SELECT id,rollback_source_snapshot_id
            FROM settings_snapshots ORDER BY created_at DESC,id DESC
            """
        ).fetchall()
        if len(snapshot_rows) > SETTINGS_SNAPSHOT_LIMIT:
            latest_rollback = next(
                (row for row in snapshot_rows if row["rollback_source_snapshot_id"] is not None),
                None,
            )
            protected = set()
            if latest_rollback is not None:
                protected.update(
                    {
                        str(latest_rollback["id"]),
                        str(latest_rollback["rollback_source_snapshot_id"]),
                    }
                )
            keep = set(protected)
            for row in snapshot_rows:
                if len(keep) >= SETTINGS_SNAPSHOT_LIMIT:
                    break
                keep.add(str(row["id"]))
            removable = [str(row["id"]) for row in snapshot_rows if str(row["id"]) not in keep]
            connection.executemany(
                """
                UPDATE settings_snapshots SET rollback_source_snapshot_id=NULL
                WHERE rollback_source_snapshot_id=?
                """,
                [(snapshot_id,) for snapshot_id in removable],
            )
            connection.executemany(
                "DELETE FROM settings_snapshots WHERE id=?",
                [(snapshot_id,) for snapshot_id in removable],
            )
        return snapshot_id

    def update_many(
        self,
        updates: dict[str, Any],
        *,
        changed_by: str,
        source_ip: str,
        reason: str | None = None,
        rollback_source_snapshot_id: str | None = None,
        reject_control_center: bool = False,
    ) -> dict[str, Any]:
        changed, _current, _merged = self.prepare_updates(
            updates, reject_control_center=reject_control_center
        )
        if not changed:
            return {"updated": 0, "changed_keys": [], "snapshot_id": None}
        with self.database.transaction() as connection:
            result = self.update_many_in_transaction(
                connection,
                changed,
                changed_by=changed_by,
                source_ip=source_ip,
                reason=reason,
                rollback_source_snapshot_id=rollback_source_snapshot_id,
            )
        if result["updated"]:
            self.invalidate_runtime_cache()
        return result

    def update_many_in_transaction(
        self,
        connection,
        updates: dict[str, Any],
        *,
        changed_by: str,
        source_ip: str,
        reason: str | None = None,
        rollback_source_snapshot_id: str | None = None,
    ) -> dict[str, Any]:
        """Persist validated settings inside a caller-owned atomic transaction."""

        before = self._values_from_connection(connection)
        normalized = {key: self._coerce(key, value) for key, value in updates.items()}
        after = before | normalized
        self._validate_all(after)
        actual = {key: value for key, value in normalized.items() if before.get(key) != value}
        if not actual:
            return {"updated": 0, "changed_keys": [], "snapshot_id": None}
        now = datetime.now(timezone.utc).isoformat()
        snapshot_id = self._create_snapshot(
            connection,
            before=before,
            after=after,
            changed=actual,
            actor_id=changed_by,
            source_ip=source_ip,
            reason=reason,
            rollback_source_snapshot_id=rollback_source_snapshot_id,
        )
        for key, value in actual.items():
            definition = SETTING_DEFINITIONS[key]
            encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
            previous_summary = json.dumps(
                self._snapshot_value(key, before[key]),
                ensure_ascii=False,
                allow_nan=False,
            )
            new_summary = json.dumps(
                self._snapshot_value(key, value, changed=True),
                ensure_ascii=False,
                allow_nan=False,
            )
            connection.execute(
                "UPDATE settings SET value_json=?,updated_by=?,updated_at=? WHERE key=?",
                (
                    encoded,
                    None if value == definition["default"] else changed_by,
                    now,
                    key,
                ),
            )
            connection.execute(
                """
                INSERT INTO setting_history(
                    key,changed_at,changed_by,old_value_summary,new_value_summary,source_ip,
                    requires_restart
                ) VALUES (?,?,?,?,?,?,?)
                """,
                (
                    key,
                    now,
                    changed_by,
                    previous_summary[:500],
                    new_summary[:500],
                    source_ip[:64],
                    int(definition.get("restart_required", False)),
                ),
            )
        return {
            "updated": len(actual),
            "changed_keys": sorted(actual),
            "snapshot_id": snapshot_id,
        }

    def rollback_preview(self, snapshot_id: str, *, connection=None) -> dict[str, Any]:
        target = self._snapshot_record(snapshot_id, connection=connection)
        target_values = target["before"]
        target_after = target["after"]
        snapshot_changed_keys = list(dict.fromkeys(map(str, target["changed_keys"])))
        recorded_keys = (
            set(snapshot_changed_keys)
            | set(map(str, target_values))
            | set(map(str, target_after))
            | {str(item["key"]) for item in target["items"]}
        )
        context = nullcontext(connection) if connection is not None else self.database.session()
        with context as active_connection:
            current = self._values_from_connection(active_connection)
            revisions = {row["key"]: row["updated_at"] for row in active_connection.execute(
                "SELECT key,updated_at FROM settings"
            ) if row["key"] in snapshot_changed_keys}
        unknown_keys = sorted(key for key in recorded_keys if key not in SETTING_DEFINITIONS)
        sensitive_unrestorable_keys = sorted(
            key
            for key in snapshot_changed_keys
            if key in SETTING_DEFINITIONS and not SETTING_DEFINITIONS[key].get("snapshot_allowed", True)
        )
        unsupported_keys = sorted(
            key
            for key in snapshot_changed_keys
            if key in SETTING_DEFINITIONS
            and (
                SETTING_DEFINITIONS[key].get("control_center")
                or not SETTING_DEFINITIONS[key].get("runtime_wired", True)
            )
        )
        updates = {
            key: value
            for key, value in target_values.items()
            if key in snapshot_changed_keys
            and key in SETTING_DEFINITIONS
            and key not in unsupported_keys
            and key not in sensitive_unrestorable_keys
            and current.get(key) != value
        }
        changed, _before, merged = self.prepare_updates(updates, connection=connection)
        diff = [
            {
                "key": key,
                "label_zh_tw": SETTING_DEFINITIONS[key]["label_zh_tw"],
                "current_value": current[key],
                "target_value": changed[key],
                "changed_since_snapshot": (key in target_after and current[key] != target_after[key]),
            }
            for key in sorted(changed)
        ]
        preview_id = sha256(json.dumps(
            [snapshot_id, diff, revisions], sort_keys=True, ensure_ascii=False
        ).encode()).hexdigest()
        overwrites_later_changes = any(item["changed_since_snapshot"] for item in diff)
        return {
            "snapshot_id": snapshot_id,
            "changed_keys": sorted(changed),
            "unknown_keys": unknown_keys,
            "unsupported_keys": unsupported_keys,
            "sensitive_unrestorable_keys": sensitive_unrestorable_keys,
            "updates": changed,
            "diff": diff,
            "preview_id": preview_id,
            "rollback_scope": "snapshot_changed_keys_only",
            "overwrites_changes_after_snapshot": overwrites_later_changes,
            "rollback_notice": (
                "只回復此 Snapshot 的 changed_keys。標示為 Snapshot 後又變更的項目，"
                "若繼續 Rollback，會以目標值覆蓋目前值。"
            ),
            "valid": True,
            "effective_values": {key: merged[key] for key in changed},
        }

    def rollback(
        self,
        snapshot_id: str,
        *,
        changed_by: str,
        source_ip: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        preview = self.rollback_preview(snapshot_id)
        return self.update_many(
            preview["updates"],
            changed_by=changed_by,
            source_ip=source_ip,
            reason=reason or f"Rollback 至 Snapshot {snapshot_id}",
            rollback_source_snapshot_id=snapshot_id,
        )

    def update(
        self,
        key: str,
        value,
        *,
        changed_by: str,
        source_ip: str,
        _caption_ranges_checked: bool = False,
    ) -> None:
        del _caption_ranges_checked
        self.update_many({key: value}, changed_by=changed_by, source_ip=source_ip)


class SecretStore:
    def __init__(self, database: Database, master_secret: str) -> None:
        self.database = database
        key = base64.urlsafe_b64encode(sha256(master_secret.encode("utf-8")).digest())
        self.cipher = Fernet(key)

    def set(self, key: str, value: str, updated_by: str, *, connection=None) -> None:
        now = datetime.now(timezone.utc).isoformat()
        register_secret(value)
        encrypted = self.cipher.encrypt(value.encode("utf-8"))
        context = nullcontext(connection) if connection is not None else self.database.session()
        with context as connection:
            connection.execute(
                """
                INSERT INTO secrets(key,encrypted_value,updated_by,updated_at) VALUES (?,?,?,?)
                ON CONFLICT(key) DO UPDATE SET encrypted_value=excluded.encrypted_value,updated_by=excluded.updated_by,updated_at=excluded.updated_at
                """,
                (key, encrypted, updated_by, now),
            )

    def get(self, key: str) -> str | None:
        with self.database.session() as connection:
            row = connection.execute("SELECT encrypted_value FROM secrets WHERE key=?", (key,)).fetchone()
        if row is None:
            return None
        return self._decrypt(row["encrypted_value"])

    def configured_keys(self, keys) -> builtins.set[str]:
        """Check the same decryption contract as get() in one bounded query."""
        with self.database.session() as connection:
            rows = connection.execute(
                "SELECT key,encrypted_value FROM secrets WHERE key IN (SELECT value FROM json_each(?))",
                (json.dumps(list(keys)),),
            ).fetchall()
        return {row["key"] for row in rows if self._decrypt(row["encrypted_value"])}

    def _decrypt(self, encrypted_value: bytes) -> str:
        try:
            value = self.cipher.decrypt(bytes(encrypted_value)).decode("utf-8")
            register_secret(value)
            return value
        except InvalidToken as exc:
            raise RuntimeError("SEC-001 無法解密敏感設定；請確認主密鑰") from exc

    def delete(self, key: str) -> None:
        with self.database.session() as connection:
            connection.execute("DELETE FROM secrets WHERE key=?", (key,))
