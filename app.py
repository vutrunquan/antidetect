import sys
import os

# Đảm bảo UTF-8 cho stdout/stderr trên Windows
if sys.stdout is not None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if sys.stderr is not None:
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import subprocess
import threading
import json
import time
import webview
import requests

from profile_manager import ProfileManager
from browser_runner import parse_proxy
from platform_utils import (
    BASE_DIR, load_config, save_config, set_keep_awake,
    WINDOW_GRID_PRESETS, compute_grid_window_rect, release_grid_slot
)
from ai_seo_helper import generate_seo_metadata, clean_filename_to_title
import post_manager
import video_remix_engine
import channel_auditor
import series_manager

class Api:
    def __init__(self):
        self.profile_mgr = ProfileManager()
        self.running_processes = {}  # {profile_id: subprocess.Popen}
        self.logs = []
        self._window = None

    def set_window(self, window):
        self._window = window

    def log(self, msg: str):
        timestamp = time.strftime("%H:%M:%S")
        entry = f"[{timestamp}] {msg}"
        self.logs.append(entry)
        if len(self.logs) > 500:
            self.logs.pop(0)
        if self._window:
            try:
                safe_json = json.dumps(entry)
                self._window.evaluate_js(f"window.appendLiveLog && window.appendLiveLog({safe_json})")
            except Exception:
                pass

    def get_live_logs(self):
        return self.logs

    def clear_live_logs(self):
        self.logs.clear()
        return True

    # ================= PROFILE APIS =================
    def get_profiles(self):
        self.profile_mgr.reload_if_changed()
        return self.profile_mgr.profiles

    def get_running_status(self):
        dead = [pid for pid, proc in self.running_processes.items() if proc.poll() is not None]
        for pid in dead:
            del self.running_processes[pid]
            release_grid_slot(pid)
        if dead:
            self.profile_mgr.reload_if_changed()
        return {pid: True for pid in self.running_processes.keys()}

    def set_window_grid_mode(self, mode):
        norm = str(mode or "4x4").strip().lower()
        if norm not in WINDOW_GRID_PRESETS:
            norm = "4x4"
        cfg = load_config()
        cfg["window_grid_mode"] = norm
        save_config(cfg)
        rect = compute_grid_window_rect(0, grid_mode=norm)
        preset = WINDOW_GRID_PRESETS[norm]
        if rect:
            msg = f"Đã chọn {preset['label']} (mỗi cửa sổ {rect['w']}×{rect['h']}px)"
        else:
            msg = f"Đã chọn {preset['label']}"
        self.log(f"⊞ {msg}")
        return {"ok": True, "mode": norm, "rect": rect, "msg": msg}

    def update_profile_tiktok_id(self, profile_id, new_tiktok_id, new_nickname=""):
        res = self.profile_mgr.update_profile_tiktok_id(profile_id, new_tiktok_id, new_nickname)
        if res.get("ok"):
            self.log(f"🆔 Cập nhật ID TikTok cho [{res.get('profile_name')}]: @{res.get('new_id')}")
        return res

    def sync_tiktok_ids(self, profile_ids=None):
        """
        Đồng bộ ID TikTok (@username) và tên hiển thị mới nhất từ phiên đăng nhập thực tế
        của các profile (qua chính proxy của từng profile, không cần mở cửa sổ trình duyệt).
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from profile_manager import fetch_live_tiktok_identity

        self.profile_mgr.reload_if_changed()
        if profile_ids and isinstance(profile_ids, list) and len(profile_ids) > 0:
            id_set = set(profile_ids)
            targets = [dict(p) for p in self.profile_mgr.profiles if p["id"] in id_set]
        else:
            targets = [dict(p) for p in self.profile_mgr.profiles]

        if not targets:
            return {"ok": False, "msg": "Không có profile nào để đồng bộ.", "total": 0, "updated": 0}

        self.log(f"🔄 Đang đồng bộ ID TikTok mới nhất cho {len(targets)} profile...")
        fetched = {}

        def _worker(p_copy):
            return p_copy["id"], fetch_live_tiktok_identity(p_copy.get("path", ""), p_copy.get("proxy", ""), timeout=15)

        max_workers = min(4, max(1, len(targets)))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [pool.submit(_worker, p) for p in targets]
            for fut in as_completed(futs):
                try:
                    pid, res = fut.result()
                    fetched[pid] = res
                except Exception as e:
                    self.log(f"⚠️ Lỗi luồng đồng bộ ID: {e}")

        updated = 0
        unchanged = 0
        not_logged_in = 0
        failed = 0
        details = []

        for p_copy in targets:
            pid = p_copy["id"]
            pname = p_copy.get("name", pid)
            live = fetched.get(pid) or {"ok": False, "status": "error", "msg": "Không có phản hồi"}
            if not live.get("ok"):
                st = live.get("status", "error")
                if st in ("not_logged_in", "session_expired"):
                    not_logged_in += 1
                else:
                    failed += 1
                details.append({"id": pid, "name": pname, "ok": False, "status": st, "msg": live.get("msg", "")})
                continue

            upd = self.profile_mgr.update_profile_tiktok_id(pid, live["tiktok_id"], live.get("tiktok_nickname", ""))
            if upd.get("ok"):
                if upd.get("changed"):
                    updated += 1
                    self.log(
                        f"✅ [{pname}] Đã cập nhật ID TikTok: {upd.get('old_id') or '—'} → @{upd.get('new_id')}"
                        + (f" ({upd.get('tiktok_nickname')})" if upd.get("tiktok_nickname") else "")
                    )
                else:
                    unchanged += 1
                details.append({
                    "id": pid,
                    "name": pname,
                    "ok": True,
                    "changed": bool(upd.get("changed")),
                    "old_id": upd.get("old_id", ""),
                    "new_id": upd.get("new_id", ""),
                    "nickname": upd.get("tiktok_nickname", ""),
                })
            else:
                failed += 1
                details.append({"id": pid, "name": pname, "ok": False, "status": "save_error", "msg": upd.get("msg", "")})

        summary_msg = f"Đồng bộ xong {len(targets)} profile: cập nhật {updated}, giữ nguyên {unchanged}"
        if not_logged_in:
            summary_msg += f", chưa đăng nhập {not_logged_in}"
        if failed:
            summary_msg += f", lỗi kết nối {failed}"
        self.log(f"🆔 {summary_msg}")

        return {
            "ok": True,
            "total": len(targets),
            "updated": updated,
            "unchanged": unchanged,
            "not_logged_in": not_logged_in,
            "failed": failed,
            "msg": summary_msg,
            "details": details,
        }

    def create_profile(self, data):
        return self.profile_mgr.create_profile(
            name=data.get("name", ""),
            group=data.get("group", "Mặc định"),
            os_type=data.get("os", "windows"),
            proxy=data.get("proxy", ""),
            start_url=data.get("start_url", "https://browserleaks.com/ip"),
            screen=data.get("screen", "1920x1080"),
            locale=data.get("locale", ""),
            block_images=data.get("block_images", False),
            block_webrtc=data.get("block_webrtc", False),
            humanize=data.get("humanize", True),
            headless=data.get("headless", False),
            disable_coop=data.get("disable_coop", False),
            canvas_noise=data.get("canvas_noise", False),
            disable_ublock=data.get("disable_ublock", False),
            addons=data.get("addons", ""),
            notes=data.get("notes", ""),
            auto_login=data.get("auto_login", False),
            auto_login_type=data.get("auto_login_type", "tiktok"),
            account_str=data.get("account_str", ""),
            proxy_expiry_date=data.get("proxy_expiry_date", ""),
            tiktok_id=data.get("tiktok_id", "")
        )

    def update_profile_proxy_expiry(self, profile_id, expiry_date, apply_same_ip=False):
        res = self.profile_mgr.update_proxy_expiry(profile_id, expiry_date, apply_same_ip)
        self.log(f"📅 Cập nhật HSD Proxy cho {res.get('updated_count', 1)} profile: {expiry_date}")
        return res

    def test_proxy_connection(self, proxy_str):
        if not proxy_str or not proxy_str.strip():
            return {"ok": False, "msg": "Chưa nhập proxy"}
        from browser_runner import parse_proxy
        cfg = parse_proxy(proxy_str)
        if not cfg:
            return {"ok": False, "msg": "Định dạng proxy không hợp lệ (Dùng IP:Port hoặc IP:Port:User:Pass)"}
        server = cfg["server"]
        u = cfg.get("username", "")
        p = cfg.get("password", "")
        if u and p:
            parts = server.split("://")
            proxy_url = f"{parts[0]}://{u}:{p}@{parts[1]}"
        else:
            proxy_url = server
        import requests
        proxies = {"http": proxy_url, "https": proxy_url}
        t0 = time.time()
        try:
            r = requests.get("https://ipinfo.io/json", proxies=proxies, timeout=8)
            ms = int((time.time() - t0) * 1000)
            if r.status_code == 200:
                data = r.json()
                return {
                    "ok": True,
                    "ip": data.get("ip", ""),
                    "country": data.get("country", ""),
                    "city": data.get("city", ""),
                    "org": data.get("org", ""),
                    "ping_ms": ms,
                    "msg": f"Live! IP: {data.get('ip')} ({data.get('country')}) - Ping {ms}ms"
                }
        except Exception:
            pass
        try:
            r = requests.get("http://ip-api.com/json/", proxies=proxies, timeout=8)
            ms = int((time.time() - t0) * 1000)
            if r.status_code == 200:
                data = r.json()
                return {
                    "ok": True,
                    "ip": data.get("query", ""),
                    "country": data.get("countryCode", ""),
                    "city": data.get("city", ""),
                    "org": data.get("isp", ""),
                    "ping_ms": ms,
                    "msg": f"Live! IP: {data.get('query')} ({data.get('countryCode')}) - Ping {ms}ms"
                }
        except Exception as e:
            return {"ok": False, "msg": f"Lỗi kết nối proxy: {e}"}
        return {"ok": False, "msg": "Proxy không phản hồi (Timeout)"}


    def parse_account(self, account_str):
        from auto_login import parse_account_string
        return parse_account_string(account_str)

    def test_dongvan_api(self, account_str, app_type="tiktok"):
        from auto_login import parse_account_string, get_code_from_smail1s
        creds = parse_account_string(account_str)
        if not creds:
            return {"ok": False, "msg": "Không thể phân tích định dạng tài khoản!"}
        if not creds.get("email"):
            return {"ok": False, "msg": "Thiếu địa chỉ email để lấy mã OTP!"}

        res = get_code_from_smail1s(
            email=creds["email"],
            refresh_token=creds.get("refresh_token", ""),
            client_id=creds.get("client_id", ""),
            passmail=creds.get("passmail", ""),
            app_type=app_type
        )
        if res.get("status"):
            return {
                "ok": True,
                "code": res.get("code", ""),
                "content": res.get("content", ""),
                "date": res.get("date", ""),
                "from": res.get("from", ""),
                "mail_source": res.get("mail_source", "smail1s"),
                "creds": {
                    "username": creds.get("username", ""),
                    "email": creds.get("email", ""),
                    "client_id": creds.get("client_id", "")
                }
            }
        else:
            return {"ok": False, "msg": res.get("message", "Chưa có thư mới hoặc token hết hạn")}

    def test_2fa_code(self, account_str):
        from auto_login import parse_account_string, generate_totp_2fa
        raw = (account_str or "").strip()
        if not raw:
            return {"ok": False, "msg": "Vui lòng nhập chuỗi tài khoản hoặc mã bí mật 2FA!"}
        creds = parse_account_string(raw)
        secret = (creds.get("two_fa") or "").strip()
        # Nếu người dùng dán trực tiếp khóa 2FA (không có dấu |)
        if not secret and "|" not in raw and "@" not in raw:
            secret = raw
        if not secret:
            return {"ok": False, "msg": "Không tìm thấy trường mã bí mật 2FA trong chuỗi tài khoản!"}
        code, remaining = generate_totp_2fa(secret)
        if code:
            return {"ok": True, "code": code, "remaining": remaining, "two_fa": secret}
        return {"ok": False, "msg": "Mã bí mật 2FA không hợp lệ (phải là chuỗi Base32 A-Z, 2-7)!"}

    def clone_profile(self, profile_id):
        cloned = self.profile_mgr.clone_profile(profile_id)
        if cloned:
            return {"ok": True, "profile": cloned}
        return {"ok": False, "msg": "Không thể nhân bản profile"}

    def update_profile(self, profile_id, data):
        return self.profile_mgr.update_profile(profile_id, **data)

    def delete_profile(self, profile_id):
        was_running = profile_id in self.running_processes
        if was_running:
            self.stop_profile(profile_id)
            time.sleep(0.4)
        return self.profile_mgr.delete_profile(profile_id, delete_data=True)

    def launch_profile(self, profile_id):
        if profile_id in self.running_processes and self.running_processes[profile_id].poll() is None:
            return {"ok": False, "msg": "Profile này đang chạy rồi!"}

        p = self.profile_mgr.get_profile(profile_id)
        if not p:
            return {"ok": False, "msg": "Không tìm thấy profile!"}

        from profile_manager import _resolve_profile_path, sync_autologin_file
        profile_dir = _resolve_profile_path(p["path"])

        # Dọn dẹp file khóa cũ nếu phiên trước bị crash hoặc tắt đột ngột
        for lock_name in [".parentlock", "lock", "parent.lock"]:
            lp = os.path.join(profile_dir, lock_name)
            if os.path.exists(lp):
                try:
                    os.remove(lp)
                except Exception:
                    pass

        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--run-profile"]
        else:
            runner_path = os.path.join(BASE_DIR, "browser_runner.py")
            cmd = [sys.executable, runner_path]

        grid_mode = (load_config().get("window_grid_mode") or "4x4").strip().lower()
        cmd.extend([
            "--profile-dir", profile_dir,
            "--os", p.get("os", "windows"),
            "--url", p.get("start_url", "https://browserleaks.com/ip"),
            "--screen", p.get("screen", "1920x1080"),
            "--grid-mode", grid_mode,
        ])
        if p.get("proxy"):
            cmd.extend(["--proxy", p["proxy"]])
        if p.get("locale"):
            cmd.extend(["--locale", p["locale"]])
        if p.get("block_images"):
            cmd.append("--block-images")
        if p.get("block_webrtc"):
            cmd.append("--block-webrtc")
        if not p.get("humanize", True):
            cmd.append("--disable-humanize")
        if p.get("headless"):
            cmd.append("--headless")
        if p.get("disable_coop"):
            cmd.append("--disable-coop")
        if p.get("canvas_noise"):
            cmd.append("--canvas-noise")
        if p.get("disable_ublock"):
            cmd.append("--disable-ublock")
        if p.get("addons"):
            cmd.extend(["--addons", p["addons"]])

        sync_autologin_file(p)
        if p.get("auto_login"):
            cmd.append("--auto-login")
            if p.get("auto_login_type"):
                cmd.extend(["--auto-login-type", p["auto_login_type"]])

        try:
            log_path = "/tmp/camoufox_browser.log" if sys.platform == "darwin" else os.path.join(BASE_DIR, "camoufox_browser.log")
            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"
            env["MOZ_NO_REMOTE"] = "1"
            with open(log_path, "a", encoding="utf-8") as log_file:
                proc = subprocess.Popen(cmd, cwd=BASE_DIR, stdout=log_file, stderr=log_file, env=env)
            self.running_processes[profile_id] = proc
            return {"ok": True, "msg": "Đã khởi chạy trình duyệt Camoufox thành công"}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def stop_profile(self, profile_id):
        if profile_id in self.running_processes:
            proc = self.running_processes[profile_id]
            try:
                if sys.platform == "win32":
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        capture_output=True,
                        timeout=5,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    )
                else:
                    proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            del self.running_processes[profile_id]
            release_grid_slot(profile_id)
            # Đồng bộ ID TikTok mới nhất sau khi đóng trình duyệt (chạy ngầm để không làm chậm UI)
            def _post_stop_sync():
                time.sleep(0.8)
                try:
                    res = self.profile_mgr.sync_profile_tiktok_id(profile_id)
                    if res.get("ok") and res.get("changed"):
                        self.log(f"🆔 [{res.get('profile_name')}] Tự cập nhật ID TikTok sau khi đóng: @{res.get('new_id')}")
                        if self._window:
                            self._window.evaluate_js("window.loadProfiles && window.loadProfiles()")
                except Exception:
                    pass
            threading.Thread(target=_post_stop_sync, daemon=True).start()
        return {"ok": True}

    def check_proxy(self, proxy_str):
        cfg = parse_proxy(proxy_str)
        if not cfg:
            return {"ok": False, "msg": "Định dạng proxy không hợp lệ"}

        server = cfg["server"]
        user = cfg.get("username")
        pwd = cfg.get("password")
        scheme = server.split("://")[0]
        host_port = server.split("://")[1]

        if user and pwd:
            proxy_url = f"{scheme}://{user}:{pwd}@{host_port}"
        else:
            proxy_url = f"{scheme}://{host_port}"

        proxies = {"http": proxy_url, "https": proxy_url}
        try:
            r = requests.get("https://ipinfo.io/json", proxies=proxies, timeout=8)
            if r.status_code == 200:
                data = r.json()
                return {"ok": True, "msg": f"IP: {data.get('ip')} ({data.get('city', '')}, {data.get('country', '')})"}
            return {"ok": False, "msg": f"HTTP {r.status_code}"}
        except Exception as e:
            return {"ok": False, "msg": str(e)[:35]}

    def open_profiles_folder(self):
        folder = os.path.abspath(self.profile_mgr.profiles_dir)
        os.makedirs(folder, exist_ok=True)
        if sys.platform == "darwin":
            subprocess.run(["open", folder])
        elif sys.platform == "win32":
            os.startfile(folder)
        else:
            subprocess.run(["xdg-open", folder])
        return True

    # ================= AUTO POST & AI SEO APIS =================
    def select_video_file(self):
        """Mở hộp thoại chọn file video hệ thống thông qua pywebview."""
        if not self._window:
            return {"ok": False, "msg": "Cửa sổ chưa khởi tạo"}
        try:
            file_types = ('Video Files (*.mp4;*.mov;*.mkv;*.webm;*.avi;*.m4v)', 'All files (*.*)')
            chosen = self._window.create_file_dialog(
                webview.OPEN_DIALOG,
                allow_multiple=False,
                file_types=file_types
            )
            if chosen and len(chosen) > 0:
                file_path = chosen[0]
                size_mb = round(os.path.getsize(file_path) / (1024 * 1024), 2)
                suggested_title = clean_filename_to_title(file_path)
                return {
                    "ok": True,
                    "file_path": file_path,
                    "size_mb": size_mb,
                    "suggested_title": suggested_title
                }
            return {"ok": False, "msg": "Người dùng đã hủy chọn file"}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def generate_ai_seo(self, topic, target_region="VN", niche="", notes=""):
        """Tạo bộ SEO (Title, Hook, Description, Hashtags) bằng Gemini AI."""
        try:
            self.log(f"🤖 Đang gọi Gemini AI tạo nội dung SEO cho: '{topic}' (Vùng: {target_region})...")
            res = generate_seo_metadata(
                topic_or_filename=topic,
                target_region=target_region,
                niche_hint=niche,
                custom_notes=notes
            )
            self.log(f"✅ Gemini AI đã tạo xong SEO: '{res.get('title')}'")
            return {"ok": True, "data": res}
        except Exception as e:
            self.log(f"❌ Lỗi khi sinh nội dung SEO: {e}")
            return {"ok": False, "msg": str(e)}

    def publish_local_video(self, data):
        """Khởi chạy tiến trình render và đăng video cục bộ trong một luồng độc lập."""
        video_path = data.get("video_path", "").strip()
        if not video_path or not os.path.exists(video_path):
            return {"ok": False, "msg": "File video không tồn tại!"}

        profile_id = data.get("profile_id", "").strip()
        profile_data = self.profile_mgr.get_profile(profile_id)
        if not profile_data:
            return {"ok": False, "msg": "Không tìm thấy thông tin Profile đã chọn!"}

        title = data.get("title", "")
        description = data.get("description", "")
        hashtags = data.get("hashtags", "")
        vpn_region = data.get("vpn_region", "VN")
        post_to_tiktok = data.get("post_to_tiktok", True)
        post_to_youtube = data.get("post_to_youtube", True)
        apply_4k = data.get("apply_4k_upscale", True)
        crop_mode = data.get("crop_mode", "blur_9_16")
        edit_mode = data.get("edit_mode", "ssma_standard")

        self.log(f"🚀 [Bắt đầu]: Đăng video '{os.path.basename(video_path)}' qua Profile [{profile_data.get('name')}] (Auto-Edit: {edit_mode})...")

        def _worker():
            try:
                if profile_id and profile_id in self.running_processes:
                    self.log(f"⚠️ Profile [{profile_data.get('name')}] đang mở thủ công. Tự động đóng để nhường quyền cho bot đăng bài...")
                    self.stop_profile(profile_id)
                    time.sleep(1)
                res = post_manager.process_and_upload_local_video(
                    video_path=video_path,
                    title=title,
                    description=description,
                    hashtags=hashtags,
                    profile_data=profile_data,
                    vpn_region=vpn_region,
                    post_to_tiktok=post_to_tiktok,
                    post_to_youtube=post_to_youtube,
                    apply_4k_upscale=apply_4k,
                    crop_mode=crop_mode,
                    edit_mode=edit_mode,
                    log_callback=self.log
                )
                self.log(f"🎉 Hoàn tất chu trình đăng bài! TikTok: {res.get('tiktok_status')} | YouTube: {res.get('youtube_status')}")
                if self._window:
                    self._window.evaluate_js(f"window.onPostTaskComplete && window.onPostTaskComplete({json.dumps(res)})")
            except Exception as e:
                self.log(f"❌ Xử lý bài đăng thất bại: {e}")
                if self._window:
                    self._window.evaluate_js(f"window.onPostTaskError && window.onPostTaskError({json.dumps(str(e))})")

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True, "msg": "Đã bắt đầu xử lý và đăng video ở nền ngầm!"}

    def get_post_history(self):
        """Lấy danh sách lịch sử bài đăng từ SQLite."""
        try:
            return post_manager.get_all_videos()
        except Exception as e:
            return []

    def delete_post_record(self, video_id, also_delete_tiktok=False):
        """Xóa bản ghi lịch sử bài đăng (và xóa trên TikTok nếu yêu cầu)."""
        rec = post_manager.get_video_record(video_id)
        if not rec:
            return {"ok": False, "msg": "Không tìm thấy video"}

        def _task():
            if also_delete_tiktok:
                post_manager.delete_tiktok_video_and_file(rec, log_callback=self.log)
            else:
                post_manager.delete_video_record(video_id)
            self.log(f"🗑️ Đã xóa bản ghi video ID {video_id}")
            if self._window:
                self._window.evaluate_js("window.loadPostHistory && window.loadPostHistory()")

        threading.Thread(target=_task, daemon=True).start()
        return {"ok": True, "msg": "Đang thực hiện xóa..."}

    def force_publish_draft_post(self, video_id):
        """Mở Camoufox và phát hành bản nháp video trên TikTok."""
        rec = post_manager.get_video_record(video_id)
        if not rec:
            return {"ok": False, "msg": "Không tìm thấy video"}

        def _task():
            self.log(f"⏳ Đang phát hành bản nháp video: {rec.get('shorts_title')}...")
            p_dir = rec.get("profile_dir", "")
            p_id = os.path.basename(p_dir) if p_dir else ""
            if p_id and p_id in self.running_processes:
                self.log(f"⚠️ Profile [{rec.get('profile_name')}] đang mở thủ công. Tự động đóng để phát hành nháp...")
                self.stop_profile(p_id)
                time.sleep(1)
            ok = post_manager.force_publish_draft(rec, log_callback=self.log)
            if ok:
                self.log("✅ Đã phát hành bản nháp thành công!")
            else:
                self.log("❌ Không thể phát hành bản nháp!")
            if self._window:
                self._window.evaluate_js("window.loadPostHistory && window.loadPostHistory()")

        threading.Thread(target=_task, daemon=True).start()
        return {"ok": True, "msg": "Đang tiến hành mở Camoufox để xuất bản bản nháp..."}

    def retry_failed_post(self, video_id):
        """Đăng lại ngay đúng video bị FAILED từ Lịch sử bài đăng."""
        rec = post_manager.get_video_record(video_id)
        if not rec:
            return {"ok": False, "msg": "Không tìm thấy video trong lịch sử"}

        def _task():
            self.log(f"🔁 Đang đăng lại đúng video lỗi: {rec.get('shorts_title')} ({video_id})...")
            p_dir = rec.get("profile_dir", "")
            p_id = os.path.basename(p_dir) if p_dir else ""
            if p_id and p_id in self.running_processes:
                self.log(f"⚠️ Profile [{rec.get('profile_name')}] đang mở thủ công. Tự động đóng để đăng lại...")
                self.stop_profile(p_id)
                time.sleep(1)
            res = post_manager.retry_failed_video_record(video_id, log_callback=self.log)
            if res.get("success"):
                self.log(f"✅ Đã đăng lại thành công video: {rec.get('shorts_title')}!")
            else:
                self.log(f"❌ Đăng lại vẫn thất bại: {res.get('error')}")
            self._refresh_kpi_and_history_ui()

        threading.Thread(target=_task, daemon=True).start()
        return {"ok": True, "msg": f"Đang đăng lại video: {rec.get('shorts_title', video_id)}..."}

    def open_warmup_browser(self, profile_id, target_url="https://www.tiktok.com/tiktokstudio/upload"):
        """Mở Camoufox để người dùng kiểm tra hoặc đăng nhập thủ công."""
        if profile_id in self.running_processes and self.running_processes[profile_id].poll() is None:
            return {"ok": False, "msg": "Profile này đang chạy rồi! Hãy đóng cửa sổ trình duyệt hiện tại trước."}

        p = self.profile_mgr.get_profile(profile_id)
        if not p:
            return {"ok": False, "msg": "Không tìm thấy Profile!"}

        profile_dir = os.path.abspath(os.path.join(BASE_DIR, p["path"]))
        proxy = p.get("proxy", "")
        os_type = p.get("os", "windows")

        def _task():
            self.log(f"🔑 Mở Camoufox Warm-up cho Profile [{p.get('name')}]...")
            post_manager.open_profile_warmup(profile_dir, proxy, target_url=target_url, os_type=os_type)
            self.log(f"🔑 Đã đóng Camoufox Warm-up [{p.get('name')}].")
            if self.profile_mgr.reload_if_changed() and self._window:
                try:
                    self._window.evaluate_js("window.loadProfiles && window.loadProfiles()")
                except Exception:
                    pass

        threading.Thread(target=_task, daemon=True).start()
        return {"ok": True, "msg": "Đã mở trình duyệt Camoufox để thao tác thủ công."}

    # ================= TRACKED CHANNELS & TIKTOK BETA APIS =================
    def get_tracked_channels(self):
        return post_manager.get_all_channels()

    def get_channels_kpi_summary(self, target_date=None):
        return post_manager.get_all_channels_kpi_summary(target_date)

    def add_channel_track(self, data):
        try:
            post_manager.add_tracked_channel(
                yt_url=data.get("youtube_shorts_url", "").strip(),
                tiktok_user=data.get("tiktok_user", "").strip(),
                vpn_region=data.get("vpn_region", "VN").strip(),
                profile_name=data.get("profile_name", "").strip(),
                profile_dir=data.get("profile_dir", "").strip(),
                proxy_server=data.get("proxy_server", "").strip(),
                niche=data.get("niche", "").strip(),
                post_to_tiktok=1 if data.get("post_to_tiktok", True) else 0,
                post_to_youtube=1 if data.get("post_to_youtube", True) else 0,
                account_id=data.get("account_id", "").strip(),
                source_handle=data.get("source_handle", "").strip(),
                daily_target=int(data.get("daily_target", 2)),
                status=data.get("status", "ACTIVE"),
                title_mode=data.get("title_mode", "keep_original"),
                order_mode=data.get("order_mode", "newest_first"),
                crop_mode=data.get("crop_mode", "blur_9_16"),
                series_name=data.get("series_name", "").strip(),
                jitter_enabled=1 if data.get("jitter_enabled", 1) else 0,
                edit_mode=data.get("edit_mode", "ssma_standard")
            )
            self.log(f"➕ Đã thêm kênh TikTok Beta: {data.get('youtube_shorts_url')} (Auto-Edit: {data.get('edit_mode', 'ssma_standard')})")
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def get_crop_options(self):
        try:
            return video_remix_engine.get_crop_options()
        except Exception:
            return {"blur_9_16": "Thêm nền mờ 9:16 (Chuẩn TikTok Shorts)", "crop_9_16": "Cắt trung tâm 9:16", "original": "Giữ nguyên tỷ lệ gốc"}

    def get_auto_edit_options(self):
        try:
            return video_remix_engine.get_auto_edit_options()
        except Exception:
            return []

    def toggle_channel_edit_mode(self, channel_id, new_mode):
        try:
            allowed = ("ssma_standard", "ssma_frame", "ssma_strong", "ssma_crop_tb", "light", "none")
            norm = str(new_mode).strip().lower()
            if norm not in allowed:
                norm = "ssma_standard"
            post_manager.update_channel_details(int(channel_id), {"edit_mode": norm})
            self.log(f"🎬 Kênh #{channel_id} chuyển chế độ Auto-Edit sang: {norm}")
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def get_golden_hours_presets(self):
        try:
            return post_manager.get_golden_hours_presets()
        except Exception:
            return {}

    def get_all_series(self, channel_id=None):
        try:
            cid = int(channel_id) if channel_id else None
            return series_manager.get_all_series(channel_id=cid)
        except Exception as e:
            return []

    def audit_channel(self, channel_id):
        def _task():
            self.log(f"🩺 Bắt đầu khám sức khỏe & Shadowban cho kênh #{channel_id}...")
            res = channel_auditor.audit_channel_health(int(channel_id), log_callback=self.log)
            if res.get("success"):
                score = res.get("health_score", 0)
                status = res.get("health_status", "UNKNOWN")
                self.log(f"🩺 Khám kênh #{channel_id} hoàn tất! Điểm: {score}/100 - Trạng thái: {status}")
            else:
                self.log(f"❌ Khám kênh #{channel_id} thất bại: {res.get('error')}")

        threading.Thread(target=_task, daemon=True).start()
        return {"ok": True, "msg": "Đang mở trình duyệt kiểm tra video & khám kênh..."}

    def set_keep_awake(self, enable=True):
        res = set_keep_awake(bool(enable))
        status_text = "BẬT (Không tắt màn hình/sleep)" if enable else "TẮT (Chế độ bình thường)"
        self.log(f"⚡️ Chế độ Treo Máy Đêm: {status_text}")
        return {"ok": True, "active": res}

    def toggle_channel_status(self, channel_id, new_status):
        try:
            post_manager.update_channel_status(int(channel_id), new_status)
            self.log(f"🔄 Đã chuyển trạng thái kênh #{channel_id} sang: {new_status}")
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def toggle_channel_title_mode(self, channel_id, new_mode):
        try:
            norm = "keep_original" if str(new_mode).strip().lower() == "keep_original" else "ai_rewrite"
            post_manager.update_channel_details(int(channel_id), {"title_mode": norm})
            label = "Giữ tiêu đề gốc" if norm == "keep_original" else "AI viết lại"
            self.log(f"📝 Kênh #{channel_id} chuyển chế độ tiêu đề sang: {label}")
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def toggle_channel_order_mode(self, channel_id, new_mode):
        try:
            norm = "newest_first" if str(new_mode).strip().lower() == "newest_first" else "oldest_first"
            post_manager.update_channel_details(int(channel_id), {"order_mode": norm})
            label = "Từ video mới nhất" if norm == "newest_first" else "Từ video cũ nhất"
            self.log(f"⏳ Kênh #{channel_id} chuyển thứ tự lấy video sang: {label}")
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def update_channel_target(self, channel_id, target):
        try:
            post_manager.update_channel_target(int(channel_id), int(target))
            self.log(f"🎯 Đã cập nhật chỉ tiêu kênh #{channel_id} thành: {target} video/ngày")
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def update_channel_details(self, channel_id, data):
        try:
            post_manager.update_channel_details(int(channel_id), data)
            self.log(f"📝 Đã cập nhật thông tin kênh #{channel_id}")
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def update_channel_youtube_source(self, channel_id, new_youtube_input):
        try:
            raw = str(new_youtube_input or "").strip()
            if not raw:
                return {"ok": False, "msg": "Vui lòng nhập Link, @handle hoặc ID kênh YouTube mới!"}
            shorts_url, handle = post_manager.parse_youtube_channel_input(raw)
            shorts_url = str(shorts_url or "").strip()
            handle = str(handle or "").strip()
            if not shorts_url:
                return {"ok": False, "msg": "Không nhận diện được kênh YouTube hợp lệ!"}
            post_manager.update_channel_details(int(channel_id), {
                "youtube_shorts_url": shorts_url,
                "source_handle": handle,
            })
            self.log(f"🔄 Đã đổi kênh YouTube nguồn của kênh #{channel_id} sang: {handle} ({shorts_url})")
            return {"ok": True, "source_handle": handle, "youtube_shorts_url": shorts_url}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def _refresh_kpi_and_history_ui(self):
        if self._window:
            try:
                self._window.evaluate_js(
                    "window.loadTrackedChannels && window.loadTrackedChannels();"
                    "window.loadPostHistory && window.loadPostHistory();"
                )
            except Exception:
                pass

    def run_channel_now(self, channel_id):
        def _task():
            self.log(f"🚀 Kích hoạt chạy ngay cho kênh #{channel_id}...")
            ch = post_manager.get_channel_by_id(int(channel_id))
            if ch:
                p_dir = ch.get("profile_dir", "")
                p_id = os.path.basename(p_dir) if p_dir else ""
                if p_id and p_id in self.running_processes:
                    self.log(f"⚠️ Profile [{ch.get('profile_name')}] đang mở thủ công. Tự động đóng để nhường quyền cho bot đăng bài...")
                    self.stop_profile(p_id)
                    time.sleep(1)
            res = post_manager.run_single_channel_download_and_post(int(channel_id), log_callback=self.log)
            if res.get("success"):
                self.log(f"✅ Kênh #{channel_id} hoàn tất lượt đăng video!")
            else:
                self.log(f"❌ Kênh #{channel_id} chạy thất bại: {res.get('error')}")
            self._refresh_kpi_and_history_ui()

        threading.Thread(target=_task, daemon=True).start()
        return {"ok": True, "msg": "Đang xử lý quét và đăng video..."}

    def run_channel_custom_video(self, channel_id, video_url):
        def _task():
            clean_url = str(video_url or "").strip()
            self.log(f"🎯 Kích hoạt đăng VIDEO TÙY CHỌN cho kênh #{channel_id}: {clean_url}...")
            ch = post_manager.get_channel_by_id(int(channel_id))
            if ch:
                p_dir = ch.get("profile_dir", "")
                p_id = os.path.basename(p_dir) if p_dir else ""
                if p_id and p_id in self.running_processes:
                    self.log(f"⚠️ Profile [{ch.get('profile_name')}] đang mở thủ công. Tự động đóng để nhường quyền cho bot đăng bài...")
                    self.stop_profile(p_id)
                    time.sleep(1)
            res = post_manager.run_single_channel_download_and_post(
                channel_id=int(channel_id),
                specific_video_url=clean_url,
                log_callback=self.log
            )
            if res.get("success"):
                self.log(f"✅ Video tùy chọn đã được xuất bản thành công lên TikTok cho kênh #{channel_id}!")
            else:
                self.log(f"❌ Đăng video tùy chọn thất bại: {res.get('error')}")
            self._refresh_kpi_and_history_ui()

        threading.Thread(target=_task, daemon=True).start()
        return {"ok": True, "msg": "Đang bắt đầu xử lý và đăng video chỉ định..."}

    def _stop_manual_profile_for_channel(self, channel_id):
        ch = post_manager.get_channel_by_id(int(channel_id))
        if ch:
            p_dir = ch.get("profile_dir", "")
            p_id = os.path.basename(p_dir) if p_dir else ""
            if p_id and p_id in self.running_processes:
                self.log(f"⚠️ Profile [{ch.get('profile_name')}] đang mở thủ công. Tự động đóng để nhường quyền cho bot đăng bài...")
                self.stop_profile(p_id)
                time.sleep(1)

    def execute_compensation(self, mode="bu1", channel_id=None):
        summary = post_manager.get_all_channels_kpi_summary()
        incomplete = summary.get("incomplete", [])
        if channel_id is not None:
            incomplete = [c for c in incomplete if int(c["id"]) == int(channel_id)]
        if not incomplete:
            msg = "✅ Đã đạt đủ chỉ tiêu hôm nay, không cần đăng bù!"
            self.log(msg)
            return {"ok": True, "msg": msg, "needed": 0}

        post_manager.execute_compensation(
            mode=mode,
            log_callback=self.log,
            channel_id=int(channel_id) if channel_id is not None else None,
            on_post_complete=self._refresh_kpi_and_history_ui,
            before_channel_post=self._stop_manual_profile_for_channel,
        )
        if channel_id is not None:
            ch = incomplete[0]
            missing = int(ch.get("missing", 1) or 1)
            msg = f"🚀 Đang đăng bù đủ {missing} video còn thiếu cho kênh {ch.get('source_handle')}..."
        else:
            label = "1 video / kênh thiếu" if mode == "bu1" else f"đủ {summary.get('total_missing', 0)} video còn thiếu"
            msg = f"⚡ Đã kích hoạt đăng bù ({label})!"
        self.log(msg)
        return {"ok": True, "msg": msg, "needed": len(incomplete)}

    def trigger_kpi_report(self):
        def _task():
            self.log("📊 Đang tổng hợp và gửi Báo cáo Chỉ tiêu (KPI) về Telegram...")
            try:
                from telegram_controller import send_daily_kpi_report
                send_daily_kpi_report()
                self.log("✅ Đã gửi Báo cáo Chỉ tiêu (KPI) về Telegram thành công!")
            except Exception as e:
                self.log(f"❌ Lỗi gửi báo cáo KPI: {e}")

        threading.Thread(target=_task, daemon=True).start()
        return {"ok": True, "msg": "Đang gửi báo cáo KPI về Telegram..."}

    def trigger_video_audit(self):
        def _task():
            self.log("🛡 Đang kích hoạt Kiểm định Video qua Bot TikTok Check Video...")
            try:
                from telegram_controller import send_daily_audit_report
                send_daily_audit_report()
                self.log("✅ Đã gửi Báo cáo Kiểm định Video về Telegram thành công!")
            except Exception as e:
                self.log(f"❌ Lỗi gửi báo cáo kiểm định: {e}")

        threading.Thread(target=_task, daemon=True).start()
        return {"ok": True, "msg": "Đang gửi báo cáo kiểm định về Telegram..."}

    def trigger_daily_overview_report(self, target_date=None):
        """Gửi Báo cáo Tổng thể công việc trong ngày qua Bot Telegram #2."""
        def _task():
            self.log("📊 [Bot #2] Đang tổng hợp Báo cáo Tổng thể công việc trong ngày...")
            try:
                from analytics_telegram_bot import send_daily_overview_report
                res = send_daily_overview_report(target_date=target_date)
                if res.get("ok"):
                    self.log(f"✅ [Bot #2] {res.get('msg')}")
                else:
                    self.log(f"❌ [Bot #2] {res.get('msg')}")
            except Exception as e:
                self.log(f"❌ [Bot #2] Lỗi gửi báo cáo tổng thể ngày: {e}")

        threading.Thread(target=_task, daemon=True).start()
        return {"ok": True, "msg": "Đang tổng hợp & gửi Báo cáo Tổng thể ngày tới Bot Telegram #2..."}

    def trigger_channel_stats_report(self, channel_id=None):
        """Gửi Thống kê số liệu từng kênh & 5 video gần nhất qua Bot Telegram #2."""
        def _task():
            self.log("📈 [Bot #2] Đang quét số liệu trực tiếp các kênh & 5 video gần nhất...")
            try:
                from analytics_telegram_bot import send_channel_stats_report
                cid = int(channel_id) if channel_id is not None else None
                res = send_channel_stats_report(channel_id=cid)
                if res.get("ok"):
                    self.log(f"✅ [Bot #2] {res.get('msg')}")
                else:
                    self.log(f"❌ [Bot #2] {res.get('msg')}")
            except Exception as e:
                self.log(f"❌ [Bot #2] Lỗi gửi thống kê kênh: {e}")

        threading.Thread(target=_task, daemon=True).start()
        return {"ok": True, "msg": "Đang quét số liệu kênh & 5 video gần nhất gửi tới Bot Telegram #2..."}

    def test_report_telegram_connection(self):
        try:
            from analytics_telegram_bot import test_report_bot_connection, start_analytics_bot_polling_thread
            res = test_report_bot_connection()
            if res.get("ok"):
                start_analytics_bot_polling_thread()
                self.log(f"✅ [Bot #2] {res.get('msg')}")
            else:
                self.log(f"❌ [Bot #2] {res.get('msg')}")
            return res
        except Exception as e:
            self.log(f"❌ [Bot #2] Lỗi kiểm tra kết nối: {e}")
            return {"ok": False, "msg": str(e)}

    def get_analytics_dashboard(self, target_date=None, fetch_live=False):
        """Trả về toàn bộ số liệu Báo cáo Tổng thể ngày & Thống kê Kênh / 5 video gần nhất cho giao diện tool."""
        try:
            from analytics_telegram_bot import get_analytics_dashboard_payload
            if fetch_live:
                self.log("📈 [Thống Kê] Đang quét song song số liệu trực tiếp từ TikTok cho các kênh & 5 video gần nhất...")
            data = get_analytics_dashboard_payload(
                target_date=(target_date or None),
                fetch_live=bool(fetch_live),
            )
            if fetch_live:
                s = data.get("summary") or {}
                self.log(
                    f"✅ [Thống Kê] Quét live hoàn tất: {s.get('live_scanned_count', 0)}/{s.get('total_channels', 0)} kênh · "
                    f"{s.get('total_followers', 0):,} Followers · {s.get('total_likes', 0):,} Tim"
                )
            return data
        except Exception as e:
            self.log(f"❌ [Thống Kê] Lỗi tải số liệu: {e}")
            return {"ok": False, "msg": str(e)}

    def refresh_single_channel_analytics(self, channel_id):
        """Quét lại số liệu trực tiếp TikTok cho đúng 1 kênh & 5 video gần nhất trên giao diện tool."""
        try:
            from analytics_telegram_bot import collect_channel_analytics
            cid = int(channel_id)
            items = collect_channel_analytics(channel_id=cid, fetch_live=True, max_videos=5)
            if not items:
                return {"ok": False, "msg": "Không tìm thấy kênh cần quét!"}
            ch = items[0]
            self.log(
                f"🔄 [Thống Kê] Đã quét live @{ch.get('tiktok_handle') or ch.get('profile_name')}: "
                f"{ch.get('followers', 0):,} Followers · TB {ch.get('avg_views_recent', 0):,} view/clip"
            )
            return {"ok": True, "channel": ch}
        except Exception as e:
            self.log(f"❌ [Thống Kê] Lỗi quét kênh #{channel_id}: {e}")
            return {"ok": False, "msg": str(e)}

    def open_external_url(self, url):
        """Mở liên kết TikTok/YouTube an toàn bằng trình duyệt mặc định của hệ thống."""
        try:
            clean = str(url or "").strip()
            if not (clean.startswith("https://") or clean.startswith("http://")):
                return {"ok": False, "msg": "URL không hợp lệ"}
            import webbrowser
            webbrowser.open(clean)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def delete_channel_track(self, channel_id):
        try:
            post_manager.delete_tracked_channel(int(channel_id))
            self.log(f"🗑️ Đã xóa kênh theo dõi ID: {channel_id}")
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def get_scanner_status(self):
        return {"running": post_manager.is_scanner_running()}

    def toggle_auto_scanner(self, enable):
        if enable:
            post_manager.start_auto_scanner(log_callback=self.log, on_post_complete=self._refresh_kpi_and_history_ui)
            try:
                from telegram_controller import start_telegram_polling_thread
                start_telegram_polling_thread()
            except Exception:
                pass
            self.log("▶️ Đã bật trình quét kênh tự động.")
        else:
            post_manager.stop_auto_scanner()
            self.log("⏹️ Đã dừng trình quét kênh tự động.")
        return {"running": post_manager.is_scanner_running()}

    # ================= SETTINGS & SYSTEM APIS =================
    def get_system_settings(self):
        cfg = dict(load_config())
        if "auto_delete_downloads" not in cfg:
            cfg["auto_delete_downloads"] = True
        if "window_grid_mode" not in cfg:
            cfg["window_grid_mode"] = "4x4"
        try:
            cfg["max_concurrent_auto_posts"] = max(1, min(8, int(cfg.get("max_concurrent_auto_posts", 2))))
        except Exception:
            cfg["max_concurrent_auto_posts"] = 2
        cfg["downloads_stats"] = post_manager.get_downloads_folder_stats()
        return cfg

    def clear_downloads_folder(self):
        try:
            res = post_manager.clear_downloads_folder(log_callback=self.log)
            msg = (
                f"Đã dọn sạch {res['deleted_count']} file trong downloads/ (giải phóng {res['freed_mb']} MB)!"
                if res["deleted_count"] > 0
                else "Thư mục downloads/ đã trống sẵn!"
            )
            self.log(f"🧹 {msg}")
            res["msg"] = msg
            return res
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def save_system_settings(self, cfg):
        try:
            clean_cfg = dict(cfg or {})
            clean_cfg.pop("downloads_stats", None)
            try:
                clean_cfg["max_concurrent_auto_posts"] = max(1, min(8, int(clean_cfg.get("max_concurrent_auto_posts", 2))))
            except Exception:
                clean_cfg["max_concurrent_auto_posts"] = 2
            save_config(clean_cfg)
            try:
                post_manager.notify_auto_post_concurrency_changed()
            except Exception:
                pass
            self.log(f"💾 Đã lưu cấu hình hệ thống thành công (Tối đa {clean_cfg['max_concurrent_auto_posts']} luồng profile đăng tự động cùng lúc).")
            # Tự kích hoạt polling Bot #2 ngay nếu người dùng vừa nhập Token Bot #2
            if (clean_cfg.get("report_telegram_bot_token") or "").strip():
                try:
                    from analytics_telegram_bot import start_analytics_bot_polling_thread
                    start_analytics_bot_polling_thread()
                except Exception:
                    pass
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def test_telegram_connection(self):
        cfg = load_config()
        token = cfg.get("telegram_bot_token", "").strip()
        chat_id = cfg.get("telegram_chat_id", "").strip()
        if not token or not chat_id:
            return {"ok": False, "msg": "Chưa cấu hình Telegram Bot Token hoặc Chat ID!"}
        try:
            import telebot
            b = telebot.TeleBot(token, parse_mode="HTML")
            b.send_message(
                chat_id,
                "🤖 <b>[Camoufox Antidetect & Auto Post]</b> Kết nối Telegram thành công! Hệ thống sẵn sàng nhận báo cáo."
            )
            self.log("✅ Đã gửi tin nhắn thử nghiệm thành công tới Telegram!")
            return {"ok": True, "msg": "Đã gửi tin nhắn thử nghiệm thành công tới Telegram!"}
        except Exception as e:
            self.log(f"❌ Lỗi gửi Telegram: {e}")
            return {"ok": False, "msg": str(e)}

    def test_gemini_connection(self):
        cfg = load_config()
        api_key = cfg.get("gemini_api_key", "").strip()
        if not api_key:
            return {"ok": False, "msg": "Chưa nhập Gemini API Key!"}
        try:
            from google import genai
            from ai_seo_helper import AVAILABLE_GEMINI_MODELS
            client = genai.Client(api_key=api_key)
            last_err = None
            for m in AVAILABLE_GEMINI_MODELS:
                try:
                    response = client.models.generate_content(
                        model=m,
                        contents="Ping! Trả lời đúng 1 từ: OK",
                    )
                    return {"ok": True, "msg": f"Kết nối Gemini AI thành công! (Đang dùng: {m})"}
                except Exception as e:
                    last_err = e
                    continue
            return {"ok": False, "msg": str(last_err)}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

