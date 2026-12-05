import os
import re
import sys
import stat
import json
import uuid
import time
import ctypes
import shutil
import sqlite3
import tempfile
import subprocess
from contextlib import contextmanager
from datetime import datetime, date

import requests

from platform_utils import BASE_DIR, get_subprocess_kwargs

PROFILES_FILE = os.path.join(BASE_DIR, "profiles.json")
PROFILES_DIR = os.path.join(BASE_DIR, "profiles")
BOT_DB_PATH = os.path.join(BASE_DIR, "tiktok_bot_system.db")


def parse_proxy_host(proxy_str: str) -> str:
    """Trích xuất địa chỉ IP / Host từ chuỗi proxy để phân nhóm hoặc đồng bộ hạn dùng."""
    if not proxy_str or not str(proxy_str).strip():
        return ""
    raw = str(proxy_str).strip()
    if "://" in raw:
        raw = raw.split("://", 1)[1]
    if "@" in raw:
        raw = raw.split("@", 1)[1]
    tokens = raw.split(":")
    return tokens[0].strip() if tokens else ""


def parse_proxy_expiry_date(date_str: str) -> date | None:
    """Phân tích chuỗi ngày hết hạn proxy hỗ trợ nhiều định dạng (YYYY-MM-DD, DD/MM/YYYY, DD-MM-YYYY)."""
    if not date_str or not str(date_str).strip():
        return None
    cleaned = str(date_str).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            pass
    return None


def get_proxy_expiry_info(date_str: str) -> dict:
    """
    Tính toán chi tiết hạn sử dụng Proxy:
    - days_left <= 0: HẾT HẠN (ĐỎ)
    - days_left == 1: CẢNH BÁO SẮP HẾT HẠN (CAM/ĐỎ)
    - days_left > 1: CÒN HẠN (XÁM DỊU)
    """
    p_date = parse_proxy_expiry_date(date_str)
    if not p_date:
        return {
            "has_expiry": False,
            "expiry_date": "",
            "display_date": "",
            "days_left": None,
            "status": "none",
            "badge_text": "📅 + HSD",
            "badge_class": "hsd-none"
        }

    today = date.today()
    days_left = (p_date - today).days
    fmt_date = p_date.strftime("%d/%m/%Y")

    if days_left < 0:
        return {
            "has_expiry": True,
            "expiry_date": p_date.strftime("%Y-%m-%d"),
            "display_date": fmt_date,
            "days_left": days_left,
            "status": "expired",
            "badge_text": f"⛔ Quá hạn {abs(days_left)} ngày ({fmt_date})",
            "badge_class": "hsd-expired"
        }
    elif days_left == 0:
        return {
            "has_expiry": True,
            "expiry_date": p_date.strftime("%Y-%m-%d"),
            "display_date": fmt_date,
            "days_left": 0,
            "status": "today",
            "badge_text": f"⛔ HẾT HẠN HÔM NAY ({fmt_date})",
            "badge_class": "hsd-today"
        }
    elif days_left == 1:
        return {
            "has_expiry": True,
            "expiry_date": p_date.strftime("%Y-%m-%d"),
            "display_date": fmt_date,
            "days_left": 1,
            "status": "warning",
            "badge_text": f"⚠️ Còn 1 ngày ({fmt_date})",
            "badge_class": "hsd-warning"
        }
    else:
        return {
            "has_expiry": True,
            "expiry_date": p_date.strftime("%Y-%m-%d"),
            "display_date": fmt_date,
            "days_left": days_left,
            "status": "ok",
            "badge_text": f"📅 HSD: {fmt_date} (còn {days_left} ngày)",
            "badge_class": "hsd-ok"
        }



def _resolve_profile_path(p_path: str) -> str:
    if not p_path:
        return ""
    if os.path.isabs(p_path):
        return os.path.abspath(p_path)
    return os.path.abspath(os.path.join(BASE_DIR, p_path))


def _clear_readonly(path: str):
    """Gỡ bỏ thuộc tính Read-Only/Hidden/System trên Windows và cấp quyền ghi."""
    try:
        if sys.platform == "win32":
            # 0x80 = FILE_ATTRIBUTE_NORMAL
            ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x80)
    except Exception:
        pass
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except Exception:
        pass


