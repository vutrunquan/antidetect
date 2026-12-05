# -*- coding: utf-8 -*-
"""
video_remix_engine.py
=====================
Bộ Engine Auto-Edit & Chống Trùng Lặp TikTok Đa Tầng (SSMATool Style + FFmpeg Pipeline):
- 5 chế độ Auto-Edit chuyên nghiệp:
  1. `ssma_standard` (Khuyên dùng): Zoom ngẫu nhiên 1.04-1.07x + Crop lệch tâm + Cắt nhẹ đầu/đuôi
     + Đổi tốc độ 1.03-1.06x + Chỉnh màu/ánh sáng/hue + Nhiễu vi mô pixel (pHash bypass)
     + Đổi pitch/EQ âm thanh + Xóa sạch metadata + Giả lập Camera iPhone/Samsung (giữ chữ nguyên gốc).
  2. `ssma_frame`: Toàn bộ lớp của Chuẩn + Khung nền mờ nghệ thuật 94% (chống quét khung hình pHash
     ngay cả với video dọc 9:16, vẫn giữ nguyên chữ không lật ngược).
  3. `ssma_strong`: Lách sâu tối đa (Lật gương ngang hflip + Khung nền mờ 94% + Xoay vi mô + Cắt đầu/đuôi
     + Tốc độ 1.05-1.09x + Nhiễu pixel + EQ/pitch âm thanh + Mix nhạc nền sạch safe_bgm nhẹ).
  4. `light`: Edit nhẹ (Zoom 1.02-1.03x, chỉnh màu nhẹ, pitch âm thanh nhẹ, đổi metadata).
  5. `none`: Tắt Auto-Edit (chỉ đổi tỷ lệ khung hình nếu chọn).
- Tự động kích hoạt tăng tốc phần cứng GPU (VideoToolbox / NVENC / QSV / AMF) + fallback `libx264` an toàn.
- Bảo vệ video không âm thanh (silent video), video ngắn (< 8s) và đảm bảo kích thước chẵn chuẩn H.264.
"""

import os
import sys
import json
import uuid
import random
import subprocess
from datetime import datetime, timedelta, timezone

from platform_utils import BASE_DIR, FFMPEG_BIN, FFPROBE_BIN, get_subprocess_kwargs

SAFE_BGM_DIR = os.path.join(BASE_DIR, "safe_bgm")

# Tự động khởi tạo thư mục safe_bgm nếu chưa có
if not os.path.exists(SAFE_BGM_DIR):
    try:
        os.makedirs(SAFE_BGM_DIR, exist_ok=True)
        readme_bgm = os.path.join(SAFE_BGM_DIR, "README.md")
        if not os.path.exists(readme_bgm):
            with open(readme_bgm, "w", encoding="utf-8") as f:
                f.write(
                    "# 🎵 Thư mục Nhạc Nền Sạch (Safe BGM)\n\n"
                    "Thả các file nhạc nền không bản quyền định dạng `.mp3`, `.wav` hoặc `.m4a` vào đây.\n\n"
                    "### Cơ chế hoạt động:\n"
                    "Khi kích hoạt chế độ SSMATool Siêu Lách hoặc cứu hộ âm thanh:\n"
                    "1. Giữ nguyên khung hình video đã render chuẩn nét.\n"
                    "2. Hòa trộn thêm lớp nhạc nền sạch giúp video có chữ ký âm thanh hoàn toàn mới.\n"
                    "3. Vượt qua kiểm duyệt bản quyền & chống trùng lặp âm thanh TikTok!\n"
                )
    except Exception:
        pass


_CACHED_BEST_ENCODER = None


def detect_best_video_encoder():
    """Tự động phát hiện bộ mã hóa phần cứng tốt nhất để render siêu tốc (VideoToolbox / NVENC / QSV / AMF / CPU)."""
    global _CACHED_BEST_ENCODER
    if _CACHED_BEST_ENCODER is not None:
        return _CACHED_BEST_ENCODER

    candidates = []
    if sys.platform == "darwin":
        candidates.append(("h264_videotoolbox", ["-c:v", "h264_videotoolbox", "-b:v", "12M"]))

    candidates.extend([
        ("h264_nvenc", ["-c:v", "h264_nvenc", "-preset", "p4", "-b:v", "6M", "-maxrate", "8M", "-bufsize", "12M"]),
        ("h264_qsv", ["-c:v", "h264_qsv", "-preset", "veryfast", "-b:v", "6M"]),
        ("h264_amf", ["-c:v", "h264_amf", "-quality", "speed", "-b:v", "6M"]),
    ])

    for enc, args in candidates:
        try:
            cmd = [
                FFMPEG_BIN, "-y", "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.2",
                "-c:v", enc, "-pix_fmt", "yuv420p", "-f", "null", "-"
            ]
            res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **get_subprocess_kwargs())
            if res.returncode == 0:
                _CACHED_BEST_ENCODER = args
                return _CACHED_BEST_ENCODER
        except Exception:
            continue

    _CACHED_BEST_ENCODER = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "22"]
    return _CACHED_BEST_ENCODER


