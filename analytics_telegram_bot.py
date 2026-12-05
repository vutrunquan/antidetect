# -*- coding: utf-8 -*-
"""
analytics_telegram_bot.py
=========================
BOT TELEGRAM #2 ĐỘC LẬP — BÁO CÁO TỔNG THỂ NGÀY & THỐNG KÊ KÊNH / 5 VIDEO GẦN NHẤT
- Dùng Bot Token & Chat ID riêng biệt hoàn toàn với Bot #1 (vận hành đăng bài).
- 2 chức năng cốt lõi:
  1. Báo cáo tổng thể tất cả công việc đã làm trong 1 ngày (kênh, tiến độ KPI, video đã đăng,
     bản nháp, lỗi & video chờ đăng lại, dung lượng downloads/).
  2. Thống kê số liệu thực tế từng kênh TikTok (Followers, Tổng Tim, Tổng Video, Điểm sức khỏe,
     View trung bình) + chi tiết 5 video gần nhất (View, Tim, Comment, Share, Save, Link).
- Đọc số liệu trực tiếp từ TikTok bằng bản sao cookie + proxy riêng của từng profile
  (nhanh ~1-2s/kênh, không cần mở cửa sổ trình duyệt, an toàn antidetect tuyệt đối).
- Tự động chia nhỏ tin nhắn nếu vượt giới hạn 4096 ký tự của Telegram.
"""

import os
import re
import json
import time
import html
import logging
import sqlite3
import threading
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

from platform_utils import BASE_DIR, load_config
from profile_manager import _read_tiktok_cookies_snapshot, _build_requests_proxies
import post_manager

telebot.logger.setLevel(logging.CRITICAL)

DB_PATH = os.path.join(BASE_DIR, "tiktok_bot_system.db")
PROFILES_FILE = os.path.join(BASE_DIR, "profiles.json")

_report_bot_instance: telebot.TeleBot | None = None
_report_bot_token_used: str = ""
_report_polling_thread: threading.Thread | None = None
_report_bot_lock = threading.Lock()

# Bộ nhớ đệm phiên làm việc cho số liệu live (giúp mở tab Thống kê trên tool tức thì <50ms)
_live_cache_lock = threading.Lock()
_channel_live_cache: dict[int, dict] = {}
_video_live_cache: dict[str, dict] = {}
_last_live_scan_at: str = ""


def _fmt_num(n) -> str:
    """Định dạng số nguyên có dấu phẩy gọn mắt (VD: 12,450)."""
    try:
        return f"{int(n):,}"
    except Exception:
        return "0"


