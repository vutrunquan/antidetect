import sys
import os

# Đảm bảo UTF-8 cho stdout/stderr trên Windows
if sys.stdout is not None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass
if sys.stderr is not None:
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass

import argparse
import time
import threading
import tempfile
from urllib.parse import urlparse
from camoufox.sync_api import Camoufox
from camoufox.fingerprints import Screen
from camoufox.addons import DefaultAddons
from proxy_bridge import parse_proxy, setup_camoufox_proxy
from platform_utils import allocate_grid_slot, release_grid_slot


def _cleanup_profile_locks(profile_dir: str):
    """Dọn dẹp file khóa cũ (.parentlock) nếu phiên trước bị tắt đột ngột."""
    for lock_name in (".parentlock", "lock", "parent.lock"):
        lp = os.path.join(profile_dir, lock_name)
        if os.path.exists(lp):
            try:
                os.remove(lp)
            except Exception:
                pass


def _stagger_concurrent_launch(min_gap_seconds: float = 1.8):
    """
    Giãn cách nhẹ giữa các tiến trình Camoufox khởi chạy cùng lúc
    để tránh xung đột AppKit/LaunchServices trên macOS hoặc khóa khởi tạo trên Windows.
    Chỉ khóa trong vài mili-giây khi đọc/ghi dấu thời gian nên không bao giờ gây treo.
    """
    stamp_path = os.path.join(tempfile.gettempdir(), "camoufox_multi_launch.stamp")
    lock_path = os.path.join(tempfile.gettempdir(), "camoufox_multi_launch.lock")
    wait_needed = 0.0

    try:
        if sys.platform != "win32":
            import fcntl
            with open(lock_path, "a+", encoding="utf-8") as lf:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
                try:
                    now = time.time()
                    last_ts = 0.0
                    if os.path.exists(stamp_path):
                        try:
                            with open(stamp_path, "r", encoding="utf-8") as sf:
                                last_ts = float((sf.read() or "0").strip())
                        except Exception:
                            last_ts = 0.0
                    scheduled = max(now, last_ts + min_gap_seconds)
                    wait_needed = max(0.0, scheduled - now)
                    with open(stamp_path, "w", encoding="utf-8") as sf:
                        sf.write(f"{scheduled:.3f}")
                finally:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        else:
            import msvcrt
            with open(lock_path, "a+", encoding="utf-8") as lf:
                lf.seek(0)
                msvcrt.locking(lf.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    now = time.time()
                    last_ts = 0.0
                    if os.path.exists(stamp_path):
                        try:
                            with open(stamp_path, "r", encoding="utf-8") as sf:
                                last_ts = float((sf.read() or "0").strip())
                        except Exception:
                            last_ts = 0.0
                    scheduled = max(now, last_ts + min_gap_seconds)
                    wait_needed = max(0.0, scheduled - now)
                    with open(stamp_path, "w", encoding="utf-8") as sf:
                        sf.write(f"{scheduled:.3f}")
                finally:
                    lf.seek(0)
                    msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)
    except Exception:
        wait_needed = 0.0

    if wait_needed > 0.05:
        print(f"[*] Chờ giãn cách khởi chạy song song {wait_needed:.1f}s để tránh xung đột phiên...")
        time.sleep(wait_needed)