# Danh mục các tùy chọn cắt khung hình
CROP_OPTIONS = [
    {"id": "blur_9_16", "name": "📱 Dọc 9:16 - Nền Mờ Nghệ Thuật (Khuyên Dùng)"},
    {"id": "crop_9_16", "name": "✂️ Dọc 9:16 - Cắt Giữa Tâm (1080x1920)"},
    {"id": "crop_1_1", "name": "⏹️ Khung Vuông 1:1 (1080x1080)"},
    {"id": "crop_16_9", "name": "🖥️ Khung Ngang 16:9 (1920x1080)"},
    {"id": "original", "name": "🎬 Giữ nguyên tỷ lệ gốc"},
]

# Danh mục các chế độ Auto-Edit chống trùng lặp (SSMATool Style)
AUTO_EDIT_OPTIONS = [
    {
        "id": "ssma_standard",
        "name": "🛡️ SSMATool Chuẩn (Khuyên dùng - Giữ chữ, lách mạnh)",
        "desc": "Zoom ngẫu nhiên + cắt nhẹ đầu/đuôi + đổi tốc độ 1.03-1.06x + chỉnh màu/hue + nhiễu pixel pHash + đổi pitch/EQ âm thanh + giả lập Camera."
    },
    {
        "id": "ssma_frame",
        "name": "🖼️ SSMATool Khung Mờ Pro (Lách sâu - Không lật chữ)",
        "desc": "Toàn bộ lớp SSMATool Chuẩn + bo khung nền mờ nghệ thuật 94% cho cả video dọc + xoay vi mô nhẹ (an toàn cho video có phụ đề/chữ)."
    },
    {
        "id": "ssma_strong",
        "name": "🔥 SSMATool Siêu Lách (Lật gương + Khung mờ + Full)",
        "desc": "Chống trùng lặp tối đa: Lật gương ngang (hflip) + khung mờ 94% + cắt đầu/đuôi + tốc độ 1.05-1.09x + nhiễu pixel + pitch/EQ + mix nhạc safe_bgm nhẹ."
    },
    {
        "id": "ssma_crop_tb",
        "name": "✂️ Cắt Trên/Dưới 20% + Giữa 9:16 (Rõ nét - Giữ chữ)",
        "desc": "Cắt bỏ 10% viền trên + 10% viền dưới (tổng 20% chiều cao, loại sạch logo/viền cũ), đặt vừa vặn full chiều ngang ở chính giữa màn hình 1080x1920 trên nền mờ dịu mắt + đầy đủ lớp lách trùng lặp."
    },
    {
        "id": "light",
        "name": "✨ Edit Nhẹ (Giữ nét gốc tối đa)",
        "desc": "Zoom nhẹ 1.02-1.03x, tăng nét/màu nhẹ, đổi pitch âm thanh nhẹ và giả lập metadata Camera."
    },
    {
        "id": "none",
        "name": "🎞 Tắt Auto-Edit (Chỉ giữ gốc / cắt tỷ lệ)",
        "desc": "Không thay đổi tốc độ, màu sắc hay nhiễu ảnh; chỉ chuẩn hóa tỷ lệ khung hình nếu cần."
    },
]

MOBILE_CAMERA_PRESETS = [
    {"make": "Apple", "model": "iPhone 16 Pro Max", "encoder": "Apple QuickTime 18.1", "comment": "Mobile Camera Capture"},
    {"make": "Apple", "model": "iPhone 15 Pro Max", "encoder": "Apple QuickTime 17.5", "comment": "Mobile Camera Capture"},
    {"make": "Apple", "model": "iPhone 14 Pro", "encoder": "Apple QuickTime 17.2", "comment": "Mobile Camera Capture"},
    {"make": "Samsung", "model": "Galaxy S24 Ultra", "encoder": "Samsung Camera v14.1", "comment": "Mobile Camera Capture"},
    {"make": "Samsung", "model": "Galaxy S23 Ultra", "encoder": "Samsung Camera v13.1", "comment": "Mobile Camera Capture"},
]


def get_crop_options():
    return CROP_OPTIONS


def get_auto_edit_options():
    return AUTO_EDIT_OPTIONS


