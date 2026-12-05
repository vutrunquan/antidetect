import os
import sys
import json
import shutil
import platform
import subprocess

IS_WIN = platform.system() == "Windows"
IS_MAC = platform.system() == "Darwin"

def get_base_dir() -> str:
    """
    Lấy thư mục gốc thực tế nơi đặt file chạy (.exe trên Win hoặc .app trên Mac)
    để lưu trữ bền vững config.json, SQLite DB, và thư mục profiles/.
    """
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(sys.executable)
        if IS_MAC and ".app/Contents/MacOS" in exe_dir:
            return os.path.abspath(os.path.join(exe_dir, "../../.."))
        return exe_dir
    return os.path.dirname(os.path.abspath(__file__))

BASE_DIR = get_base_dir()

# Đảm bảo các thư mục dữ liệu luôn tồn tại
for folder in ["profiles", "safe_bgm", "downloads", "bin"]:
    os.makedirs(os.path.join(BASE_DIR, folder), exist_ok=True)

def get_binary_path(bin_name: str) -> str:
    """Tìm ffmpeg/ffprobe trong thư mục ./bin trước, nếu không có mới tìm trong PATH hệ thống hoặc Homebrew."""
    ext = ".exe" if IS_WIN else ""
    local_bin = os.path.join(BASE_DIR, "bin", f"{bin_name}{ext}")
    if os.path.exists(local_bin) and os.access(local_bin, os.X_OK):
        return local_bin

    sys_bin = shutil.which(bin_name)
    if sys_bin:
        return sys_bin

    # Kiểm tra các đường dẫn quen thuộc trên macOS
    if IS_MAC:
        for common_mac_dir in ["/opt/homebrew/bin", "/usr/local/bin"]:
            candidate = os.path.join(common_mac_dir, f"{bin_name}{ext}")
            if os.path.exists(candidate) and os.access(candidate, os.X_OK):
                return candidate

    return local_bin if os.path.exists(local_bin) else f"{bin_name}{ext}"

FFMPEG_BIN = get_binary_path("ffmpeg")
FFPROBE_BIN = get_binary_path("ffprobe")

# Phím tắt chọn tất cả và dán văn bản theo hệ điều hành
SELECT_ALL_SHORTCUT = "Meta+a" if IS_MAC else "Control+a"
PASTE_SHORTCUT = "Meta+v" if IS_MAC else "Control+v"

def get_subprocess_kwargs() -> dict:
    """Chặn cửa sổ CMD đen nhấp nháy khi gọi FFmpeg/FFprobe trên Windows."""
    kwargs = {}
    if IS_WIN and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return kwargs

def detect_best_video_encoder() -> list[str]:
    """
    Tự động chọn phần cứng tăng tốc render 4K:
    - macOS: Apple Silicon / Intel VideoToolbox (h264_videotoolbox)
    - Windows: NVIDIA NVENC (h264_nvenc) nếu có card rời, ngược lại dùng CPU (libx264)
    """
    try:
        res = subprocess.run(
            [FFMPEG_BIN, "-encoders"],
            capture_output=True,
            text=True,
            **get_subprocess_kwargs()
        )
        encoders_out = res.stdout

        if IS_MAC and "h264_videotoolbox" in encoders_out:
            return ["-c:v", "h264_videotoolbox", "-b:v", "18M"]

        if IS_WIN and "h264_nvenc" in encoders_out:
            test_nvenc = subprocess.run(
                [
                    FFMPEG_BIN, "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.1",
                    "-c:v", "h264_nvenc", "-f", "null", "-"
                ],
                capture_output=True,
                **get_subprocess_kwargs()
            )
            if test_nvenc.returncode == 0:
                return ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "20"]
    except Exception:
        pass

    return ["-c:v", "libx264", "-preset", "fast", "-crf", "20"]

CONFIG_PATH = os.path.join(BASE_DIR, "config.json")

_CAFFEINATE_PROC = None