def _kill_orphaned_browsers_for_profile(profile_path: str):
    """Chỉ tắt tiến trình firefox/camoufox bị treo đang giữ khóa chính xác thư mục profile này."""
    if sys.platform != "win32":
        return
    folder_name = os.path.basename(os.path.normpath(profile_path))
    if not folder_name or folder_name in ("profiles", "antidetech"):
        return
    try:
        # Dùng PowerShell lọc chính xác Process đang truyền --profile hoặc user_data_dir chứa folder_name
        ps_cmd = (
            f"Get-CimInstance Win32_Process -Filter \"Name='firefox.exe' OR Name='camoufox.exe'\" | "
            f"Where-Object {{ $_.CommandLine -like '*{folder_name}*' }} | "
            f"ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}"
        )
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            timeout=5,
            **get_subprocess_kwargs()
        )
    except Exception:
        pass


def force_remove_tree(target_path: str, retries: int = 4) -> tuple[bool, str | None]:
    """
    Xóa triệt để thư mục profile trên Windows/macOS:
    - Tự động gỡ thuộc tính Read-Only (thường gặp ở cache2\\doomed của Firefox/Camoufox)
    - Thử lại nếu OneDrive / Antivirus / Browser vừa đóng đang giữ khóa tạm thời
    """
    resolved = _resolve_profile_path(target_path)
    if not resolved or not os.path.exists(resolved):
        return True, None

    # Chốt an toàn: tuyệt đối không xóa nhầm BASE_DIR hoặc PROFILES_DIR gốc
    norm_resolved = os.path.normcase(os.path.abspath(resolved))
    if norm_resolved in (
        os.path.normcase(os.path.abspath(BASE_DIR)),
        os.path.normcase(os.path.abspath(PROFILES_DIR)),
    ):
        return False, "Từ chối xóa thư mục gốc hệ thống."

    def _on_rm_error(func, path, exc_info=None):
        _clear_readonly(path)
        func(path)

    last_err = None
    for attempt in range(retries):
        try:
            # Gỡ Read-Only trước cho toàn bộ cây thư mục con
            if sys.platform == "win32":
                try:
                    for root, dirs, files in os.walk(resolved, topdown=False):
                        for name in files:
                            _clear_readonly(os.path.join(root, name))
                        for name in dirs:
                            _clear_readonly(os.path.join(root, name))
                    _clear_readonly(resolved)
                except Exception:
                    pass

            if sys.version_info >= (3, 12):
                shutil.rmtree(resolved, onexc=_on_rm_error)
            else:
                shutil.rmtree(resolved, onerror=_on_rm_error)

            if not os.path.exists(resolved):
                return True, None
        except Exception as e:
            last_err = e

        # Fallback trên Windows bằng attrib + rmdir /s /q
        if sys.platform == "win32" and os.path.exists(resolved):
            try:
                subprocess.run(
                    ["cmd", "/c", "attrib", "-R", "-S", "-H", f"{resolved}\\*.*", "/S", "/D"],
                    capture_output=True,
                    timeout=8,
                    **get_subprocess_kwargs()
                )
                subprocess.run(
                    ["cmd", "/c", "rmdir", "/S", "/Q", resolved],
                    capture_output=True,
                    timeout=8,
                    **get_subprocess_kwargs()
                )
                if not os.path.exists(resolved):
                    return True, None
            except Exception as e2:
                last_err = e2

        # Nếu vẫn còn kẹt tiến trình trình duyệt cũ giữ khóa, giải phóng và thử lại
        if attempt == 0:
            _kill_orphaned_browsers_for_profile(resolved)
        time.sleep(0.4 * (attempt + 1))

    return (not os.path.exists(resolved)), str(last_err) if last_err else None


def _normalize_tiktok_id(raw_id: str) -> str:
    """Chuẩn hóa ID TikTok (bỏ khoảng trắng và dấu @ ở đầu). Trả rỗng nếu không hợp lệ."""
    cleaned = str(raw_id or "").strip().lstrip("@").strip()
    if not cleaned:
        return ""
    if any(ch in cleaned for ch in ("@", "|", "/", "\\", "\n", "\r", " ")):
        return ""
    return cleaned