def _resolve_edit_profile(edit_mode: str, zoom_ratio: float | None = None, enable_audio_mod: bool = True) -> dict:
    """Sinh cấu hình thông số Auto-Edit ngẫu nhiên hóa theo từng chế độ SSMATool."""
    mode = (edit_mode or "ssma_standard").strip().lower()

    if mode == "none":
        return {
            "mode": "none",
            "hflip": False,
            "blur_frame": False,
            "zoom": 1.0,
            "offset_x": 0.0,
            "offset_y": 0.0,
            "rotate_rad": 0.0,
            "speed": 1.0,
            "trim_range": (0.0, 0.0),
            "brightness": 0.0,
            "contrast": 1.0,
            "saturation": 1.0,
            "gamma": 1.0,
            "hue": 0.0,
            "unsharp": 0.0,
            "noise": 0,
            "audio_mod": False,
            "pitch": 1.0,
            "eq_gain": 0.0,
            "volume": 1.0,
            "mix_bgm": False,
        }

    if mode == "light":
        return {
            "mode": "light",
            "hflip": False,
            "blur_frame": False,
            "zoom": round(zoom_ratio if (zoom_ratio and zoom_ratio > 1.0) else random.uniform(1.02, 1.035), 3),
            "offset_x": round(random.uniform(-0.008, 0.008), 4),
            "offset_y": round(random.uniform(-0.008, 0.008), 4),
            "rotate_rad": 0.0,
            "speed": 1.0,
            "trim_range": (0.0, 0.0),
            "brightness": round(random.uniform(-0.01, 0.015), 3),
            "contrast": round(random.uniform(1.01, 1.03), 3),
            "saturation": round(random.uniform(1.02, 1.05), 3),
            "gamma": round(random.uniform(0.99, 1.02), 3),
            "hue": round(random.uniform(-1.5, 1.5), 2),
            "unsharp": round(random.uniform(0.5, 0.75), 2),
            "noise": 0,
            "audio_mod": bool(enable_audio_mod),
            "pitch": round(random.uniform(1.015, 1.028), 4),
            "eq_gain": round(random.uniform(-1.2, 1.2), 2),
            "volume": round(random.uniform(1.01, 1.04), 3),
            "mix_bgm": False,
        }

    if mode == "ssma_strong":
        sign_rot = random.choice([-1, 1])
        return {
            "mode": "ssma_strong",
            "hflip": True,
            "blur_frame": True,
            "zoom": round(random.uniform(1.055, 1.085), 3),
            "offset_x": round(random.uniform(-0.018, 0.018), 4),
            "offset_y": round(random.uniform(-0.018, 0.018), 4),
            "rotate_rad": round(sign_rot * random.uniform(0.009, 0.016), 4),  # ~0.5° - 0.9°
            "speed": round(random.uniform(1.05, 1.085), 3),
            "trim_range": (0.35, 0.70),
            "brightness": round(random.uniform(-0.02, 0.025), 3),
            "contrast": round(random.uniform(1.03, 1.07), 3),
            "saturation": round(random.uniform(1.04, 1.11), 3),
            "gamma": round(random.uniform(0.98, 1.04), 3),
            "hue": round(random.uniform(-4.0, 4.0), 2),
            "unsharp": round(random.uniform(0.65, 0.95), 2),
            "noise": random.randint(4, 6),
            "audio_mod": bool(enable_audio_mod),
            "pitch": round(random.uniform(1.022, 1.042), 4),
            "eq_gain": round(random.uniform(-2.5, 2.5), 2),
            "volume": round(random.uniform(1.03, 1.08), 3),
            "mix_bgm": True,
        }

    if mode == "ssma_frame":
        sign_rot = random.choice([-1, 1])
        return {
            "mode": "ssma_frame",
            "hflip": False,
            "blur_frame": True,
            "zoom": round(random.uniform(1.04, 1.065), 3),
            "offset_x": round(random.uniform(-0.015, 0.015), 4),
            "offset_y": round(random.uniform(-0.015, 0.015), 4),
            "rotate_rad": round(sign_rot * random.uniform(0.006, 0.011), 4),  # ~0.35° - 0.65°
            "speed": round(random.uniform(1.035, 1.065), 3),
            "trim_range": (0.25, 0.55),
            "brightness": round(random.uniform(-0.018, 0.022), 3),
            "contrast": round(random.uniform(1.025, 1.06), 3),
            "saturation": round(random.uniform(1.04, 1.09), 3),
            "gamma": round(random.uniform(0.98, 1.03), 3),
            "hue": round(random.uniform(-3.0, 3.0), 2),
            "unsharp": round(random.uniform(0.6, 0.85), 2),
            "noise": random.randint(3, 5),
            "audio_mod": bool(enable_audio_mod),
            "pitch": round(random.uniform(1.018, 1.035), 4),
            "eq_gain": round(random.uniform(-2.0, 2.0), 2),
            "volume": round(random.uniform(1.02, 1.06), 3),
            "mix_bgm": False,
        }

    if mode == "ssma_crop_tb":
        return {
            "mode": "ssma_crop_tb",
            "hflip": False,
            "blur_frame": False,
            "crop_tb_pct": 0.10,  # Cắt 10% trên + 10% dưới = tổng 20% chiều cao video
            "zoom": 1.0,          # Không zoom ngang thêm để giữ toàn bộ nội dung rõ nét
            "offset_x": 0.0,
            "offset_y": 0.0,
            "rotate_rad": 0.0,
            "speed": round(random.uniform(1.03, 1.055), 3),
            "trim_range": (0.20, 0.45),
            "brightness": round(random.uniform(-0.012, 0.018), 3),
            "contrast": round(random.uniform(1.02, 1.05), 3),
            "saturation": round(random.uniform(1.03, 1.08), 3),
            "gamma": round(random.uniform(0.99, 1.025), 3),
            "hue": round(random.uniform(-2.0, 2.0), 2),
            "unsharp": round(random.uniform(0.55, 0.80), 2),
            "noise": random.randint(3, 4),
            "audio_mod": bool(enable_audio_mod),
            "pitch": round(random.uniform(1.016, 1.032), 4),
            "eq_gain": round(random.uniform(-1.6, 1.6), 2),
            "volume": round(random.uniform(1.02, 1.05), 3),
            "mix_bgm": False,
        }

    # Mặc định: ssma_standard (Chuẩn SSMATool — cân bằng giữa đẹp mắt và chống trùng lặp cực mạnh)
    return {
        "mode": "ssma_standard",
        "hflip": False,
        "blur_frame": False,
        "zoom": round(random.uniform(1.04, 1.07), 3),
        "offset_x": round(random.uniform(-0.014, 0.014), 4),
        "offset_y": round(random.uniform(-0.014, 0.014), 4),
        "rotate_rad": 0.0,
        "speed": round(random.uniform(1.03, 1.06), 3),
        "trim_range": (0.20, 0.45),
        "brightness": round(random.uniform(-0.015, 0.02), 3),
        "contrast": round(random.uniform(1.02, 1.055), 3),
        "saturation": round(random.uniform(1.03, 1.085), 3),
        "gamma": round(random.uniform(0.985, 1.025), 3),
        "hue": round(random.uniform(-2.5, 2.5), 2),
        "unsharp": round(random.uniform(0.55, 0.85), 2),
        "noise": random.randint(3, 5),
        "audio_mod": bool(enable_audio_mod),
        "pitch": round(random.uniform(1.018, 1.032), 4),
        "eq_gain": round(random.uniform(-1.8, 1.8), 2),
        "volume": round(random.uniform(1.02, 1.05), 3),
        "mix_bgm": False,
    }