def _load_profiles_map() -> dict:
    """Nạp danh sách profile từ profiles.json để tra cứu tiktok_id, path, proxy mới nhất."""
    by_name = {}
    by_id = {}
    if not os.path.exists(PROFILES_FILE):
        return {"by_name": by_name, "by_id": by_id}
    try:
        with open(PROFILES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        for p in data:
            if p.get("name"):
                by_name[p["name"]] = p
            if p.get("id"):
                by_id[p["id"]] = p
    except Exception:
        pass
    return {"by_name": by_name, "by_id": by_id}


def _resolve_channel_profile_info(ch: dict, prof_maps: dict) -> dict:
    """Lấy đúng handle TikTok mới nhất, đường dẫn profile và proxy cho một kênh."""
    p_dir = ch.get("profile_dir", "")
    p_id = os.path.basename(os.path.normpath(p_dir)) if p_dir else ""
    p_name = ch.get("profile_name", "")
    prof = prof_maps["by_id"].get(p_id) or prof_maps["by_name"].get(p_name) or {}

    raw_handle = (prof.get("tiktok_id") or ch.get("tiktok_user") or "").strip().lstrip("@")
    resolved_dir = prof.get("path") or p_dir
    resolved_proxy = prof.get("proxy") or ch.get("proxy_server") or ""
    nickname = (prof.get("tiktok_nickname") or "").strip()
    return {
        "handle": raw_handle,
        "nickname": nickname,
        "profile_dir": resolved_dir,
        "proxy": resolved_proxy,
    }


def fetch_tiktok_channel_live_stats(handle: str, profile_dir: str = "", proxy_str: str = "", timeout: int = 12) -> dict:
    """
    Lấy chỉ số trực tiếp của kênh TikTok (@handle): Followers, Following, Tổng Tim, Tổng Video, Nickname.
    Dùng chính cookie & proxy của profile đó (không cần mở trình duyệt).
    """
    clean_handle = str(handle or "").strip().lstrip("@")
    if not clean_handle:
        return {"ok": False, "error": "Chưa có ID TikTok"}

    cookies = _read_tiktok_cookies_snapshot(profile_dir) if profile_dir else {}
    proxies = _build_requests_proxies(proxy_str)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:135.0) Gecko/20100101 Firefox/135.0",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Referer": "https://www.tiktok.com/",
    }
    try:
        resp = requests.get(
            f"https://www.tiktok.com/@{clean_handle}",
            cookies=cookies,
            headers=headers,
            proxies=proxies,
            timeout=timeout,
        )
        if resp.status_code != 200:
            return {"ok": False, "error": f"HTTP {resp.status_code}"}
        m = re.search(
            r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>',
            resp.text,
            re.DOTALL,
        )
        if not m:
            return {"ok": False, "error": "Không tìm thấy dữ liệu hồ sơ TikTok"}
        data = json.loads(m.group(1))
        user_info = (
            data.get("__DEFAULT_SCOPE__", {})
            .get("webapp.user-detail", {})
            .get("userInfo", {})
        )
        user_obj = user_info.get("user") or {}
        stats_obj = user_info.get("stats") or {}
        if not stats_obj and not user_obj:
            return {"ok": False, "error": "Không lấy được thống kê kênh"}
        return {
            "ok": True,
            "unique_id": user_obj.get("uniqueId") or clean_handle,
            "nickname": user_obj.get("nickname") or "",
            "followers": int(stats_obj.get("followerCount") or 0),
            "following": int(stats_obj.get("followingCount") or 0),
            "total_likes": int(stats_obj.get("heartCount") or stats_obj.get("heart") or 0),
            "video_count": int(stats_obj.get("videoCount") or 0),
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def fetch_tiktok_video_live_stats(video_url: str, profile_dir: str = "", proxy_str: str = "", timeout: int = 12) -> dict:
    """Lấy số liệu thực tế (Views, Likes, Comments, Shares, Saves) của 1 video TikTok theo URL."""
    clean_url = str(video_url or "").strip()
    if not clean_url or "tiktok.com" not in clean_url:
        return {"ok": False, "error": "Không có link video TikTok"}

    cookies = _read_tiktok_cookies_snapshot(profile_dir) if profile_dir else {}
    proxies = _build_requests_proxies(proxy_str)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:135.0) Gecko/20100101 Firefox/135.0",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Referer": "https://www.tiktok.com/",
    }
    try:
        resp = requests.get(clean_url, cookies=cookies, headers=headers, proxies=proxies, timeout=timeout)
        if resp.status_code != 200:
            return {"ok": False, "error": f"HTTP {resp.status_code}"}
        m = re.search(
            r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>',
            resp.text,
            re.DOTALL,
        )
        if not m:
            return {"ok": False, "error": "Không trích xuất được số liệu video"}
        data = json.loads(m.group(1))
        item = (
            data.get("__DEFAULT_SCOPE__", {})
            .get("webapp.video-detail", {})
            .get("itemInfo", {})
            .get("itemStruct", {})
        )
        st = item.get("stats") or {}
        if not st:
            return {"ok": False, "error": "Thiếu khối stats"}
        return {
            "ok": True,
            "views": int(st.get("playCount") or 0),
            "likes": int(st.get("diggCount") or 0),
            "comments": int(st.get("commentCount") or 0),
            "shares": int(st.get("shareCount") or 0),
            "saves": int(st.get("collectCount") or 0),
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _update_video_metrics_in_db(video_id: str, views: int, likes: int):
    """Lưu lại số view/like vừa quét vào SQLite để đồng bộ lịch sử."""
    if not video_id or not os.path.exists(DB_PATH):
        return
    try:
        conn = sqlite3.connect(DB_PATH, timeout=5)
        try:
            conn.execute(
                "UPDATE videos SET views = ?, likes = ? WHERE video_id = ?",
                (int(views), int(likes), video_id),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def get_recent_videos_for_channel(channel_id: int, limit: int = 5) -> list[dict]:
    """Lấy tối đa `limit` video gần nhất của kênh (ưu tiên video đã đăng PUBLISHED, sau đó DRAFTED/FAILED)."""
    if not os.path.exists(DB_PATH):
        return []
    conn = sqlite3.connect(DB_PATH, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT * FROM videos
            WHERE channel_id = ? AND status = 'PUBLISHED'
            ORDER BY created_at DESC, rowid DESC
            LIMIT ?
            """,
            (int(channel_id), int(limit)),
        ).fetchall()
        result = [dict(r) for r in rows]
        if len(result) < limit:
            existing_ids = {r["video_id"] for r in result}
            extra = conn.execute(
                """
                SELECT * FROM videos
                WHERE channel_id = ? AND status != 'PUBLISHED'
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (int(channel_id), int(limit)),
            ).fetchall()
            for r in extra:
                if r["video_id"] not in existing_ids and len(result) < limit:
                    result.append(dict(r))
                    existing_ids.add(r["video_id"])
        return result
    finally:
        conn.close()


def _get_videos_for_date(target_date: str) -> list[dict]:
    """Lấy toàn bộ bản ghi video phát sinh trong ngày `target_date` (YYYY-MM-DD)."""
    if not os.path.exists(DB_PATH):
        return []
    conn = sqlite3.connect(DB_PATH, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT * FROM videos
            WHERE posted_date = ? OR substr(created_at, 1, 10) = ?
            ORDER BY created_at DESC, rowid DESC
            """,
            (target_date, target_date),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _collect_single_channel_analytics(ch: dict, prof_maps: dict, fetch_live: bool, max_videos: int) -> dict:
    """Thu thập số liệu cho 1 kênh đơn lẻ + tối đa `max_videos` video gần nhất."""
    ch_id = int(ch["id"])
    pinfo = _resolve_channel_profile_info(ch, prof_maps)
    recent = get_recent_videos_for_channel(ch_id, limit=max_videos)
    now_str = datetime.now().strftime("%H:%M:%S %d/%m")

    ch_live = {
        "ok": False,
        "followers": 0,
        "following": 0,
        "total_likes": 0,
        "video_count": 0,
        "nickname": pinfo["nickname"],
        "fetched_at": "",
    }
    if fetch_live and pinfo["handle"]:
        ch_live = fetch_tiktok_channel_live_stats(
            pinfo["handle"],
            profile_dir=pinfo["profile_dir"],
            proxy_str=pinfo["proxy"],
            timeout=12,
        )
        if ch_live.get("ok"):
            ch_live["fetched_at"] = now_str
            with _live_cache_lock:
                _channel_live_cache[ch_id] = dict(ch_live)
    elif not fetch_live:
        with _live_cache_lock:
            cached = _channel_live_cache.get(ch_id)
            if cached:
                ch_live = dict(cached)

    # Quét song song số liệu thực tế cho tối đa 5 video gần nhất có link TikTok
    enriched_videos = []
    if fetch_live and recent:
        live_map = {}
        targets = [v for v in recent if (v.get("tiktok_video_url") or "").strip()]
        if targets:
            with ThreadPoolExecutor(max_workers=min(4, len(targets))) as pool:
                fut_map = {
                    pool.submit(
                        fetch_tiktok_video_live_stats,
                        v["tiktok_video_url"],
                        pinfo["profile_dir"],
                        pinfo["proxy"],
                        12,
                    ): v["video_id"]
                    for v in targets
                }
                for fut in as_completed(fut_map):
                    vid = fut_map[fut]
                    try:
                        live_map[vid] = fut.result()
                    except Exception:
                        live_map[vid] = {"ok": False}

        for v in recent:
            v_copy = dict(v)
            lv = live_map.get(v["video_id"]) or {}
            if lv.get("ok"):
                v_copy["views"] = lv["views"]
                v_copy["likes"] = lv["likes"]
                v_copy["comments"] = lv["comments"]
                v_copy["shares"] = lv["shares"]
                v_copy["saves"] = lv["saves"]
                v_copy["live_ok"] = True
                v_copy["fetched_at"] = now_str
                with _live_cache_lock:
                    _video_live_cache[v["video_id"]] = {
                        "views": lv["views"],
                        "likes": lv["likes"],
                        "comments": lv["comments"],
                        "shares": lv["shares"],
                        "saves": lv["saves"],
                        "live_ok": True,
                        "fetched_at": now_str,
                    }
                _update_video_metrics_in_db(v["video_id"], lv["views"], lv["likes"])
            else:
                v_copy["comments"] = 0
                v_copy["shares"] = 0
                v_copy["saves"] = 0
                v_copy["live_ok"] = False
            enriched_videos.append(v_copy)
    else:
        for v in recent:
            v_copy = dict(v)
            with _live_cache_lock:
                vc = _video_live_cache.get(v.get("video_id", ""))
            if vc:
                v_copy["views"] = vc["views"]
                v_copy["likes"] = vc["likes"]
                v_copy["comments"] = vc["comments"]
                v_copy["shares"] = vc["shares"]
                v_copy["saves"] = vc["saves"]
                v_copy["live_ok"] = True
                v_copy["fetched_at"] = vc.get("fetched_at", "")
            else:
                v_copy.setdefault("comments", 0)
                v_copy.setdefault("shares", 0)
                v_copy.setdefault("saves", 0)
                v_copy["live_ok"] = False
            enriched_videos.append(v_copy)

    pub_vids = [v for v in enriched_videos if (v.get("status") or "").upper() == "PUBLISHED"]
    total_recent_views = sum(int(v.get("views") or 0) for v in pub_vids)
    total_recent_likes = sum(int(v.get("likes") or 0) for v in pub_vids)
    avg_views = int(round(total_recent_views / len(pub_vids))) if pub_vids else 0
    zero_views = sum(1 for v in pub_vids if int(v.get("views") or 0) == 0 and v.get("live_ok"))
    low_views = sum(1 for v in pub_vids if 0 < int(v.get("views") or 0) < 200 and v.get("live_ok"))

    return {
        "channel_id": ch_id,
        "account_id": ch.get("account_id") or f"acc_{ch_id}",
        "profile_name": ch.get("profile_name") or "",
        "source_handle": ch.get("source_handle") or "",
        "tiktok_handle": (ch_live.get("unique_id") or pinfo["handle"] or ch.get("tiktok_user") or "").lstrip("@"),
        "nickname": ch_live.get("nickname") or pinfo["nickname"] or "",
        "status": (ch.get("status") or "ACTIVE").upper(),
        "edit_mode": ch.get("edit_mode") or "ssma_standard",
        "daily_target": int(ch.get("daily_target") or 2),
        "posted_today": post_manager.get_channel_posted_count_today(ch_id),
        "health_score": int(ch.get("health_score") or 0),
        "live_ok": bool(ch_live.get("ok")),
        "live_error": ch_live.get("error", ""),
        "fetched_at": ch_live.get("fetched_at", ""),
        "followers": int(ch_live.get("followers") or 0),
        "following": int(ch_live.get("following") or 0),
        "total_likes": int(ch_live.get("total_likes") or 0),
        "video_count": int(ch_live.get("video_count") or 0),
        "avg_views_recent": avg_views,
        "total_views_recent": total_recent_views,
        "total_likes_recent": total_recent_likes,
        "zero_view_recent": zero_views,
        "low_view_recent": low_views,
        "recent_videos": enriched_videos,
    }


def collect_channel_analytics(channel_id: int | None = None, fetch_live: bool = True, max_videos: int = 5) -> list[dict]:
    """
    Thu thập đầy đủ số liệu cho tất cả kênh (hoặc 1 kênh chỉ định) + tối đa 5 video gần nhất của mỗi kênh.
    Chạy song song tối đa 4 kênh cùng lúc khi fetch_live=True để tăng tốc 3-4x.
    """
    global _last_live_scan_at
    channels = post_manager.get_all_channels()
    if channel_id is not None:
        channels = [c for c in channels if int(c["id"]) == int(channel_id)]
    if not channels:
        return []

    prof_maps = _load_profiles_map()

    if fetch_live and len(channels) > 1:
        ordered = [None] * len(channels)
        with ThreadPoolExecutor(max_workers=min(4, len(channels))) as pool:
            fut_map = {
                pool.submit(_collect_single_channel_analytics, ch, prof_maps, True, max_videos): idx
                for idx, ch in enumerate(channels)
            }
            for fut in as_completed(fut_map):
                idx = fut_map[fut]
                try:
                    ordered[idx] = fut.result()
                except Exception:
                    ordered[idx] = _collect_single_channel_analytics(channels[idx], prof_maps, False, max_videos)
        results = [r for r in ordered if r is not None]
    else:
        results = [
            _collect_single_channel_analytics(ch, prof_maps, fetch_live, max_videos)
            for ch in channels
        ]

    if fetch_live:
        with _live_cache_lock:
            _last_live_scan_at = datetime.now().strftime("%H:%M:%S %d/%m/%Y")

    return results


def _get_available_activity_dates(limit: int = 14) -> list[str]:
    """Trả về danh sách các ngày gần nhất có dữ liệu hoạt động (luôn gồm hôm nay)."""
    today = datetime.now().strftime("%Y-%m-%d")
    dates = [today]
    if not os.path.exists(DB_PATH):
        return dates
    try:
        conn = sqlite3.connect(DB_PATH, timeout=5)
        try:
            rows = conn.execute(
                """
                SELECT DISTINCT COALESCE(NULLIF(posted_date, ''), substr(created_at, 1, 10)) AS d
                FROM videos
                WHERE d IS NOT NULL AND length(d) = 10
                ORDER BY d DESC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
            for (d,) in rows:
                if d and d not in dates:
                    dates.append(d)
        finally:
            conn.close()
    except Exception:
        pass
    dates.sort(reverse=True)
    return dates[:limit]


def collect_daily_overview_data(
    target_date: str | None = None,
    fetch_live_views: bool = False,
    skip_live_video_ids: set[str] | None = None,
) -> dict:
    """
    Thu thập dữ liệu cấu trúc cho Báo cáo Tổng Thể Hoạt Động trong ngày `target_date`.
    Dùng chung cho cả giao diện Thống Kê trên Desktop Tool và Bot Telegram #2.
    """
    if not target_date:
        target_date = datetime.now().strftime("%Y-%m-%d")
    try:
        disp_date = datetime.strptime(target_date, "%Y-%m-%d").strftime("%d/%m/%Y")
    except Exception:
        disp_date = target_date

    kpi = post_manager.get_all_channels_kpi_summary(target_date)
    all_channels = kpi.get("completed", []) + kpi.get("incomplete", [])
    day_videos = _get_videos_for_date(target_date)
    dl_stats = post_manager.get_downloads_folder_stats()
    prof_maps = _load_profiles_map()

    published_vids = [dict(v) for v in day_videos if (v.get("status") or "").upper() == "PUBLISHED"]
    drafted_vids = [dict(v) for v in day_videos if (v.get("status") or "").upper() == "DRAFTED"]
    failed_vids = [dict(v) for v in day_videos if (v.get("status") or "").upper() == "FAILED"]

    # Cập nhật nhanh view trực tiếp cho các video đã đăng hôm nay (best-effort)
    if fetch_live_views and published_vids:
        ch_by_id = {int(c["id"]): c for c in post_manager.get_all_channels()}
        skip_ids = skip_live_video_ids or set()
        targets = [
            v for v in published_vids
            if (v.get("tiktok_video_url") or "").strip() and v.get("video_id") not in skip_ids
        ]
        if targets:
            with ThreadPoolExecutor(max_workers=min(4, len(targets))) as pool:
                fut_map = {}
                for v in targets:
                    ch_row = ch_by_id.get(int(v.get("channel_id") or 0), {})
                    pinfo = _resolve_channel_profile_info(ch_row or v, prof_maps)
                    fut_map[
                        pool.submit(
                            fetch_tiktok_video_live_stats,
                            v["tiktok_video_url"],
                            pinfo["profile_dir"],
                            pinfo["proxy"],
                            10,
                        )
                    ] = v
                for fut in as_completed(fut_map):
                    v_ref = fut_map[fut]
                    try:
                        lv = fut.result()
                        if lv.get("ok"):
                            v_ref["views"] = lv["views"]
                            v_ref["likes"] = lv["likes"]
                            v_ref["comments"] = lv.get("comments", 0)
                            v_ref["shares"] = lv.get("shares", 0)
                            _update_video_metrics_in_db(v_ref["video_id"], lv["views"], lv["likes"])
                    except Exception:
                        pass

    # Đếm công khai / nháp / lỗi theo từng kênh trong ngày
    per_ch_counts: dict[int, dict] = {}
    for v in day_videos:
        cid = int(v.get("channel_id") or 0)
        st = (v.get("status") or "").upper()
        bucket = per_ch_counts.setdefault(cid, {"published": 0, "drafted": 0, "failed": 0, "views": 0, "likes": 0})
        if st == "PUBLISHED":
            bucket["published"] += 1
            bucket["views"] += int(v.get("views") or 0)
            bucket["likes"] += int(v.get("likes") or 0)
        elif st == "DRAFTED":
            bucket["drafted"] += 1
        elif st == "FAILED":
            bucket["failed"] += 1

    enriched_channels = []
    for ch in all_channels:
        cid = int(ch.get("id") or 0)
        b = per_ch_counts.get(cid, {"published": 0, "drafted": 0, "failed": 0, "views": 0, "likes": 0})
        ch_item = dict(ch)
        ch_item["day_published"] = b["published"]
        ch_item["day_drafted"] = b["drafted"]
        ch_item["day_failed"] = b["failed"]
        ch_item["day_views"] = b["views"]
        ch_item["day_likes"] = b["likes"]
        enriched_channels.append(ch_item)

    total_attempts = len(published_vids) + len(drafted_vids) + len(failed_vids)
    success_rate = int(round(len(published_vids) * 100 / total_attempts)) if total_attempts > 0 else 0
    total_views_today = sum(int(v.get("views") or 0) for v in published_vids)
    total_likes_today = sum(int(v.get("likes") or 0) for v in published_vids)

    return {
        "date": target_date,
        "display_date": disp_date,
        "updated_at": datetime.now().strftime("%H:%M:%S"),
        "total_channels": int(kpi.get("total", 0)),
        "completed_count": int(kpi.get("completed_count", 0)),
        "incomplete_count": int(kpi.get("incomplete_count", 0)),
        "total_missing": int(kpi.get("total_missing", 0)),
        "published_count": len(published_vids),
        "drafted_count": len(drafted_vids),
        "failed_count": len(failed_vids),
        "total_attempts": total_attempts,
        "success_rate": success_rate,
        "total_views_today": total_views_today,
        "total_likes_today": total_likes_today,
        "downloads_stats": dl_stats,
        "channels": enriched_channels,
        "published_videos": published_vids,
        "drafted_videos": drafted_vids,
        "failed_videos": failed_vids,
    }


def get_analytics_dashboard_payload(target_date: str | None = None, fetch_live: bool = False, channel_id: int | None = None) -> dict:
    """
    Trả về trọn gói dữ liệu JSON cho màn hình Thống Kê & Báo Cáo ngay trên Desktop Tool.
    - fetch_live=False: trả về siêu nhanh (<50ms) từ SQLite + cache live phiên hiện tại.
    - fetch_live=True: quét song song số liệu trực tiếp TikTok cho tất cả kênh & 5 video gần nhất.
    """
    channels = collect_channel_analytics(channel_id=channel_id, fetch_live=fetch_live, max_videos=5)
    # Tránh gọi HTTP lặp lại với những video vừa được quét live ngay trong collect_channel_analytics
    already_live_ids = {
        v.get("video_id")
        for c in channels
        for v in c.get("recent_videos", [])
        if v.get("live_ok") and v.get("video_id")
    }
    daily = collect_daily_overview_data(
        target_date=target_date,
        fetch_live_views=fetch_live,
        skip_live_video_ids=already_live_ids,
    )

    total_followers = sum(int(c.get("followers") or 0) for c in channels)
    total_likes = sum(int(c.get("total_likes") or 0) for c in channels)
    total_videos_tt = sum(int(c.get("video_count") or 0) for c in channels)
    live_scanned_count = sum(1 for c in channels if c.get("live_ok"))
    zero_view_channels = sum(1 for c in channels if int(c.get("zero_view_recent") or 0) > 0)
    low_view_channels = sum(
        1 for c in channels
        if int(c.get("zero_view_recent") or 0) == 0 and int(c.get("low_view_recent") or 0) > 0
    )
    all_recent_views = [
        int(v.get("views") or 0)
        for c in channels
        for v in c.get("recent_videos", [])
        if (v.get("status") or "").upper() == "PUBLISHED"
    ]
    avg_views_all = int(round(sum(all_recent_views) / len(all_recent_views))) if all_recent_views else 0

    with _live_cache_lock:
        last_scan = _last_live_scan_at

    return {
        "ok": True,
        "daily": daily,
        "channels": channels,
        "available_dates": _get_available_activity_dates(14),
        "summary": {
            "total_channels": len(channels),
            "total_followers": total_followers,
            "total_likes": total_likes,
            "total_videos_on_tiktok": total_videos_tt,
            "avg_views_all": avg_views_all,
            "live_scanned_count": live_scanned_count,
            "zero_view_channels": zero_view_channels,
            "low_view_channels": low_view_channels,
            "last_live_scan_at": last_scan,
        },
    }


def build_daily_overview_report(target_date: str | None = None, fetch_live_views: bool = True) -> list[str]:
    """
    CHỨC NĂNG 1: Xây dựng Báo cáo Tổng Thể những gì hệ thống đã làm trong 1 ngày.
    Trả về danh sách các đoạn tin nhắn HTML (mỗi đoạn <= 3900 ký tự để gửi sạch qua Telegram).
    """
    d = collect_daily_overview_data(target_date=target_date, fetch_live_views=fetch_live_views)
    disp_date = d["display_date"]
    all_channels = d["channels"]
    published_vids = d["published_videos"]
    drafted_vids = d["drafted_videos"]
    failed_vids = d["failed_videos"]
    dl_stats = d["downloads_stats"]

    lines = [
        f"📊 <b>BÁO CÁO TỔNG THỂ HOẠT ĐỘNG TRONG NGÀY</b>",
        f"📅 <b>Ngày:</b> {disp_date} · 🕒 Cập nhật: {datetime.now().strftime('%H:%M')}",
        "━━━━━━━━━━━━━━━━━━━━",
        "<b>1️⃣ TỔNG QUAN HỆ THỐNG</b>",
        f"• 📡 Tổng số kênh nuôi: <b>{d['total_channels']}</b> kênh",
        f"• ✅ Đạt chỉ tiêu ngày: <b>{d['completed_count']}/{d['total_channels']}</b> kênh",
        f"• ⏳ Chưa đủ chỉ tiêu: <b>{d['incomplete_count']}</b> kênh (còn thiếu <b>{d['total_missing']}</b> video)",
        "",
        "<b>2️⃣ KẾT QUẢ XỬ LÝ HÔM NAY</b>",
        f"• 🚀 Đã đăng thành công: <b>{len(published_vids)}</b> video (Tỷ lệ: <b>{d['success_rate']}%</b>)",
        f"• ⚠️ Lưu bản nháp an toàn: <b>{len(drafted_vids)}</b> video",
        f"• ❌ Thất bại / Chờ đăng lại: <b>{len(failed_vids)}</b> video",
        f"• 👁 Tổng tương tác video hôm nay: <b>{_fmt_num(d['total_views_today'])}</b> views · <b>{_fmt_num(d['total_likes_today'])}</b> tim",
        f"• 💾 Thư mục downloads/: <b>{dl_stats.get('file_count', 0)}</b> file ({dl_stats.get('total_mb', 0.0)} MB)",
    ]

    if all_channels:
        lines.append("")
        lines.append("<b>3️⃣ CHI TIẾT TIẾN ĐỘ TỪNG KÊNH</b>")
        for idx, ch in enumerate(all_channels, 1):
            st_icon = "✅" if ch["posted"] >= ch["daily_target"] else ("⏸" if ch["status"] == "PAUSED" else "⏳")
            tt_user = html.escape(ch.get("tiktok_user") or ch.get("profile_name") or f"Kênh #{ch['id']}")
            src_h = html.escape(ch.get("source_handle") or "N/A")
            prof_n = html.escape(ch.get("profile_name") or "")
            edit_m = html.escape(ch.get("edit_mode") or "ssma_standard")
            row_txt = (
                f"{idx}. {st_icon} <b>{tt_user}</b> ({prof_n}) — "
                f"<b>{ch['posted']}/{ch['daily_target']}</b> video | Nguồn: <code>{src_h}</code> | Edit: <code>{edit_m}</code>"
            )
            if ch.get("pending_retry_video_id"):
                pt = html.escape((ch.get("pending_retry_title") or ch["pending_retry_video_id"])[:38])
                row_txt += f"\n   ↳ 🔁 <i>Đang chờ đăng lại: {pt}</i>"
            lines.append(row_txt)

    if published_vids:
        lines.append("")
        lines.append(f"<b>4️⃣ DANH SÁCH VIDEO ĐÃ ĐĂNG HÔM NAY ({len(published_vids)})</b>")
        for idx, v in enumerate(published_vids[:25], 1):
            t_short = html.escape((v.get("shorts_title") or v.get("video_id") or "")[:48])
            p_name = html.escape(v.get("profile_name") or "")
            v_time = (v.get("created_at") or "")[11:16]
            v_views = _fmt_num(v.get("views") or 0)
            v_likes = _fmt_num(v.get("likes") or 0)
            v_url = (v.get("tiktok_video_url") or "").strip()
            title_part = f'<a href="{html.escape(v_url)}">{t_short}</a>' if v_url else t_short
            lines.append(f"{idx}. [{v_time}] <b>{p_name}</b> · {title_part} — 👁 {v_views} | ❤️ {v_likes}")

    if failed_vids:
        lines.append("")
        lines.append(f"<b>5️⃣ VIDEO LỖI CẦN CHÚ Ý ({len(failed_vids)})</b>")
        for idx, v in enumerate(failed_vids[:10], 1):
            t_short = html.escape((v.get("shorts_title") or v.get("video_id") or "")[:42])
            p_name = html.escape(v.get("profile_name") or "")
            reason = html.escape((v.get("check_status") or "Lỗi không xác định")[:75])
            rc = int(v.get("retry_count") or 0)
            lines.append(f"{idx}. ❌ <b>{p_name}</b> · {t_short} (Thử #{rc}) — <i>{reason}</i>")

    return _split_telegram_chunks(lines)


def build_channel_stats_report(channel_id: int | None = None, fetch_live: bool = True) -> list[str]:
    """
    CHỨC NĂNG 2: Xây dựng Báo cáo Thống kê Số liệu từng kênh & 5 video gần nhất.
    Trả về danh sách các đoạn tin nhắn HTML (mỗi đoạn <= 3900 ký tự).
    """
    analytics = collect_channel_analytics(channel_id=channel_id, fetch_live=fetch_live, max_videos=5)
    if not analytics:
        return ["📭 Chưa có kênh nào được thiết lập trong hệ thống để thống kê."]

    total_followers = sum(c["followers"] for c in analytics)
    total_likes_all = sum(c["total_likes"] for c in analytics)
    total_videos_all = sum(c["video_count"] for c in analytics)

    header = [
        "📈 <b>THỐNG KÊ SỐ LIỆU KÊNH & 5 VIDEO GẦN NHẤT</b>",
        f"🕒 Cập nhật trực tiếp: {datetime.now().strftime('%d/%m/%Y %H:%M')}",
    ]
    if len(analytics) > 1:
        header.append(
            f"🌐 <b>Tổng {len(analytics)} kênh:</b> 👥 {_fmt_num(total_followers)} Followers · "
            f"❤️ {_fmt_num(total_likes_all)} Tim · 🎬 {_fmt_num(total_videos_all)} Video"
        )
    header.append("━━━━━━━━━━━━━━━━━━━━")

    blocks = ["\n".join(header)]

    for idx, c in enumerate(analytics, 1):
        handle_disp = f"@{c['tiktok_handle']}" if c["tiktok_handle"] else c["profile_name"]
        nick_disp = f" ({html.escape(c['nickname'])})" if (c["nickname"] and c["nickname"].lower() != c["tiktok_handle"].lower()) else ""
        profile_link = f'<a href="https://www.tiktok.com/@{html.escape(c["tiktok_handle"])}">{html.escape(handle_disp)}</a>' if c["tiktok_handle"] else html.escape(handle_disp)

        ch_lines = [
            f"<b>{idx}. 🎵 {profile_link}{nick_disp}</b>",
            f"   Profile: <code>{html.escape(c['profile_name'])}</code> | Nguồn: <code>{html.escape(c['source_handle'] or 'N/A')}</code> | Hôm nay: <b>{c['posted_today']}/{c['daily_target']}</b>",
        ]
        if c["live_ok"]:
            ch_lines.append(
                f"   👥 Followers: <b>{_fmt_num(c['followers'])}</b> | ❤️ Tổng tim: <b>{_fmt_num(c['total_likes'])}</b> | 🎬 Tổng clip: <b>{_fmt_num(c['video_count'])}</b>"
            )
        else:
            err_note = html.escape(c["live_error"] or "Chưa lấy được số liệu live")
            ch_lines.append(f"   ⚠️ <i>Chưa đọc được hồ sơ trực tiếp ({err_note})</i>")

        if c["recent_videos"]:
            warn_str = ""
            if c["zero_view_recent"] > 0:
                warn_str = f" · 🚨 <b>{c['zero_view_recent']} clip 0 view</b>"
            elif c["low_view_recent"] > 0:
                warn_str = f" · ⚠️ {c['low_view_recent']} clip &lt;200 view"
            ch_lines.append(f"   📊 TB View (5 clip gần nhất): <b>{_fmt_num(c['avg_views_recent'])}</b>{warn_str}")
            ch_lines.append("   <b>🎬 5 video gần nhất:</b>")
            for v_idx, v in enumerate(c["recent_videos"][:5], 1):
                st = (v.get("status") or "").upper()
                st_icon = "✅" if st == "PUBLISHED" else ("⚠️" if st == "DRAFTED" else "❌")
                title = html.escape((v.get("shorts_title") or v.get("video_id") or "")[:44])
                v_url = (v.get("tiktok_video_url") or "").strip()
                title_html = f'<a href="{html.escape(v_url)}">{title}</a>' if v_url else title
                dt_short = (v.get("created_at") or "")[5:16]
                if st == "PUBLISHED":
                    ch_lines.append(
                        f"   {v_idx}) {st_icon} {title_html} <i>({dt_short})</i>\n"
                        f"      👁 <b>{_fmt_num(v.get('views', 0))}</b> · ❤️ {_fmt_num(v.get('likes', 0))} · 💬 {_fmt_num(v.get('comments', 0))} · 🔁 {_fmt_num(v.get('shares', 0))}"
                    )
                else:
                    ch_lines.append(f"   {v_idx}) {st_icon} {title_html} <i>({dt_short} — {st})</i>")
        else:
            ch_lines.append("   📭 <i>Chưa có video nào được đăng qua hệ thống cho kênh này.</i>")

        blocks.append("\n".join(ch_lines))

    return _merge_blocks_into_chunks(blocks, max_len=3850)


def _split_telegram_chunks(lines: list[str], max_len: int = 3850) -> list[str]:
    chunks = []
    buf = ""
    for ln in lines:
        add = (ln + "\n")
        if len(buf) + len(add) > max_len and buf:
            chunks.append(buf.rstrip())
            buf = add
        else:
            buf += add
    if buf.strip():
        chunks.append(buf.rstrip())
    return chunks or [""]


def _merge_blocks_into_chunks(blocks: list[str], max_len: int = 3850) -> list[str]:
    chunks = []
    buf = ""
    for blk in blocks:
        sep = "\n\n" if buf else ""
        if len(buf) + len(sep) + len(blk) > max_len and buf:
            chunks.append(buf.rstrip())
            buf = blk
        else:
            buf += sep + blk
    if buf.strip():
        chunks.append(buf.rstrip())
    return chunks or [""]


def _build_main_menu_keyboard() -> InlineKeyboardMarkup:
    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(
        InlineKeyboardButton("📊 Báo Cáo Tổng Thể Hôm Nay", callback_data="rep_daily"),
        InlineKeyboardButton("📈 Thống Kê Tất Cả Kênh & 5 Video", callback_data="rep_stats_all"),
    )
    channels = post_manager.get_all_channels()
    if channels:
        ch_btns = []
        for ch in channels[:12]:
            label = (ch.get("tiktok_user") or ch.get("profile_name") or f"Kênh #{ch['id']}").strip()
            ch_btns.append(InlineKeyboardButton(f"📺 {label[:20]}", callback_data=f"rep_ch_{ch['id']}"))
        for i in range(0, len(ch_btns), 2):
            kb.row(*ch_btns[i:i + 2])
    return kb


def get_report_bot() -> telebot.TeleBot | None:
    """Khởi tạo hoặc trả về thực thể Bot Telegram #2 (độc lập hoàn toàn với Bot #1)."""
    global _report_bot_instance, _report_bot_token_used
    cfg = load_config()
    token = (cfg.get("report_telegram_bot_token") or "").strip() or os.getenv("REPORT_TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return None
    with _report_bot_lock:
        if _report_bot_instance is None or _report_bot_token_used != token:
            bot = telebot.TeleBot(token, parse_mode="HTML")
            _register_report_handlers(bot)
            _report_bot_instance = bot
            _report_bot_token_used = token
        return _report_bot_instance


def _get_report_chat_id(override_chat_id: str | int | None = None) -> str:
    if override_chat_id:
        return str(override_chat_id).strip()
    cfg = load_config()
    return (cfg.get("report_telegram_chat_id") or "").strip() or os.getenv("REPORT_TELEGRAM_CHAT_ID", "").strip()


def _send_chunks(bot: telebot.TeleBot, chat_id: str, chunks: list[str], reply_markup=None):
    for i, text in enumerate(chunks):
        rm = reply_markup if i == len(chunks) - 1 else None
        bot.send_message(
            chat_id,
            text,
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=rm,
        )


def send_daily_overview_report(target_date: str | None = None, chat_id: str | int | None = None) -> dict:
    """Gửi Báo cáo Tổng thể công việc trong ngày qua Bot Telegram #2."""
    bot = get_report_bot()
    cid = _get_report_chat_id(chat_id)
    if not bot or not cid:
        return {"ok": False, "msg": "Chưa cấu hình Token hoặc Chat ID cho Bot Báo Cáo #2!"}
    try:
        chunks = build_daily_overview_report(target_date=target_date, fetch_live_views=True)
        _send_chunks(bot, cid, chunks, reply_markup=_build_main_menu_keyboard())
        return {"ok": True, "msg": "Đã gửi Báo cáo Tổng thể ngày qua Bot #2 thành công!", "chunks": len(chunks)}
    except Exception as e:
        return {"ok": False, "msg": f"Lỗi gửi báo cáo ngày Bot #2: {e}"}


def send_channel_stats_report(channel_id: int | None = None, chat_id: str | int | None = None) -> dict:
    """Gửi Báo cáo Thống kê từng kênh & 5 video gần nhất qua Bot Telegram #2."""
    bot = get_report_bot()
    cid = _get_report_chat_id(chat_id)
    if not bot or not cid:
        return {"ok": False, "msg": "Chưa cấu hình Token hoặc Chat ID cho Bot Báo Cáo #2!"}
    try:
        chunks = build_channel_stats_report(channel_id=channel_id, fetch_live=True)
        _send_chunks(bot, cid, chunks, reply_markup=_build_main_menu_keyboard())
        return {"ok": True, "msg": "Đã gửi Thống kê Kênh & 5 Video gần nhất qua Bot #2 thành công!", "chunks": len(chunks)}
    except Exception as e:
        return {"ok": False, "msg": f"Lỗi gửi thống kê kênh Bot #2: {e}"}


def test_report_bot_connection() -> dict:
    """Gửi tin nhắn test kèm menu tương tác qua Bot Telegram #2."""
    bot = get_report_bot()
    cid = _get_report_chat_id()
    if not bot or not cid:
        return {"ok": False, "msg": "Vui lòng nhập đầy đủ Bot Token #2 và Chat ID #2 trước khi thử!"}
    try:
        msg = (
            "✅ <b>KẾT NỐI BOT BÁO CÁO & THỐNG KÊ (#2) THÀNH CÔNG!</b>\n\n"
            "Bot này chuyên trách 2 chức năng:\n"
            "1️⃣ <b>/baocao</b> — Báo cáo tổng thể toàn bộ công việc trong ngày\n"
            "2️⃣ <b>/thongke</b> — Thống kê số liệu từng kênh & 5 video gần nhất\n\n"
            "👇 Bạn có thể bấm trực tiếp các nút bên dưới bất cứ lúc nào:"
        )
        bot.send_message(cid, msg, parse_mode="HTML", reply_markup=_build_main_menu_keyboard())
        return {"ok": True, "msg": "Đã gửi tin nhắn thử nghiệm thành công tới Bot Báo Cáo #2!"}
    except Exception as e:
        return {"ok": False, "msg": f"Lỗi kết nối Bot #2: {e}"}


def _register_report_handlers(bot: telebot.TeleBot):
    @bot.message_handler(commands=["start", "help", "menu"])
    def _cmd_menu(message):
        bot.reply_to(
            message,
            "📊 <b>BOT BÁO CÁO & THỐNG KÊ TIKTOK (#2)</b>\n\n"
            "• <code>/baocao</code> — Báo cáo tổng thể công việc hôm nay\n"
            "• <code>/ngay 2026-12-04</code> — Xem lại báo cáo một ngày bất kỳ\n"
            "• <code>/thongke</code> hoặc <code>/kenh</code> — Thống kê tất cả kênh & 5 video gần nhất\n"
            "• <code>/kenh f1</code> (hoặc <code>@id</code>) — Thống kê riêng 1 kênh\n\n"
            "👇 Hoặc chọn nhanh bằng nút bên dưới:",
            parse_mode="HTML",
            reply_markup=_build_main_menu_keyboard(),
        )

    @bot.message_handler(commands=["baocao", "tonghop", "daily", "ngay"])
    def _cmd_daily(message):
        parts = (message.text or "").strip().split()
        target_date = parts[1].strip() if len(parts) >= 2 and re.match(r"^\d{4}-\d{2}-\d{2}$", parts[1].strip()) else None
        bot.reply_to(message, "⏳ Đang tổng hợp báo cáo hoạt động trong ngày & cập nhật lượt xem...")

        def _t():
            res = send_daily_overview_report(target_date=target_date, chat_id=message.chat.id)
            if not res.get("ok"):
                bot.send_message(message.chat.id, f"❌ {res.get('msg')}")

        threading.Thread(target=_t, daemon=True).start()

    @bot.message_handler(commands=["thongke", "kenh", "stats"])
    def _cmd_stats(message):
        parts = (message.text or "").strip().split(maxsplit=1)
        target_ch_id = None
        if len(parts) >= 2:
            q = parts[1].strip().lower().lstrip("@")
            for ch in post_manager.get_all_channels():
                if (
                    str(ch["id"]) == q
                    or (ch.get("profile_name") or "").lower() == q
                    or (ch.get("tiktok_user") or "").lower().lstrip("@") == q
                    or (ch.get("source_handle") or "").lower().lstrip("@") == q
                ):
                    target_ch_id = int(ch["id"])
                    break
            if target_ch_id is None:
                bot.reply_to(message, f"⚠️ Không tìm thấy kênh khớp với <code>{html.escape(parts[1])}</code>.", parse_mode="HTML")
                return

        bot.reply_to(message, "⏳ Đang quét số liệu trực tiếp của kênh & 5 video gần nhất...")

        def _t():
            res = send_channel_stats_report(channel_id=target_ch_id, chat_id=message.chat.id)
            if not res.get("ok"):
                bot.send_message(message.chat.id, f"❌ {res.get('msg')}")

        threading.Thread(target=_t, daemon=True).start()

    @bot.callback_query_handler(func=lambda call: True)
    def _cb_handler(call):
        data = call.data or ""
        chat_id = call.message.chat.id
        if data == "rep_daily":
            bot.answer_callback_query(call.id, "⏳ Đang tạo báo cáo tổng thể hôm nay...")
            threading.Thread(target=lambda: send_daily_overview_report(chat_id=chat_id), daemon=True).start()
        elif data == "rep_stats_all":
            bot.answer_callback_query(call.id, "⏳ Đang quét số liệu tất cả kênh & 5 video gần nhất...")
            threading.Thread(target=lambda: send_channel_stats_report(channel_id=None, chat_id=chat_id), daemon=True).start()
        elif data.startswith("rep_ch_"):
            try:
                ch_id = int(data.replace("rep_ch_", ""))
                bot.answer_callback_query(call.id, f"⏳ Đang quét kênh #{ch_id}...")
                threading.Thread(target=lambda: send_channel_stats_report(channel_id=ch_id, chat_id=chat_id), daemon=True).start()
            except Exception:
                bot.answer_callback_query(call.id, "Kênh không hợp lệ")


def start_analytics_bot_polling_thread():
    """Khởi chạy luồng lắng nghe độc lập cho Bot Telegram #2 (nếu đã cấu hình Token)."""
    global _report_polling_thread
    bot = get_report_bot()
    if not bot:
        return None
    if _report_polling_thread is not None and _report_polling_thread.is_alive():
        return _report_polling_thread

    def _poll():
        while True:
            try:
                cur_bot = get_report_bot()
                if not cur_bot:
                    time.sleep(10)
                    continue
                cur_bot.infinity_polling(timeout=20, long_polling_timeout=15, skip_pending=True)
                break
            except Exception as e:
                err_str = str(e)
                if "409" in err_str or "Conflict" in err_str:
                    print("⚠️ [Report Bot #2]: Phát hiện tiến trình khác dùng chung Token (409 Conflict). Chờ 10s thử lại...")
                    time.sleep(10)
                else:
                    print(f"[Report Bot #2 Polling Error]: {e}")
                    time.sleep(5)

    _report_polling_thread = threading.Thread(target=_poll, daemon=True)
    _report_polling_thread.start()
    return _report_polling_thread