def _extract_username_from_account_str(account_str: str) -> str:
    """Lấy username ở cột đầu tiên của chuỗi tài khoản (nếu không phải email)."""
    raw = str(account_str or "").strip()
    if not raw or "|" not in raw:
        return ""
    line = next((ln.strip() for ln in raw.splitlines() if "|" in ln), "")
    if not line:
        return ""
    first = line.split("|", 1)[0].strip().lstrip("@")
    if not first or "@" in first:
        return ""
    return first


def _replace_account_str_username(account_str: str, new_tiktok_id: str) -> str:
    """
    Cập nhật trường username (cột 0) trong chuỗi tài khoản sang ID TikTok mới nhất
    mà vẫn giữ nguyên 100% mật khẩu, Hotmail, 2FA và các trường phía sau.
    Trả về bản sao chuỗi mới (không đột biến dữ liệu gốc).
    """
    clean_id = _normalize_tiktok_id(new_tiktok_id)
    raw = str(account_str or "")
    if not clean_id or not raw.strip() or "|" not in raw:
        return raw

    lines = raw.splitlines()
    updated_lines = []
    replaced = False
    for ln in lines:
        if not replaced and "|" in ln:
            parts = ln.split("|")
            first = parts[0].strip()
            # Chỉ thay cột 0 nếu cột 0 là username (không phải email dạng abc@hotmail.com)
            if "@" not in first:
                parts[0] = clean_id
                updated_lines.append("|".join(parts))
                replaced = True
                continue
        updated_lines.append(ln)
    return "\n".join(updated_lines)


@contextmanager
def _profiles_file_lock(profiles_file: str = PROFILES_FILE):
    """Khóa liên tiến trình (macOS/Linux + Windows) để tránh ghi đè profiles.json."""
    lock_path = f"{profiles_file}.lock"
    os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)
    lf = None
    try:
        lf = open(lock_path, "a+", encoding="utf-8")
        if sys.platform != "win32":
            import fcntl
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        else:
            import msvcrt
            lf.seek(0)
            try:
                msvcrt.locking(lf.fileno(), msvcrt.LK_LOCK, 1)
            except Exception:
                pass
        yield
    finally:
        if lf is not None:
            try:
                if sys.platform != "win32":
                    import fcntl
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                else:
                    import msvcrt
                    lf.seek(0)
                    msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)
            except Exception:
                pass
            try:
                lf.close()
            except Exception:
                pass


def _atomic_write_json(target_path: str, payload):
    """Ghi file JSON an toàn theo kiểu atomic (write temp -> os.replace)."""
    tmp_path = f"{target_path}.tmp.{os.getpid()}.{int(time.time() * 1000)}"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, target_path)


def _build_requests_proxies(proxy_str: str) -> dict | None:
    """Chuyển chuỗi proxy của profile thành dict proxies chuẩn cho requests (hỗ trợ HTTP/HTTPS/SOCKS5)."""
    if not proxy_str or not str(proxy_str).strip():
        return None
    from proxy_bridge import parse_proxy
    cfg = parse_proxy(proxy_str)
    if not cfg:
        return None
    server = cfg["server"]
    if server.startswith("socks5://"):
        server = "socks5h://" + server[len("socks5://"):]
    u = cfg.get("username", "")
    p = cfg.get("password", "")
    if u and p and "://" in server:
        scheme, rest = server.split("://", 1)
        proxy_url = f"{scheme}://{u}:{p}@{rest}"
    else:
        proxy_url = server
    return {"http": proxy_url, "https": proxy_url}


def _read_tiktok_cookies_snapshot(profile_dir: str) -> dict:
    """
    Đọc cookie TikTok từ bản sao tạm của cookies.sqlite (+ WAL/SHM).
    An toàn tuyệt đối ngay cả khi trình duyệt Camoufox của profile đó đang chạy.
    """
    resolved = _resolve_profile_path(profile_dir)
    ck_path = os.path.join(resolved, "cookies.sqlite")
    if not os.path.exists(ck_path):
        return {}

    tmp_dir = tempfile.mkdtemp(prefix="tt_ck_snap_")
    cookies = {}
    try:
        dst = os.path.join(tmp_dir, "cookies.sqlite")
        shutil.copy2(ck_path, dst)
        for ext in ("-wal", "-shm"):
            src_ext = ck_path + ext
            if os.path.exists(src_ext):
                try:
                    shutil.copy2(src_ext, dst + ext)
                except Exception:
                    pass
        conn = sqlite3.connect(dst, timeout=5)
        try:
            rows = conn.execute(
                "SELECT name, value FROM moz_cookies WHERE host LIKE '%tiktok.com%'"
            ).fetchall()
            for name, val in rows:
                if name and val is not None:
                    cookies[name] = val
        finally:
            conn.close()
    except Exception:
        return {}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return cookies