def _pick_safe_bgm_file() -> str | None:
    if not os.path.exists(SAFE_BGM_DIR):
        return None
    files = [
        os.path.join(SAFE_BGM_DIR, f)
        for f in os.listdir(SAFE_BGM_DIR)
        if f.lower().endswith((".mp3", ".wav", ".m4a", ".aac"))
    ]
    return random.choice(files) if files else None


def _run_ffmpeg_with_fallback(cmd_builder, encoder_args: list[str], log) -> bool:
    """Chạy lệnh FFmpeg với GPU encoder; nếu GPU lỗi tự động fallback sang libx264."""
    attempts = [encoder_args]
    cpu_fallback = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "22"]
    if encoder_args[1] != "libx264":
        attempts.append(cpu_fallback)

    for idx, enc in enumerate(attempts):
        cmd = cmd_builder(enc)
        try:
            res = subprocess.run(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=300,
                **get_subprocess_kwargs()
            )
            if res.returncode == 0:
                return True
            err_tail = (res.stderr or "").strip().splitlines()[-3:]
            err_msg = " | ".join(err_tail) if err_tail else f"exit code {res.returncode}"
            if idx == 0 and len(attempts) > 1:
                log(f"⚠️ GPU encoder [{enc[1]}] báo lỗi ({err_msg[:120]}). Tự chuyển sang CPU libx264...")
            else:
                log(f"⚠️ FFmpeg render lỗi: {err_msg[:180]}")
        except subprocess.TimeoutExpired:
            log("⚠️ Quá thời gian render (Timeout 300s).")
            return False
        except Exception as e:
            if idx == 0 and len(attempts) > 1:
                log(f"⚠️ Lỗi encoder [{enc[1]}] ({e}). Thử lại với libx264...")
            else:
                log(f"⚠️ Lỗi khi chạy FFmpeg: {e}")
    return False