def set_keep_awake(enable: bool = True):
    """
    Chống hệ điều hành rơi vào trạng thái Sleep/Standby khi chạy lịch đăng ngầm.
    - macOS: Chạy ngầm 'caffeinate' giữ máy thức.
    - Windows: Gọi API kernel32 SetThreadExecutionState.
    """
    global _CAFFEINATE_PROC
    try:
        if IS_WIN:
            import ctypes
            ES_CONTINUOUS = 0x80000000
            ES_SYSTEM_REQUIRED = 0x00000001
            ES_AWAYMODE_REQUIRED = 0x00000040
            if enable:
                ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED)
            else:
                ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
        elif IS_MAC:
            if enable:
                if _CAFFEINATE_PROC is None or _CAFFEINATE_PROC.poll() is not None:
                    _CAFFEINATE_PROC = subprocess.Popen(
                        ["caffeinate", "-d", "-i", "-m", "-u"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL
                    )
            else:
                if _CAFFEINATE_PROC and _CAFFEINATE_PROC.poll() is None:
                    _CAFFEINATE_PROC.terminate()
                    _CAFFEINATE_PROC = None
        return enable
    except Exception:
        return False

def load_config() -> dict:
    default_cfg = {
        "telegram_bot_token": "",
        "telegram_chat_id": "",
        "report_telegram_bot_token": "",
        "report_telegram_chat_id": "",
        "report_daily_time": "22:30",
        "report_auto_daily_enabled": True,
        "gemini_api_key": "",
        "scan_interval_seconds": 600,
        "window_grid_mode": "4x4",
        "max_concurrent_auto_posts": 2,
    }
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                default_cfg.update(json.load(f))
        except Exception:
            pass
    return default_cfg

def save_config(cfg: dict):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=4, ensure_ascii=False)


# ================= MULTI-WINDOW GRID TILING (10-16 PROFILES) =================
WINDOW_GRID_PRESETS = {
    "4x4": {"cols": 4, "rows": 4, "label": "Lưới 4×4 (16 cửa sổ)"},
    "4x3": {"cols": 4, "rows": 3, "label": "Lưới 4×3 (12 cửa sổ)"},
    "5x3": {"cols": 5, "rows": 3, "label": "Lưới 5×3 (15 cửa sổ)"},
    "5x2": {"cols": 5, "rows": 2, "label": "Lưới 5×2 (10 cửa sổ)"},
    "3x2": {"cols": 3, "rows": 2, "label": "Lưới 3×2 (6 cửa sổ)"},
    "off": {"cols": 0, "rows": 0, "label": "Tự do (Không chia lưới)"},
}


def get_primary_screen_workarea() -> tuple[int, int, int, int]:
    """
    Tự động đo vùng làm việc khả dụng (x, y, width, height) trên màn hình chính
    (đã trừ thanh menu macOS / taskbar Windows) để chia lưới cửa sổ không bị tràn màn hình.
    """
    mon_x, mon_y, mon_w, mon_h = 0, 0, 1920, 1080
    try:
        import screeninfo
        monitors = screeninfo.get_monitors()
        if monitors:
            primary = next((m for m in monitors if getattr(m, "is_primary", False)), monitors[0])
            mon_x = int(getattr(primary, "x", 0) or 0)
            mon_y = int(getattr(primary, "y", 0) or 0)
            mon_w = int(getattr(primary, "width", 1920) or 1920)
            mon_h = int(getattr(primary, "height", 1080) or 1080)
    except Exception:
        pass

    top_pad = 28 if IS_MAC else 0
    bottom_pad = 48
    work_x = mon_x
    work_y = mon_y + top_pad
    work_w = max(800, mon_w)
    work_h = max(600, mon_h - top_pad - bottom_pad)
    return work_x, work_y, work_w, work_h