def main():
    parser = argparse.ArgumentParser(description="Camoufox Standalone Profile Runner")
    parser.add_argument("--profile-dir", required=True, help="Thư mục lưu profile")
    parser.add_argument("--os", default="windows", choices=["windows", "macos", "linux"], help="Hệ điều hành giả lập")
    parser.add_argument("--proxy", default="", help="Chuỗi proxy")
    parser.add_argument("--url", default="https://browserleaks.com/ip", help="Trang web mở ban đầu")
    parser.add_argument("--screen", default="1920x1080", help="Độ phân giải màn hình")
    parser.add_argument("--locale", default="", help="Ngôn ngữ trình duyệt")
    parser.add_argument("--block-images", action="store_true", help="Chặn tải hình ảnh")
    parser.add_argument("--block-webrtc", action="store_true", help="Vô hiệu hóa WebRTC")
    parser.add_argument("--disable-humanize", action="store_true", help="Tắt giả lập rê chuột")
    parser.add_argument("--headless", action="store_true", help="Chạy ở chế độ ẩn ngầm")
    parser.add_argument("--disable-coop", action="store_true", help="Tắt COOP để tự động click Turnstile iframe")
    parser.add_argument("--canvas-noise", action="store_true", help="Bật chống vân tay Canvas")
    parser.add_argument("--disable-ublock", action="store_true", help="Tắt tiện ích uBlock Origin")
    parser.add_argument("--addons", default="", help="Đường dẫn thư mục tiện ích mở rộng Firefox")
    parser.add_argument("--auto-login", action="store_true", help="Kích hoạt tự động đăng nhập")
    parser.add_argument("--auto-login-type", default="tiktok", help="Loại nền tảng tự động đăng nhập (tiktok)")
    parser.add_argument("--grid-mode", default="", help="Chế độ chia lưới cửa sổ (4x4, 4x3, 5x3, 5x2, 3x2, off)")
    parser.add_argument("--win-x", type=int, default=None, help="Tọa độ X cửa sổ")
    parser.add_argument("--win-y", type=int, default=None, help="Tọa độ Y cửa sổ")
    parser.add_argument("--win-w", type=int, default=None, help="Chiều rộng cửa sổ")
    parser.add_argument("--win-h", type=int, default=None, help="Chiều cao cửa sổ")

    args = parser.parse_args()

    profile_dir = os.path.abspath(args.profile_dir)
    os.makedirs(profile_dir, exist_ok=True)

    _cleanup_profile_locks(profile_dir)

    proxy_cfg, bridge = setup_camoufox_proxy(args.proxy) if args.proxy else (None, None)
    has_proxy = proxy_cfg is not None

    print(f"[*] Khởi chạy Camoufox Profile: {profile_dir}")
    print(f"[*] OS Giả lập: {args.os}")
    print(f"[*] Proxy: {args.proxy if args.proxy else 'None (Mạng trực tiếp)'}")
    if bridge:
        print(f"[*] Kích hoạt Cầu nối SOCKS5 -> HTTP Cục bộ: {proxy_cfg['server']}")
    print(f"[*] Màn hình: {args.screen}")
    print(f"[*] URL ban đầu: {args.url}")

    # Bắt buộc tách instance độc lập (MOZ_NO_REMOTE=1 + -new-instance) để mở nhiều profile cùng lúc trên macOS & Windows
    launch_env = dict(os.environ)
    launch_env["MOZ_NO_REMOTE"] = "1"

    camoufox_kwargs = {
        "headless": args.headless,
        "os": args.os,
        "persistent_context": True,
        "user_data_dir": profile_dir,
        "humanize": not args.disable_humanize,
        "block_images": args.block_images,
        "block_webrtc": args.block_webrtc,
        "disable_coop": args.disable_coop,
        "canvas_noise": args.canvas_noise,
        "i_know_what_im_doing": True,
        "timeout": 120000,  # Cho phép tối đa 120s khi mở đồng thời nhiều profile (mặc định Playwright chỉ 30s)
        "args": ["-new-instance"],
        "env": launch_env,
    }

    # Quản lý tiện ích mở rộng (uBlock Origin mặc định)
    if args.disable_ublock:
        camoufox_kwargs["exclude_addons"] = [DefaultAddons.UBO]

    if args.addons.strip() and os.path.isdir(args.addons.strip()):
        camoufox_kwargs["addons"] = [args.addons.strip()]

    # Cấu hình kích thước màn hình
    if args.screen and "x" in args.screen:
        try:
            w, h = map(int, args.screen.lower().split("x"))
            camoufox_kwargs["screen"] = Screen(max_width=w, max_height=h)
        except Exception:
            pass

    # Tự động chia lưới cửa sổ (10-16 profile hiển thị cùng lúc trên 1 màn hình)
    profile_slot_key = os.path.basename(os.path.normpath(profile_dir)) or profile_dir
    allocated_grid = None
    if not args.headless:
        if args.win_w and args.win_h and args.win_x is not None and args.win_y is not None:
            camoufox_kwargs["window"] = (int(args.win_w), int(args.win_h))
            camoufox_kwargs["config"] = {
                **camoufox_kwargs.get("config", {}),
                "window.screenX": int(args.win_x),
                "window.screenY": int(args.win_y),
            }
            print(f"[*] Bố cục cửa sổ chỉ định: x={args.win_x}, y={args.win_y}, {args.win_w}x{args.win_h}")
        else:
            allocated_grid = allocate_grid_slot(profile_slot_key, grid_mode=(args.grid_mode or None), owner_pid=os.getpid())
            if allocated_grid:
                camoufox_kwargs["window"] = (allocated_grid["w"], allocated_grid["h"])
                camoufox_kwargs["config"] = {
                    **camoufox_kwargs.get("config", {}),
                    "window.screenX": allocated_grid["x"],
                    "window.screenY": allocated_grid["y"],
                }
                print(
                    f"[*] Tự động xếp lưới {allocated_grid['label']} — Ô #{allocated_grid['slot'] + 1}/{allocated_grid['capacity']} "
                    f"(x={allocated_grid['x']}, y={allocated_grid['y']}, {allocated_grid['w']}x{allocated_grid['h']})"
                )

    # Cấu hình ngôn ngữ
    if args.locale.strip():
        camoufox_kwargs["locale"] = args.locale.strip()

    # Cấu hình Proxy & GeoIP
    if has_proxy:
        camoufox_kwargs["proxy"] = proxy_cfg
        camoufox_kwargs["geoip"] = True

    # Đọc cấu hình Auto-Login nếu có trong profile
    autologin_file = os.path.join(profile_dir, "autologin.json")
    autologin_cfg = None
    if os.path.exists(autologin_file):
        try:
            import json
            with open(autologin_file, "r", encoding="utf-8") as f:
                autologin_cfg = json.load(f)
        except Exception:
            pass

    should_auto_login = args.auto_login or (autologin_cfg and autologin_cfg.get("enabled"))
    app_type = (autologin_cfg.get("type") if autologin_cfg else None) or args.auto_login_type or "tiktok"

    def run_browser_session(kwargs):
        with Camoufox(**kwargs) as context:
            page = context.pages[0] if context.pages else context.new_page()

            target_url = args.url.strip() if args.url.strip() else "https://www.tiktok.com"

            if should_auto_login and autologin_cfg and autologin_cfg.get("creds"):
                print(f"[*] Kích hoạt tự động đăng nhập {app_type.upper()}...")
                try:
                    from auto_login import auto_login_tiktok
                    if app_type.lower() == "tiktok":
                        auto_login_tiktok(page, autologin_cfg["creds"], target_url=target_url, logger=print)
                except Exception as e:
                    print(f"[!] Lỗi khi tự động đăng nhập: {e}")

            # Đảm bảo sau khi xử lý (hoặc nếu đã đăng nhập từ trước), trình duyệt luôn mở target_url thay vì đứng im ở about:blank
            if page.url == "about:blank" or not page.url:
                try:
                    print(f"[*] Điều hướng tới trang web: {target_url}")
                    page.goto(target_url, timeout=60000, wait_until="domcontentloaded")
                except Exception as e:
                    print(f"[!] Không thể tải ngay URL ({target_url}): {e}")

            print("[*] Trình duyệt đang hoạt động. Giữ cửa sổ mở không giới hạn thời gian...")

            browser_closed = threading.Event()
            last_synced = {"id": "", "nick": ""}

            def _sync_tiktok_id_once(quiet=True):
                try:
                    from profile_manager import fetch_live_tiktok_identity, update_tiktok_id_on_disk
                    live = fetch_live_tiktok_identity(profile_dir, args.proxy or "", timeout=12)
                    if live.get("ok") and live.get("tiktok_id"):
                        tid = live["tiktok_id"]
                        tnick = live.get("tiktok_nickname", "")
                        if tid != last_synced["id"] or (tnick and tnick != last_synced["nick"]):
                            res = update_tiktok_id_on_disk(profile_dir, tid, tnick)
                            last_synced["id"] = tid
                            last_synced["nick"] = tnick
                            if res.get("changed"):
                                print(f"[✓] Đã tự động cập nhật ID TikTok mới nhất: @{tid}" + (f" ({tnick})" if tnick else ""))
                except Exception as e:
                    if not quiet:
                        print(f"[!] Không thể đồng bộ ID TikTok tự động: {e}")

            def _background_id_watcher():
                # Chờ 8s sau khi mở để trang/cookie ổn định, sau đó kiểm tra định kỳ mỗi 25s
                if browser_closed.wait(8):
                    return
                _sync_tiktok_id_once(quiet=True)
                while not browser_closed.wait(25):
                    _sync_tiktok_id_once(quiet=True)

            threading.Thread(target=_background_id_watcher, daemon=True).start()

            def on_close(_=None):
                browser_closed.set()

            context.on("close", on_close)

            while not browser_closed.is_set():
                try:
                    if len(context.pages) == 0:
                        time.sleep(1)
                        if len(context.pages) == 0:
                            print("[*] Người dùng đã đóng tất cả các tab. Thoát.")
                            browser_closed.set()
                            break
                    time.sleep(1)
                except Exception:
                    browser_closed.set()
                    break

        # Sau khi đóng trình duyệt (cookies.sqlite đã xả xong), đồng bộ lại 1 lần cuối
        try:
            from profile_manager import fetch_live_tiktok_identity, update_tiktok_id_on_disk
            live = fetch_live_tiktok_identity(profile_dir, args.proxy or "", timeout=12)
            if live.get("ok") and live.get("tiktok_id"):
                res = update_tiktok_id_on_disk(profile_dir, live["tiktok_id"], live.get("tiktok_nickname", ""))
                if res.get("changed"):
                    print(f"[✓] Đã lưu ID TikTok mới nhất khi đóng phiên: @{live['tiktok_id']}")
        except Exception:
            pass

    try:
        max_launch_attempts = 3
        for attempt in range(1, max_launch_attempts + 1):
            try:
                _cleanup_profile_locks(profile_dir)
                _stagger_concurrent_launch(min_gap_seconds=1.8)
                run_browser_session(camoufox_kwargs)
                break
            except Exception as e:
                err_str = str(e)
                is_geoip_err = (
                    "Failed to get IP address" in err_str
                    or "BadStatusLine" in err_str
                    or "geoip" in err_str.lower()
                )
                is_launch_race = (
                    "Failed to launch the browser process" in err_str
                    or "exitCode=0" in err_str
                    or "process did exit" in err_str
                )
                if is_geoip_err and camoufox_kwargs.get("geoip"):
                    print(f"[!] Lỗi định vị GeoIP qua proxy ({e}). Đang khởi động lại trình duyệt ở chế độ an toàn...", file=sys.stderr)
                    camoufox_kwargs["geoip"] = False
                    continue
                if is_launch_race and attempt < max_launch_attempts:
                    backoff = 2.0 * attempt
                    print(f"[!] Phiên trình duyệt vừa khởi động bị thoát sớm (lần {attempt}/{max_launch_attempts}), tự động thử lại sau {backoff:.0f}s...", file=sys.stderr)
                    time.sleep(backoff)
                    continue
                raise
    except Exception as e:
        print(f"[!] Lỗi khi chạy Camoufox: {e}", file=sys.stderr)
        sys.exit(1)
    finally:
        if allocated_grid:
            release_grid_slot(profile_slot_key)
        if bridge:
            bridge.stop()

    print("[*] Profile đã đóng hoàn tất.")

if __name__ == "__main__":
    main()