def render_anti_copyright_video(
    input_path: str,
    output_path: str = None,
    zoom_ratio: float = None,
    enable_audio_mod: bool = True,
    crop_mode: str = "original",
    fake_mobile_camera: bool = True,
    edit_mode: str = "ssma_standard",
    log_callback=None
) -> str:
    """
    Pipeline Auto-Edit chống trùng lặp đa tầng (SSMATool Style):
    1. Tầng hình học (Spatial): Zoom ngẫu nhiên + crop lệch tâm vi mô + tùy chọn lật gương (hflip)
       + tùy chọn khung nền mờ nghệ thuật 94% (blur_frame) + xoay vi mô.
    2. Tầng thời gian (Temporal): Cắt nhẹ đầu/đuôi (nếu video > 8s) + thay đổi tốc độ 1.03-1.09x đồng bộ hình/tiếng.
    3. Tầng pixel/màu sắc (Chromatic & pHash): Chỉnh độ sáng/tương phản/bão hòa/gamma/hue ngẫu nhiên
       + tăng sắc nét (unsharp) + tiêm nhiễu vi mô biến thiên theo khung hình (noise=alls=3..6:allf=t+u).
    4. Tầng âm thanh (Audio Content ID): Đổi pitch + đồng bộ atempo + EQ nhẹ + tùy chọn hòa trộn nhạc sạch safe_bgm.
    5. Tầng container/metadata: Xóa sạch 100% metadata YouTube (-map_metadata -1), viết lại cấu trúc MOOV (+faststart)
       và tiêm metadata Camera iPhone/Samsung ngẫu nhiên kèm thời gian quay gần nhất.
    """
    def log(msg):
        if log_callback:
            try:
                log_callback(f"[Auto-Edit] {msg}")
            except Exception:
                pass
        else:
            print(f"[Auto-Edit] {msg}")

    if not os.path.exists(input_path):
        raise FileNotFoundError(f"Không tìm thấy file video nguồn: {input_path}")

    if not output_path:
        d_dir = os.path.dirname(input_path)
        base_name = os.path.basename(input_path)
        output_path = os.path.join(d_dir, f"remix_{base_name}")

    metrics = probe_video_metrics(input_path)
    w = metrics.get("width", 1080) or 1080
    h = metrics.get("height", 1920) or 1920
    duration = float(metrics.get("duration", 0.0) or 0.0)
    has_audio = bool(metrics.get("has_audio", True))
    aspect = w / h if h > 0 else 9 / 16

    profile = _resolve_edit_profile(edit_mode, zoom_ratio=zoom_ratio, enable_audio_mod=enable_audio_mod)
    mode = profile["mode"]
    encoder_args = detect_best_video_encoder()
    enc_name = encoder_args[1] if len(encoder_args) > 1 else "libx264"

    # Tính cắt đầu/đuôi an toàn (chỉ cắt khi video > 8 giây để không mất nội dung ngắn)
    trim_start = 0.0
    keep_duration = 0.0
    t_min, t_max = profile["trim_range"]
    if t_max > 0 and duration > 8.0:
        trim_start = round(random.uniform(t_min, t_max), 2)
        trim_end = round(random.uniform(t_min, t_max), 2)
        if duration - trim_start - trim_end >= 5.0:
            keep_duration = round(duration - trim_start - trim_end, 2)
        else:
            trim_start = 0.0

    # Chuẩn bị chuỗi biến đổi hình ảnh chống trùng lặp (pre-effects trên nguồn video)
    zoom = profile["zoom"]
    ox = profile["offset_x"]
    oy = profile["offset_y"]
    speed = profile["speed"]

    # Xây dựng các hiệu ứng pixel/màu/thời gian áp dụng lên luồng video chính
    post_effects = []
    if profile["unsharp"] > 0:
        post_effects.append(f"unsharp=5:5:{profile['unsharp']}:5:5:0.0")
    if (
        profile["brightness"] != 0.0
        or profile["contrast"] != 1.0
        or profile["saturation"] != 1.0
        or profile["gamma"] != 1.0
    ):
        post_effects.append(
            f"eq=brightness={profile['brightness']}:contrast={profile['contrast']}:saturation={profile['saturation']}:gamma={profile['gamma']}"
        )
    if profile["hue"] != 0.0:
        post_effects.append(f"hue=h={profile['hue']}")
    if profile["noise"] > 0:
        post_effects.append(f"noise=alls={profile['noise']}:allf=t+u")
    if speed != 1.0:
        post_effects.append(f"setpts=PTS/{speed:.4f}")
    # Chuẩn hóa tốc độ khung hình CFR 30fps để tránh VFR 15360/1 & H.264 Level 6.2 (gây lỗi 'Couldn't process' trên TikTok)
    post_effects.append("fps=30")
    post_effects.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")
    post_chain = ",".join(post_effects)

    # Xây dựng biểu thức zoom + crop lệch tâm an toàn (đảm bảo x/y không bao giờ vượt biên)
    def _zoom_crop_expr(z: float) -> str:
        if z <= 1.001:
            return ""
        # max shift fraction <= (z - 1) / (2 * z)
        margin = (z - 1.0) / (2.0 * z)
        clamped_x = max(-margin * 0.6, min(margin * 0.6, ox))
        clamped_y = max(-margin * 0.6, min(margin * 0.6, oy))
        return (
            f"scale=trunc(iw*{z:.3f}/2)*2:trunc(ih*{z:.3f}/2)*2:flags=lanczos,"
            f"crop=trunc(iw/{z:.3f}/2)*2:trunc(ih/{z:.3f}/2)*2:"
            f"max(0\\,min(iw-out_w\\,(iw-out_w)/2+iw*{clamped_x:.4f})):"
            f"max(0\\,min(ih-out_h\\,(ih-out_h)/2+ih*{clamped_y:.4f}))"
        )

    pre_ops = []
    # Nếu nguồn 50-60fps (YouTube 1080p60 AV1/VP9), hạ sẵn xuống 30fps trước khi scale/unsharp/noise để tăng tốc gấp đôi
    if float(metrics.get("fps", 30) or 30) > 35.0:
        pre_ops.append("fps=30")
    if profile["hflip"]:
        pre_ops.append("hflip")
    if profile["rotate_rad"] != 0.0:
        # Xoay vi mô kèm nền mờ che góc (zoom sau đó sẽ cắt sạch viền đen)
        pre_ops.append(f"rotate={profile['rotate_rad']:.4f}:fillcolor=black@0")
    zc = _zoom_crop_expr(zoom)
    if zc:
        pre_ops.append(zc)
    pre_chain = ",".join(pre_ops)

    # Quyết định có dùng chế độ Cắt Trên/Dưới 20% giữa màn hình, khung mờ SSMATool 94%, hay nền mờ 9:16
    crop_tb_pct = float(profile.get("crop_tb_pct", 0.0) or 0.0)
    use_crop_tb_center = crop_tb_pct > 0.0
    use_ssma_blur_frame = (not use_crop_tb_center) and bool(profile["blur_frame"]) and crop_mode in ("blur_9_16", "crop_9_16", "original")
    use_landscape_blur = (not use_crop_tb_center) and (not use_ssma_blur_frame) and (crop_mode == "blur_9_16" and aspect > 0.6)

    bgm_file = _pick_safe_bgm_file() if (profile["mix_bgm"] and has_audio) else None

    summary_parts = [f"Mode={mode}", f"Crop={crop_mode}", f"Enc={enc_name}"]
    if profile["hflip"]:
        summary_parts.append("HFlip")
    if use_crop_tb_center:
        summary_parts.append(f"CropTB={int(round(crop_tb_pct * 200))}%+Center9:16")
    if use_ssma_blur_frame:
        summary_parts.append("BlurFrame94%")
    if zoom > 1.0:
        summary_parts.append(f"Zoom={zoom}x")
    if speed != 1.0:
        summary_parts.append(f"Speed={speed}x")
    if trim_start > 0:
        summary_parts.append(f"Trim={trim_start}s")
    if profile["noise"] > 0:
        summary_parts.append(f"Noise={profile['noise']}")
    if bgm_file:
        summary_parts.append(f"BGM={os.path.basename(bgm_file)}")
    log(f"🎬 Auto-Edit SSMATool [{os.path.basename(input_path)}]: " + " | ".join(summary_parts))

    # Xây dựng bộ lọc âm thanh đồng bộ tốc độ + đổi pitch/EQ
    audio_filter_str = ""
    if has_audio:
        if profile["audio_mod"]:
            pitch = profile["pitch"]
            # Giữ tốc độ âm thanh khớp chính xác `speed` của video sau khi nhân `pitch`
            atempo_val = max(0.5, min(2.0, speed / pitch))
            audio_filter_str = (
                f"asetrate=44100*{pitch:.4f},aresample=44100,"
                f"atempo={atempo_val:.4f},"
                f"equalizer=f=1000:width_type=h:width=300:g={profile['eq_gain']},"
                f"volume={profile['volume']}"
            )
        elif speed != 1.0:
            atempo_val = max(0.5, min(2.0, speed))
            audio_filter_str = f"aresample=44100,atempo={atempo_val:.4f}"
        else:
            audio_filter_str = "aresample=44100"

    # Xây dựng filter_complex thống nhất (hỗ trợ cả overlay nền mờ & mix BGM an toàn)
    filter_parts = []
    if use_crop_tb_center:
        # Cắt 10% trên + 10% dưới (tổng 20% chiều cao), giữ nguyên 100% chiều ngang sắc nét và đặt căn giữa màn hình 1080x1920 trên nền mờ dịu mắt
        keep_h_ratio = max(0.2, 1.0 - 2.0 * crop_tb_pct)
        bg_chain = (
            "[0:v]scale=180:320:force_original_aspect_ratio=increase,crop=180:320,"
            "boxblur=9:2,scale=1080:1920:flags=fast_bilinear,eq=brightness=-0.12:saturation=1.08"
        )
        if speed != 1.0:
            bg_chain += f",setpts=PTS/{speed:.4f}"
        bg_chain += ",fps=30[bg]"

        fg_steps = [
            f"crop=iw:trunc(ih*{keep_h_ratio:.2f}/2)*2:0:trunc(ih*{crop_tb_pct:.2f}/2)*2",
            "scale=1080:1920:force_original_aspect_ratio=decrease:flags=lanczos",
        ]
        if pre_chain:
            fg_steps.append(pre_chain)
        fg_steps.append(post_chain)
        fg_chain = f"[0:v]{','.join(fg_steps)}[fg]"

        filter_parts.append(bg_chain)
        filter_parts.append(fg_chain)
        filter_parts.append("[bg][fg]overlay=(W-w)/2:(H-h)/2:shortest=1[vout]")
    elif use_ssma_blur_frame:
        # Khung nền mờ SSMATool 94%: video chính đặt gọn trong 1016x1806 trên nền mờ 1080x1920
        bg_chain = (
            "[0:v]scale=180:320:force_original_aspect_ratio=increase,crop=180:320,"
            "boxblur=7:2,scale=1080:1920:flags=fast_bilinear,eq=brightness=-0.04:saturation=1.12"
        )
        if speed != 1.0:
            bg_chain += f",setpts=PTS/{speed:.4f}"
        bg_chain += ",fps=30[bg]"

        fg_steps = ["scale=1016:1806:force_original_aspect_ratio=decrease:flags=lanczos"]
        if pre_chain:
            fg_steps.append(pre_chain)
        fg_steps.append(post_chain)
        fg_chain = f"[0:v]{','.join(fg_steps)}[fg]"

        filter_parts.append(bg_chain)
        filter_parts.append(fg_chain)
        filter_parts.append("[bg][fg]overlay=(W-w)/2:(H-h)/2:shortest=1[vout]")
    elif use_landscape_blur:
        bg_chain = (
            "[0:v]scale=180:320:force_original_aspect_ratio=increase,crop=180:320,"
            "boxblur=6:1,scale=1080:1920:flags=fast_bilinear"
        )
        if speed != 1.0:
            bg_chain += f",setpts=PTS/{speed:.4f}"
        bg_chain += ",fps=30[bg]"

        fg_steps = ["scale=1080:-2:force_original_aspect_ratio=decrease:flags=lanczos"]
        if pre_chain:
            fg_steps.append(pre_chain)
        fg_steps.append(post_chain)
        fg_chain = f"[0:v]{','.join(fg_steps)}[fg]"

        filter_parts.append(bg_chain)
        filter_parts.append(fg_chain)
        filter_parts.append("[bg][fg]overlay=(W-w)/2:(H-h)/2:shortest=1[vout]")
    else:
        v_steps = []
        if crop_mode == "crop_9_16":
            if aspect >= 9 / 16:
                v_steps.append("crop=ih*9/16:ih:(iw-ih*9/16)/2:0,scale=1080:1920:flags=lanczos")
            else:
                v_steps.append("crop=iw:iw*16/9:0:(ih-iw*16/9)/2,scale=1080:1920:flags=lanczos")
        elif crop_mode == "crop_1_1":
            v_steps.append("crop=min(iw\\,ih):min(iw\\,ih):(iw-min(iw\\,ih))/2:(ih-min(iw\\,ih))/2,scale=1080:1080:flags=lanczos")
        elif crop_mode == "crop_16_9":
            if aspect >= 16 / 9:
                v_steps.append("crop=ih*16/9:ih:(iw-ih*16/9)/2:0,scale=1920:1080:flags=lanczos")
            else:
                v_steps.append("crop=iw:iw*9/16:0:(ih-iw*9/16)/2,scale=1920:1080:flags=lanczos")
        else:
            v_steps.append("scale='if(gt(iw,ih),min(1920,iw),min(1080,iw))':-2:flags=lanczos")

        if pre_chain:
            v_steps.append(pre_chain)
        v_steps.append(post_chain)
        filter_parts.append(f"[0:v]{','.join(v_steps)}[vout]")

    # Xử lý audio trong filter_complex
    if has_audio and bgm_file:
        filter_parts.append(f"[0:a]{audio_filter_str},volume=0.88[aorig]")
        filter_parts.append("[1:a]aresample=44100,volume=0.12[abgm]")
        filter_parts.append("[aorig][abgm]amix=inputs=2:duration=first:dropout_transition=2[aout]")
    elif has_audio:
        filter_parts.append(f"[0:a]{audio_filter_str}[aout]")

    filter_complex = ";".join(filter_parts)

    # Metadata Camera điện thoại + thời gian quay ngẫu nhiên trong 24h gần đây
    metadata_args = ["-map_metadata", "-1", "-movflags", "+faststart"]
    if fake_mobile_camera:
        dev = random.choice(MOBILE_CAMERA_PRESETS)
        fake_dt = (datetime.now(timezone.utc) - timedelta(minutes=random.randint(15, 1400))).strftime("%Y-%m-%dT%H:%M:%SZ")
        metadata_args.extend([
            "-metadata", f"make={dev['make']}",
            "-metadata", f"model={dev['model']}",
            "-metadata", f"encoder={dev['encoder']}",
            "-metadata", f"comment={dev['comment']}",
            "-metadata", f"creation_time={fake_dt}",
        ])

    # Ghi ra file tạm duy nhất trước, kiểm tra toàn vẹn bằng ffprobe rồi mới rename atomic
    # (ngăn tuyệt đối lỗi ghi đè 2 atom 'moov' / Invalid NAL unit khi nhiều luồng chạy gần nhau)
    tmp_output_path = f"{output_path}.tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}.mp4"

    def _build_cmd(enc_args: list[str]) -> list[str]:
        c = [FFMPEG_BIN, "-y", "-i", input_path]
        if bgm_file:
            c.extend(["-stream_loop", "-1", "-i", bgm_file])
        if trim_start > 0 and keep_duration > 0:
            c.extend(["-ss", f"{trim_start:.2f}", "-t", f"{keep_duration:.2f}"])
        c.extend(["-filter_complex", filter_complex, "-map", "[vout]"])
        if has_audio:
            c.extend(["-map", "[aout]", "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2"])
        else:
            c.append("-an")
        # Chuẩn hóa H.264 High@L4.1 khi dùng libx264 để tương thích 100% trình xử lý TikTok Studio
        extra_h264 = ["-profile:v", "high", "-level:v", "4.1"] if ("libx264" in enc_args) else []
        c.extend([*enc_args, *extra_h264, "-pix_fmt", "yuv420p", *metadata_args])
        if bgm_file:
            c.append("-shortest")
        c.append(tmp_output_path)
        return c

    def _verify_mp4_integrity(fpath: str) -> tuple[bool, str]:
        if not os.path.exists(fpath) or os.path.getsize(fpath) <= 1024:
            return False, "File rỗng hoặc không tồn tại"
        try:
            pr = subprocess.run(
                [
                    FFPROBE_BIN, "-v", "error",
                    "-show_entries", "stream=codec_type,codec_name,pix_fmt,width,height:format=duration",
                    "-of", "json", fpath,
                ],
                capture_output=True, text=True, timeout=20, **get_subprocess_kwargs()
            )
            if pr.returncode != 0:
                return False, f"ffprobe exit {pr.returncode}"
            err_txt = (pr.stderr or "").strip()
            if any(k in err_txt.lower() for k in ("invalid nal", "moov atom not found", "error splitting", "corrupt")):
                return False, f"File hỏng cấu trúc MP4: {err_txt[:120]}"
            info = json.loads(pr.stdout or "{}")
            v_streams = [s for s in info.get("streams", []) if s.get("codec_type") == "video"]
            if not v_streams:
                return False, "Không có luồng video"
            vs = v_streams[0]
            if int(vs.get("width") or 0) <= 0 or int(vs.get("height") or 0) <= 0 or not vs.get("pix_fmt"):
                return False, f"Thông số video không hợp lệ: {vs}"
            if float((info.get("format") or {}).get("duration") or 0) <= 0.3:
                return False, "Thời lượng video quá ngắn hoặc bằng 0"
            return True, "OK"
        except Exception as e:
            return False, str(e)

    start_t = datetime.now()
    try:
        ok = _run_ffmpeg_with_fallback(_build_cmd, encoder_args, log)
        if ok:
            valid, reason = _verify_mp4_integrity(tmp_output_path)
            if valid:
                os.replace(tmp_output_path, output_path)
                dur_sec = (datetime.now() - start_t).total_seconds()
                log(f"✅ Auto-Edit hoàn tất sau {dur_sec:.1f}s -> {os.path.basename(output_path)}")
                return output_path
            log(f"⚠️ File Auto-Edit kiểm định không đạt ({reason}), sẽ dọn file lỗi và giữ nguồn an toàn.")
    finally:
        if os.path.exists(tmp_output_path):
            try:
                os.remove(tmp_output_path)
            except Exception:
                pass

    log("⚠️ Auto-Edit không xuất được file mới. Giữ nguyên file video nguồn để đảm bảo tiến độ.")
    return input_path