def compute_grid_window_rect(slot_index: int, grid_mode: str | None = None) -> dict | None:
    """
    Tính tọa độ & kích thước chính xác (x, y, w, h) cho cửa sổ thứ `slot_index` theo chế độ lưới.
    Tự động tính tới chiều rộng tối thiểu 500px của Firefox/Camoufox để không cửa sổ nào tràn mép phải.
    """
    mode = (grid_mode or load_config().get("window_grid_mode") or "4x4").strip().lower()
    preset = WINDOW_GRID_PRESETS.get(mode)
    if not preset or mode == "off" or preset["cols"] <= 0 or preset["rows"] <= 0:
        return None

    cols = preset["cols"]
    rows = preset["rows"]
    capacity = cols * rows
    slot = int(slot_index) % capacity
    col = slot % cols
    row = slot // cols

    work_x, work_y, work_w, work_h = get_primary_screen_workarea()

    raw_cell_w = work_w // cols
    # Firefox/Camoufox trên macOS & Windows có min-width thực tế ~500px
    eff_w = min(work_w, max(500, raw_cell_w))
    eff_h = max(220, work_h // rows)

    if cols > 1:
        max_x_span = max(0, work_w - eff_w)
        x = work_x + int(round(col * max_x_span / (cols - 1)))
    else:
        x = work_x

    if rows > 1:
        max_y_span = max(0, work_h - eff_h)
        y = work_y + int(round(row * max_y_span / (rows - 1)))
    else:
        y = work_y

    return {
        "mode": mode,
        "label": preset["label"],
        "cols": cols,
        "rows": rows,
        "capacity": capacity,
        "slot": slot,
        "x": x,
        "y": y,
        "w": eff_w,
        "h": eff_h,
    }


def _grid_slots_file() -> str:
    import tempfile
    return os.path.join(tempfile.gettempdir(), "camoufox_grid_slots.json")


def _pid_is_alive(pid: int) -> bool:
    if not pid or int(pid) <= 0:
        return False
    try:
        import psutil
        return psutil.pid_exists(int(pid))
    except Exception:
        try:
            os.kill(int(pid), 0)
            return True
        except Exception:
            return False


def allocate_grid_slot(profile_key: str, grid_mode: str | None = None, owner_pid: int | None = None) -> dict | None:
    """
    Cấp phát 1 ô lưới trống (0 .. cols*rows-1) an toàn liên tiến trình cho profile.
    Tự động thu hồi các ô của tiến trình đã tắt để luôn xếp gọn từ góc trên-trái.
    """
    mode = (grid_mode or load_config().get("window_grid_mode") or "4x4").strip().lower()
    preset = WINDOW_GRID_PRESETS.get(mode)
    if not preset or mode == "off" or preset["cols"] <= 0 or preset["rows"] <= 0:
        return None

    capacity = preset["cols"] * preset["rows"]
    slots_path = _grid_slots_file()
    lock_path = slots_path + ".lock"
    pid_val = int(owner_pid or os.getpid())
    key_str = str(profile_key or f"pid_{pid_val}")

    lf = None
    try:
        lf = open(lock_path, "a+", encoding="utf-8")
        if not IS_WIN:
            import fcntl
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        else:
            import msvcrt
            lf.seek(0)
            try:
                msvcrt.locking(lf.fileno(), msvcrt.LK_LOCK, 1)
            except Exception:
                pass

        state = {}
        if os.path.exists(slots_path):
            try:
                with open(slots_path, "r", encoding="utf-8") as f:
                    state = json.load(f)
            except Exception:
                state = {}

        # Dọn các slot mà tiến trình giữ đã thoát (hoặc giữ quá 12 giờ)
        import time as _t
        now_ts = _t.time()
        alive_state = {}
        existing_slot = None
        for s_idx_str, info in state.items():
            try:
                s_idx = int(s_idx_str)
            except Exception:
                continue
            if not isinstance(info, dict):
                continue
            info_pid = int(info.get("pid") or 0)
            info_ts = float(info.get("ts") or 0)
            if (now_ts - info_ts) > 43200:
                continue
            if info_pid and not _pid_is_alive(info_pid):
                continue
            if info.get("profile_key") == key_str and 0 <= s_idx < capacity:
                existing_slot = s_idx
            alive_state[str(s_idx)] = info

        if existing_slot is not None:
            chosen = existing_slot
        else:
            used = {int(k) for k in alive_state.keys()}
            free_slots = [i for i in range(capacity) if i not in used]
            if free_slots:
                chosen = free_slots[0]
            else:
                # Đã kín hết ô -> quay vòng theo thứ tự cũ nhất
                chosen = len(alive_state) % capacity

        alive_state[str(chosen)] = {
            "profile_key": key_str,
            "pid": pid_val,
            "ts": now_ts,
        }
        with open(slots_path, "w", encoding="utf-8") as f:
            json.dump(alive_state, f, ensure_ascii=False)

        return compute_grid_window_rect(chosen, grid_mode=mode)
    except Exception:
        return compute_grid_window_rect(0, grid_mode=mode)
    finally:
        if lf is not None:
            try:
                if not IS_WIN:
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


def release_grid_slot(profile_key: str):
    """Giải phóng ô lưới khi trình duyệt của profile đóng."""
    slots_path = _grid_slots_file()
    lock_path = slots_path + ".lock"
    key_str = str(profile_key or "")
    if not key_str or not os.path.exists(slots_path):
        return
    lf = None
    try:
        lf = open(lock_path, "a+", encoding="utf-8")
        if not IS_WIN:
            import fcntl
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        else:
            import msvcrt
            lf.seek(0)
            try:
                msvcrt.locking(lf.fileno(), msvcrt.LK_LOCK, 1)
            except Exception:
                pass
        with open(slots_path, "r", encoding="utf-8") as f:
            state = json.load(f)
        new_state = {k: v for k, v in state.items() if not (isinstance(v, dict) and v.get("profile_key") == key_str)}
        with open(slots_path, "w", encoding="utf-8") as f:
            json.dump(new_state, f, ensure_ascii=False)
    except Exception:
        pass
    finally:
        if lf is not None:
            try:
                if not IS_WIN:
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