def fetch_live_tiktok_identity(profile_dir: str, proxy_str: str = "", timeout: int = 15) -> dict:
    """
    Lấy ID TikTok (@username) và tên hiển thị (nickname) mới nhất trực tiếp từ phiên đăng nhập
    của profile qua chính proxy của profile đó (không cần mở cửa sổ trình duyệt).
    """
    cookies = _read_tiktok_cookies_snapshot(profile_dir)
    if not any(k in cookies for k in ("sessionid", "sessionid_ss", "sid_tt")):
        return {
            "ok": False,
            "status": "not_logged_in",
            "tiktok_id": "",
            "tiktok_nickname": "",
            "msg": "Profile chưa đăng nhập TikTok"
        }

    proxies = _build_requests_proxies(proxy_str)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:135.0) Gecko/20100101 Firefox/135.0",
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://www.tiktok.com/",
    }

    try:
        resp = requests.get(
            "https://www.tiktok.com/passport/web/account/info/?aid=1459",
            cookies=cookies,
            headers=headers,
            proxies=proxies,
            timeout=timeout,
        )
        if resp.status_code != 200:
            return {
                "ok": False,
                "status": "http_error",
                "tiktok_id": "",
                "tiktok_nickname": "",
                "msg": f"TikTok trả về HTTP {resp.status_code}"
            }
        payload = resp.json()
        data = payload.get("data") or {}
        if payload.get("message") != "success" or not data.get("username"):
            err_msg = data.get("description") or payload.get("message") or "Phiên đăng nhập đã hết hạn"
            return {
                "ok": False,
                "status": "session_expired",
                "tiktok_id": "",
                "tiktok_nickname": "",
                "msg": str(err_msg)
            }

        tiktok_id = _normalize_tiktok_id(data.get("username", ""))
        nickname = str(data.get("screen_name") or "").strip()
        user_id_str = str(data.get("user_id_str") or data.get("user_id") or "").strip()

        if not tiktok_id:
            return {
                "ok": False,
                "status": "invalid_id",
                "tiktok_id": "",
                "tiktok_nickname": "",
                "msg": "Không trích xuất được ID TikTok hợp lệ"
            }

        # Lấy thêm tên hiển thị (nickname) mới nhất từ trang hồ sơ công khai (best-effort)
        try:
            prof_resp = requests.get(
                f"https://www.tiktok.com/@{tiktok_id}",
                cookies=cookies,
                headers={
                    "User-Agent": headers["User-Agent"],
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Referer": "https://www.tiktok.com/",
                },
                proxies=proxies,
                timeout=min(10, timeout),
            )
            if prof_resp.status_code == 200:
                m = re.search(
                    r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>',
                    prof_resp.text,
                    re.DOTALL,
                )
                if m:
                    rehyd = json.loads(m.group(1))
                    u_info = (
                        rehyd.get("__DEFAULT_SCOPE__", {})
                        .get("webapp.user-detail", {})
                        .get("userInfo", {})
                        .get("user", {})
                    )
                    live_nick = str(u_info.get("nickname") or "").strip()
                    if live_nick:
                        nickname = live_nick
                    live_uid = _normalize_tiktok_id(u_info.get("uniqueId", ""))
                    if live_uid:
                        tiktok_id = live_uid
        except Exception:
            pass

        return {
            "ok": True,
            "status": "synced",
            "tiktok_id": tiktok_id,
            "tiktok_nickname": nickname,
            "user_id": user_id_str,
            "msg": f"@{tiktok_id}"
        }
    except Exception as e:
        return {
            "ok": False,
            "status": "network_error",
            "tiktok_id": "",
            "tiktok_nickname": "",
            "msg": f"Lỗi kết nối khi lấy ID TikTok: {e}"
        }