def remedy_audio_with_bgm(video_path: str, output_path: str = None, log_callback=None) -> str:
    """
    Cứu hộ âm thanh tức thì:
    - Nếu có file nhạc trong safe_bgm/: Mix 18% tiếng gốc + 82% nhạc nền sạch.
    - Nếu không có: Dùng equalizer + tempo/pitch filter để bẻ dải tần âm thanh chống bản quyền.
    """
    def log(msg):
        if log_callback:
            try:
                log_callback(f"[Audio Remedy] {msg}")
            except Exception:
                pass
        else:
            print(f"[Audio Remedy] {msg}")

    if not os.path.exists(video_path):
        return video_path

    if not output_path:
        d_dir = os.path.dirname(video_path)
        output_path = os.path.join(d_dir, f"audio_remedied_{os.path.basename(video_path)}")

    chosen_bgm = _pick_safe_bgm_file()
    if chosen_bgm:
        log(f"🎵 Chọn nhạc nền an toàn từ safe_bgm: {os.path.basename(chosen_bgm)}")
        filter_complex = (
            "[0:a]highpass=f=300,lowpass=f=2500,volume=0.18[orig];"
            "[1:a]volume=0.82[bgm];"
            "[orig][bgm]amix=inputs=2:duration=first:dropout_transition=2[aout]"
        )
        cmd = [
            FFMPEG_BIN, "-y", "-i", video_path, "-stream_loop", "-1", "-i", chosen_bgm,
            "-filter_complex", filter_complex,
            "-map", "0:v:0", "-map", "[aout]",
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "192k",
            "-shortest", output_path
        ]
    else:
        log("ℹ️ safe_bgm trống. Áp dụng bộ lọc bẻ tần số âm thanh (Equalizer/Tempo)...")
        af_heavy = "asetrate=44100*1.04,aresample=44100,atempo=0.9615,equalizer=f=1000:width_type=h:width=200:g=-4"
        cmd = [
            FFMPEG_BIN, "-y", "-i", video_path,
            "-c:v", "copy",
            "-af", af_heavy,
            "-c:a", "aac", "-b:a", "192k",
            output_path
        ]

    try:
        subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=120,
            **get_subprocess_kwargs()
        )
        if os.path.exists(output_path) and os.path.getsize(output_path) > 1024:
            log(f"✅ Đã cứu hộ âm thanh thành công -> {os.path.basename(output_path)}")
            return output_path
    except Exception as e:
        log(f"⚠️ Cứu hộ âm thanh thất bại ({e}).")

    return video_path