def cleanup_previous_instances():
    """Tự động dọn dẹp các tiến trình app.py cũ chạy ngầm để tránh xung đột cổng và lỗi Telegram 409 Conflict."""
    try:
        import psutil
        current_pid = os.getpid()
        parent_pid = os.getppid()
        current_proc = psutil.Process(current_pid)
        current_create_time = current_proc.create_time()

        for proc in psutil.process_iter(['pid', 'name', 'cmdline', 'create_time']):
            try:
                pid = proc.info['pid']
                if pid in (current_pid, parent_pid):
                    continue
                # Không bao giờ kill process mới tạo cùng thời điểm hoặc con/cha
                if proc.info.get('create_time', 0) >= current_create_time - 1.0:
                    continue
                if proc.info['name'] and 'python' in proc.info['name'].lower():
                    cmdline = proc.info.get('cmdline') or []
                    is_app_py = any(arg.lower().endswith("app.py") or arg.lower() == "app.py" for arg in cmdline)
                    if is_app_py and "--run-profile" not in " ".join(cmdline):
                        proc.kill()
            except Exception:
                pass
    except Exception:
        pass

def main():
    try:
        cleanup_previous_instances()
        api = Api()
        # Tự động khởi động Telegram bot polling (Bot #1 vận hành + Bot #2 báo cáo/thống kê)
        try:
            from telegram_controller import start_telegram_polling_thread
            start_telegram_polling_thread()
        except Exception:
            pass
        try:
            from analytics_telegram_bot import start_analytics_bot_polling_thread
            start_analytics_bot_polling_thread()
        except Exception:
            pass
        resource_dir = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
        ui_path = os.path.join(resource_dir, "ui", "index.html")
        if not os.path.exists(ui_path):
            ui_path = os.path.join(BASE_DIR, "ui", "index.html")

        window = webview.create_window(
            title="Camoufox Antidetect & Auto Studio",
            url=ui_path,
            js_api=api,
            width=1200,
            height=800,
            min_size=(1020, 680),
            background_color="#090D16"
        )
        api.set_window(window)
        webview.start(debug=False)
        # Thoát sạch toàn bộ tiến trình con & thread ngầm khi đóng cửa sổ giao diện
        os._exit(0)
    except Exception as e:
        import traceback
        print(f"\n[CRITICAL ERROR]: {e}")
        traceback.print_exc()
        sys.exit(1)

if __name__ == "__main__":
    if "--run-profile" in sys.argv:
        sys.argv.remove("--run-profile")
        from browser_runner import main as runner_main
        runner_main()
    else:
        main()