def sync_tiktok_id_in_channels_db(profile_dir: str, profile_name: str, new_tiktok_id: str):
    """Đồng bộ cột tiktok_user trong bảng channels (tiktok_bot_system.db) cho các kênh gắn profile này."""
    clean_id = _normalize_tiktok_id(new_tiktok_id)
    if not clean_id or not os.path.exists(BOT_DB_PATH):
        return
    resolved_dir = os.path.normcase(_resolve_profile_path(profile_dir)) if profile_dir else ""
    try:
        conn = sqlite3.connect(BOT_DB_PATH, timeout=5)
        try:
            cur = conn.cursor()
            has_tbl = cur.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='channels'"
            ).fetchone()
            if not has_tbl:
                return
            rows = cur.execute("SELECT id, profile_dir, profile_name FROM channels").fetchall()
            new_handle = f"@{clean_id}"
            for ch_id, ch_dir, ch_name in rows:
                dir_match = bool(
                    resolved_dir and ch_dir and os.path.normcase(_resolve_profile_path(ch_dir)) == resolved_dir
                )
                name_match = bool(profile_name and ch_name and ch_name == profile_name)
                if dir_match or name_match:
                    cur.execute("UPDATE channels SET tiktok_user = ? WHERE id = ?", (new_handle, ch_id))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def update_tiktok_id_on_disk(
    profile_dir: str,
    new_tiktok_id: str,
    new_nickname: str = "",
    profiles_file: str = PROFILES_FILE,
) -> dict:
    """
    Cập nhật ID TikTok mới nhất trực tiếp vào profiles.json (an toàn đa tiến trình).
    Dùng cho browser_runner.py và post_manager.py khi người dùng đổi tên/ID trên trình duyệt.
    """
    clean_id = _normalize_tiktok_id(new_tiktok_id)
    if not clean_id:
        return {"ok": False, "changed": False, "msg": "ID TikTok không hợp lệ"}

    resolved_target = os.path.normcase(_resolve_profile_path(profile_dir))
    folder_id = os.path.basename(os.path.normpath(profile_dir))
    clean_nick = str(new_nickname or "").strip()

    with _profiles_file_lock(profiles_file):
        if not os.path.exists(profiles_file):
            return {"ok": False, "changed": False, "msg": "Không tìm thấy profiles.json"}
        try:
            with open(profiles_file, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            return {"ok": False, "changed": False, "msg": str(e)}

        matched = None
        for p in data:
            p_resolved = os.path.normcase(_resolve_profile_path(p.get("path", "")))
            if (p_resolved and p_resolved == resolved_target) or (p.get("id") and p.get("id") == folder_id):
                matched = p
                break

        if not matched:
            return {"ok": False, "changed": False, "msg": "Không tìm thấy profile khớp thư mục"}

        old_id = _normalize_tiktok_id(matched.get("tiktok_id", "")) or _extract_username_from_account_str(
            matched.get("account_str", "")
        )
        old_nick = str(matched.get("tiktok_nickname") or "").strip()
        new_acc_str = _replace_account_str_username(matched.get("account_str", ""), clean_id)
        changed = (
            old_id != clean_id
            or (bool(clean_nick) and old_nick != clean_nick)
            or new_acc_str != matched.get("account_str", "")
        )

        matched["tiktok_id"] = clean_id
        if clean_nick:
            matched["tiktok_nickname"] = clean_nick
        matched["tiktok_id_synced_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        matched["account_str"] = new_acc_str

        clean_list = []
        for p in data:
            cp = dict(p)
            cp.pop("proxy_expiry_info", None)
            clean_list.append(cp)

        _atomic_write_json(profiles_file, clean_list)
        sync_autologin_file(matched)
        sync_tiktok_id_in_channels_db(matched.get("path", ""), matched.get("name", ""), clean_id)

        return {
            "ok": True,
            "changed": changed,
            "profile_id": matched.get("id", ""),
            "profile_name": matched.get("name", ""),
            "old_id": old_id,
            "new_id": clean_id,
            "tiktok_nickname": matched.get("tiktok_nickname", ""),
        }


def sync_autologin_file(profile_data):
    try:
        p_path = _resolve_profile_path(profile_data.get("path", ""))
        if not p_path or not os.path.exists(p_path):
            return
        auto_login = profile_data.get("auto_login", False)
        auto_login_type = profile_data.get("auto_login_type", "tiktok")
        account_str = profile_data.get("account_str", "") or profile_data.get("notes", "")

        from auto_login import parse_account_string
        creds = parse_account_string(account_str)

        cfg_path = os.path.join(p_path, "autologin.json")
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump({
                "enabled": bool(auto_login),
                "type": auto_login_type,
                "account_str": account_str,
                "creds": creds
            }, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"Lỗi khi đồng bộ autologin.json: {e}")


class ProfileManager:
    def __init__(self, profiles_file=PROFILES_FILE, profiles_dir=PROFILES_DIR):
        self.profiles_file = _resolve_profile_path(profiles_file)
        self.profiles_dir = _resolve_profile_path(profiles_dir)
        self._last_mtime = 0.0
        os.makedirs(self.profiles_dir, exist_ok=True)
        self.profiles = self.load_profiles()

    def _current_file_mtime(self) -> float:
        try:
            return os.path.getmtime(self.profiles_file) if os.path.exists(self.profiles_file) else 0.0
        except Exception:
            return 0.0

    def reload_if_changed(self) -> bool:
        """Tự động nạp lại profiles.json nếu tiến trình trình duyệt vừa cập nhật ID TikTok trên đĩa."""
        cur_mtime = self._current_file_mtime()
        if cur_mtime > 0 and cur_mtime != self._last_mtime:
            self.profiles = self.load_profiles()
            return True
        return False

    def load_profiles(self):
        if not os.path.exists(self.profiles_file):
            self._last_mtime = 0.0
            return []
        try:
            with _profiles_file_lock(self.profiles_file):
                with open(self.profiles_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self._last_mtime = self._current_file_mtime()
            # Tự động đồng bộ và nâng cấp trường auto-login, proxy expiry, tiktok_id cho profile cũ
            for p in data:
                if "group" not in p or not p.get("group"):
                    p["group"] = "Mặc định"
                if "auto_login" not in p:
                    p["auto_login"] = False
                if "auto_login_type" not in p:
                    p["auto_login_type"] = "tiktok"
                if "account_str" not in p:
                    p["account_str"] = p.get("notes", "") if "|" in p.get("notes", "") else ""
                if "tiktok_id" not in p:
                    p["tiktok_id"] = _extract_username_from_account_str(p.get("account_str", ""))
                if "tiktok_nickname" not in p:
                    p["tiktok_nickname"] = ""
                if "tiktok_id_synced_at" not in p:
                    p["tiktok_id_synced_at"] = ""
                if "proxy_expiry_date" not in p:
                    p["proxy_expiry_date"] = ""
                p["proxy_expiry_info"] = get_proxy_expiry_info(p.get("proxy_expiry_date", ""))
                sync_autologin_file(p)
            return data
        except Exception:
            return []

    def save_profiles(self):
        # Tránh lưu trường động proxy_expiry_info vào JSON nếu muốn file gọn gàng
        clean_list = []
        for p in self.profiles:
            cp = dict(p)
            cp.pop("proxy_expiry_info", None)
            clean_list.append(cp)
        with _profiles_file_lock(self.profiles_file):
            _atomic_write_json(self.profiles_file, clean_list)
            self._last_mtime = self._current_file_mtime()

    def create_profile(
        self,
        name,
        group="Mặc định",
        os_type="windows",
        proxy="",
        start_url="https://browserleaks.com/ip",
        screen="1920x1080",
        locale="",
        block_images=False,
        block_webrtc=False,
        humanize=True,
        headless=False,
        disable_coop=False,
        canvas_noise=False,
        disable_ublock=False,
        addons="",
        notes="",
        auto_login=False,
        auto_login_type="tiktok",
        account_str="",
        proxy_expiry_date="",
        tiktok_id=""
    ):
        profile_id = str(uuid.uuid4())[:8]
        profile_dir_abs = os.path.join(self.profiles_dir, profile_id)
        os.makedirs(profile_dir_abs, exist_ok=True)
        try:
            rel_path = os.path.relpath(profile_dir_abs, BASE_DIR)
        except ValueError:
            rel_path = profile_dir_abs

        account_str_clean = account_str.strip() or (notes.strip() if "|" in notes else "")
        clean_tid = _normalize_tiktok_id(tiktok_id) or _extract_username_from_account_str(account_str_clean)
        if clean_tid:
            account_str_clean = _replace_account_str_username(account_str_clean, clean_tid)
        profile_data = {
            "id": profile_id,
            "name": name.strip() or f"Profile {profile_id}",
            "group": group.strip() or "Mặc định",
            "os": os_type,
            "proxy": proxy.strip(),
            "proxy_expiry_date": proxy_expiry_date.strip(),
            "start_url": start_url.strip() or "https://browserleaks.com/ip",
            "screen": screen.strip() or "1920x1080",
            "locale": locale.strip(),
            "block_images": bool(block_images),
            "block_webrtc": bool(block_webrtc),
            "humanize": bool(humanize),
            "headless": bool(headless),
            "disable_coop": bool(disable_coop),
            "canvas_noise": bool(canvas_noise),
            "disable_ublock": bool(disable_ublock),
            "addons": addons.strip(),
            "notes": notes.strip(),
            "auto_login": bool(auto_login),
            "auto_login_type": auto_login_type.strip() if auto_login_type else "tiktok",
            "account_str": account_str_clean,
            "tiktok_id": clean_tid,
            "tiktok_nickname": "",
            "tiktok_id_synced_at": "",
            "path": rel_path,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S")
        }
        profile_data["proxy_expiry_info"] = get_proxy_expiry_info(profile_data["proxy_expiry_date"])
        self.profiles.append(profile_data)
        self.save_profiles()
        sync_autologin_file(profile_data)
        return profile_data

    def clone_profile(self, profile_id):
        orig = self.get_profile(profile_id)
        if not orig:
            return None

        new_id = str(uuid.uuid4())[:8]
        new_dir_abs = os.path.join(self.profiles_dir, new_id)
        orig_dir_abs = _resolve_profile_path(orig.get("path", ""))

        # Sao chép thư mục dữ liệu cookie nếu có (bỏ qua file lock & cache2 dễ lỗi)
        if orig_dir_abs and os.path.exists(orig_dir_abs):
            try:
                shutil.copytree(
                    orig_dir_abs,
                    new_dir_abs,
                    ignore=shutil.ignore_patterns(
                        "parent.lock", ".parentlock", "lock",
                        "cache2", "Cache", "startupCache", "minidumps"
                    )
                )
            except Exception:
                os.makedirs(new_dir_abs, exist_ok=True)
        else:
            os.makedirs(new_dir_abs, exist_ok=True)

        try:
            rel_path = os.path.relpath(new_dir_abs, BASE_DIR)
        except ValueError:
            rel_path = new_dir_abs

        cloned = dict(orig)
        cloned["id"] = new_id
        cloned["name"] = f"{orig.get('name', 'Profile')} (Bản sao)"
        cloned["path"] = rel_path
        cloned["created_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        cloned["proxy_expiry_info"] = get_proxy_expiry_info(cloned.get("proxy_expiry_date", ""))

        self.profiles.append(cloned)
        self.save_profiles()
        sync_autologin_file(cloned)
        return cloned

    def update_profile(self, profile_id, **kwargs):
        self.reload_if_changed()
        for p in self.profiles:
            if p["id"] == profile_id:
                old_acc = p.get("account_str", "")
                for k, v in kwargs.items():
                    p[k] = v
                # Giữ đồng bộ giữa tiktok_id và cột 0 của account_str
                if "tiktok_id" in kwargs:
                    clean_id = _normalize_tiktok_id(kwargs.get("tiktok_id", ""))
                    p["tiktok_id"] = clean_id
                    if clean_id:
                        p["account_str"] = _replace_account_str_username(p.get("account_str", ""), clean_id)
                        sync_tiktok_id_in_channels_db(p.get("path", ""), p.get("name", ""), clean_id)
                elif "account_str" in kwargs and kwargs.get("account_str", "") != old_acc:
                    extracted = _extract_username_from_account_str(p.get("account_str", ""))
                    if extracted:
                        p["tiktok_id"] = extracted
                        sync_tiktok_id_in_channels_db(p.get("path", ""), p.get("name", ""), extracted)
                p["proxy_expiry_info"] = get_proxy_expiry_info(p.get("proxy_expiry_date", ""))
                self.save_profiles()
                sync_autologin_file(p)
                return p
        return None

    def update_profile_tiktok_id(self, profile_id: str, new_tiktok_id: str, new_nickname: str = "") -> dict:
        """Cập nhật ID TikTok (và tên hiển thị nếu có) cho 1 profile, đồng bộ luôn account_str & bảng kênh."""
        self.reload_if_changed()
        clean_id = _normalize_tiktok_id(new_tiktok_id)
        if not clean_id:
            return {"ok": False, "msg": "ID TikTok không hợp lệ (không chứa khoảng trắng, @, | hoặc /)."}

        clean_nick = str(new_nickname or "").strip()
        for p in self.profiles:
            if p["id"] == profile_id:
                old_id = _normalize_tiktok_id(p.get("tiktok_id", "")) or _extract_username_from_account_str(
                    p.get("account_str", "")
                )
                old_nick = str(p.get("tiktok_nickname") or "").strip()
                new_acc_str = _replace_account_str_username(p.get("account_str", ""), clean_id)
                changed = (
                    old_id != clean_id
                    or (bool(clean_nick) and old_nick != clean_nick)
                    or new_acc_str != p.get("account_str", "")
                )
                p["tiktok_id"] = clean_id
                if clean_nick:
                    p["tiktok_nickname"] = clean_nick
                p["tiktok_id_synced_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                p["account_str"] = new_acc_str
                self.save_profiles()
                sync_autologin_file(p)
                sync_tiktok_id_in_channels_db(p.get("path", ""), p.get("name", ""), clean_id)
                return {
                    "ok": True,
                    "changed": changed,
                    "profile_id": profile_id,
                    "profile_name": p.get("name", ""),
                    "old_id": old_id,
                    "new_id": clean_id,
                    "tiktok_nickname": p.get("tiktok_nickname", ""),
                    "msg": f"Đã lưu ID TikTok mới: @{clean_id}"
                }
        return {"ok": False, "msg": "Không tìm thấy profile."}

    def sync_profile_tiktok_id(self, profile_id: str) -> dict:
        """Đọc phiên đăng nhập hiện tại của profile để đồng bộ ID TikTok & tên mới nhất."""
        self.reload_if_changed()
        p = self.get_profile(profile_id)
        if not p:
            return {"ok": False, "status": "not_found", "profile_id": profile_id, "msg": "Không tìm thấy profile"}

        live = fetch_live_tiktok_identity(p.get("path", ""), p.get("proxy", ""))
        if not live.get("ok"):
            return {
                "ok": False,
                "status": live.get("status", "error"),
                "profile_id": profile_id,
                "profile_name": p.get("name", ""),
                "msg": live.get("msg", "Không thể lấy ID TikTok")
            }

        upd = self.update_profile_tiktok_id(
            profile_id,
            live["tiktok_id"],
            live.get("tiktok_nickname", ""),
        )
        upd["status"] = "updated" if upd.get("changed") else "unchanged"
        return upd

    def update_proxy_expiry(self, profile_id: str, expiry_date: str, apply_same_ip: bool = False) -> dict:
        """Cập nhật ngày hết hạn proxy cho profile chỉ định hoặc toàn bộ các profile có cùng IP host."""
        target_p = self.get_profile(profile_id)
        if not target_p:
            return {"success": False, "error": "Profile không tồn tại", "updated_count": 0}

        cleaned_date = expiry_date.strip()
        parsed = parse_proxy_expiry_date(cleaned_date)
        stored_date = parsed.strftime("%Y-%m-%d") if parsed else cleaned_date
        target_host = parse_proxy_host(target_p.get("proxy", ""))

        updated_count = 0
        for p in self.profiles:
            match = False
            if p["id"] == profile_id:
                match = True
            elif apply_same_ip and target_host and parse_proxy_host(p.get("proxy", "")) == target_host:
                match = True

            if match:
                p["proxy_expiry_date"] = stored_date
                p["proxy_expiry_info"] = get_proxy_expiry_info(stored_date)
                updated_count += 1

        self.save_profiles()
        return {
            "success": True,
            "updated_count": updated_count,
            "expiry_date": stored_date,
            "expiry_info": get_proxy_expiry_info(stored_date)
        }


    def delete_profile(self, profile_id, delete_data=True):
        for i, p in enumerate(self.profiles):
            if p["id"] == profile_id:
                if delete_data and p.get("path"):
                    ok, err = force_remove_tree(p["path"])
                    if not ok and err:
                        print(f"Lỗi khi xóa thư mục {p['path']}: {err}")
                del self.profiles[i]
                self.save_profiles()
                return True
        return False

    def get_profile(self, profile_id):
        for p in self.profiles:
            if p["id"] == profile_id:
                return p
        return None