def probe_video_metrics(file_path: str) -> dict:
    """Đo đạc độ phân giải, fps, thời lượng và kiểm tra luồng âm thanh qua ffprobe."""
    if not os.path.exists(file_path):
        return {"width": 0, "height": 0, "fps": 0, "duration": 0.0, "has_audio": False, "quality_str": "File không tồn tại"}

    cmd = [
        FFPROBE_BIN, "-v", "error",
        "-show_entries", "stream=codec_type,width,height,r_frame_rate,bit_rate:format=duration",
        "-of", "json", file_path
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=True, **get_subprocess_kwargs())
        data = json.loads(res.stdout)
        streams = data.get("streams", [])
        v_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
        has_audio = any(s.get("codec_type") == "audio" for s in streams)

        w = int(v_stream.get("width", 0))
        h = int(v_stream.get("height", 0))
        fps_raw = str(v_stream.get("r_frame_rate", "30/1"))
        fps = 0
        if "/" in fps_raw:
            parts = fps_raw.split("/")
            if len(parts) == 2 and float(parts[1]) > 0:
                fps = round(float(parts[0]) / float(parts[1]))
        elif fps_raw:
            fps = round(float(fps_raw))

        duration = round(float(data.get("format", {}).get("duration", 0.0)), 1)
        fps_str = f" {fps}fps" if fps > 0 else ""
        min_dim = min(w, h)
        if min_dim >= 2100:
            qual_str = f"4K Ultra HD ({w}x{h}{fps_str})"
        elif min_dim >= 1400:
            qual_str = f"2K QHD ({w}x{h}{fps_str})"
        elif min_dim >= 1070:
            qual_str = f"1080p60 Full HD ({w}x{h}{fps_str})" if fps >= 50 else f"1080p Full HD ({w}x{h}{fps_str})"
        elif min_dim >= 710:
            qual_str = f"720p60 HD ({w}x{h}{fps_str})" if fps >= 50 else f"720p HD ({w}x{h}{fps_str})"
        else:
            qual_str = f"{min_dim}p ({w}x{h}{fps_str})"

        return {
            "width": w,
            "height": h,
            "fps": fps,
            "duration": duration,
            "has_audio": has_audio,
            "quality_str": qual_str,
            "is_hd": min_dim >= 710,
            "is_1080": min_dim >= 1070,
        }
    except Exception as e:
        return {"width": 0, "height": 0, "fps": 0, "duration": 0.0, "has_audio": False, "quality_str": f"Lỗi ffprobe: {e}", "is_hd": False, "is_1080": False}


if __name__ == "__main__":
    print("Video Remix Engine (SSMATool Auto-Edit) initialized.")
    enc = detect_best_video_encoder()
    print("Detected Best Encoder:", enc)
