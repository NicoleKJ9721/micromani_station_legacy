# 阅读导航 03｜后端契约与配置
# 职责：定义 4 路物理相机角色与 5 路视觉录制流（含显微 4K 全视野 1280×720 与 1:1 局部缩放 1024×1024 ROI）及裁剪/缩放工具。
# 先看：CAMERA_KEYS → RECORDED_CAMERA_KEYS → microscope_roi_geometry → extract_microscope_roi / downscale_microscope_full。
# 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。

"""采集软件的 4 路物理相机角色与 5 路视觉采集（含显微局部缩放 ROI）格式定义。"""
from __future__ import annotations

import importlib
from typing import Any

STANDARD_CAMERA_KEYS: tuple[str, ...] = ("global", "wrist_left", "wrist_right")
CAMERA_KEYS: tuple[str, ...] = (*STANDARD_CAMERA_KEYS, "microscope")
MICROSCOPE_ROI_KEY = "microscope_roi"
RECORDED_CAMERA_KEYS: tuple[str, ...] = (*CAMERA_KEYS, MICROSCOPE_ROI_KEY)

# 4K 显微相机传感器原始采集规格，及衍生两路录制流默认规格（与新平台和仿真平台对齐）。
MICROSCOPE_SIZE: tuple[int, int] = (3840, 2160)
MICROSCOPE_SAVE_SIZE: tuple[int, int] = (1280, 720)
MICROSCOPE_ROI_SIZE: tuple[int, int] = (1024, 1024)
MICROSCOPE_DEFAULT_ROI_CENTER: tuple[int, int] = (1920, 1080)
MICROSCOPE_FPS: int = 30
MICROSCOPE_ALLOWED_FPS: tuple[int, ...] = (30, 60)


def active_camera_keys(config: dict[str, Any]) -> tuple[str, ...]:
    """返回当前启用的物理相机角色列表（3 路或 4 路）。"""
    cameras = config.get("cameras", {}) if isinstance(config.get("cameras"), dict) else {}
    if cameras.get("microscopeEnabled"):
        return CAMERA_KEYS
    return STANDARD_CAMERA_KEYS


def microscope_roi_enabled(config: dict[str, Any]) -> bool:
    """显微通道启用时默认同步输出第 5 路 1:1 局部缩放 ROI。"""
    cameras = config.get("cameras", {}) if isinstance(config.get("cameras"), dict) else {}
    return bool(cameras.get("microscopeEnabled")) and bool(cameras.get("microscopeRoiEnabled", True))


def recorded_camera_keys(config: dict[str, Any]) -> tuple[str, ...]:
    """返回当前录制与复核的视觉通道列表（显微启用且 ROI 开启时共 5 路）。"""
    physical = active_camera_keys(config)
    if microscope_roi_enabled(config):
        return (*physical, MICROSCOPE_ROI_KEY)
    return physical


def microscope_capture_fps(config: dict[str, Any] | None) -> int:
    """显微相机采集帧率：默认 30 fps（与全站 30 Hz 统一），可选 60 fps。"""
    cameras = config.get("cameras", {}) if isinstance(config, dict) and isinstance(config.get("cameras"), dict) else {}
    raw = cameras.get("microscopeCaptureFps", MICROSCOPE_FPS)
    try:
        fps = int(round(float(raw)))
    except (TypeError, ValueError):
        return MICROSCOPE_FPS
    return 60 if fps >= 45 else 30


def microscope_save_size(config: dict[str, Any] | None) -> tuple[int, int]:
    """显微整幅缩小图录制分辨率，默认 1280×720（16:9 整倍缩小）。"""
    cameras = config.get("cameras", {}) if isinstance(config, dict) and isinstance(config.get("cameras"), dict) else {}
    raw = str(cameras.get("microscopeSaveSize", "") or "").strip().lower().replace(" ", "")
    if "x" in raw:
        w_s, h_s = raw.split("x", 1)
        try:
            w, h = int(w_s), int(h_s)
            if 320 <= w <= MICROSCOPE_SIZE[0] and 180 <= h <= MICROSCOPE_SIZE[1]:
                return (w, h)
        except ValueError:
            pass
    return MICROSCOPE_SAVE_SIZE


def microscope_roi_geometry(
    config: dict[str, Any] | None,
    sensor_size: tuple[int, int] = MICROSCOPE_SIZE,
) -> tuple[int, int, int, int, int, int]:
    """返回显微 ROI 裁剪框 (x0, y0, rw, rh, cx, cy)，自动钳位到传感器边界内。"""
    sw, sh = int(sensor_size[0]), int(sensor_size[1])
    cameras = config.get("cameras", {}) if isinstance(config, dict) and isinstance(config.get("cameras"), dict) else {}

    size_raw = cameras.get("microscopeRoiSize")
    rw, rh = MICROSCOPE_ROI_SIZE
    if isinstance(size_raw, (list, tuple)) and len(size_raw) >= 2:
        try:
            rw = int(round(float(size_raw[0])))
            rh = int(round(float(size_raw[1])))
        except (TypeError, ValueError):
            rw, rh = MICROSCOPE_ROI_SIZE
    rw = max(128, min(rw, sw))
    rh = max(128, min(rh, sh))
    # 保证偶数宽高，方便 H.264/AV1 YUV420 编码器无填充编码。
    rw = rw - (rw % 2)
    rh = rh - (rh % 2)

    center_raw = cameras.get("microscopeRoiCenter")
    cx, cy = (sw // 2, sh // 2)
    if isinstance(center_raw, (list, tuple)) and len(center_raw) >= 2:
        try:
            cx = int(round(float(center_raw[0])))
            cy = int(round(float(center_raw[1])))
        except (TypeError, ValueError):
            cx, cy = (sw // 2, sh // 2)

    half_w, half_h = rw // 2, rh // 2
    cx = max(half_w, min(cx, sw - (rw - half_w)))
    cy = max(half_h, min(cy, sh - (rh - half_h)))
    x0 = max(0, min(cx - half_w, sw - rw))
    y0 = max(0, min(cy - half_h, sh - rh))
    return x0, y0, rw, rh, cx, cy


def microscope_mode_matches(
    width: float | None,
    height: float | None,
    fps: float | None,
    *,
    expected_fps: float | None = None,
) -> bool:
    """校验显微相机已协商原生 4K（3840×2160）及合法帧率（30 / 60 fps，兼容 29.97 / 59.94）。"""
    if (width, height) != MICROSCOPE_SIZE or fps is None:
        return False
    if expected_fps is not None:
        return abs(fps - float(expected_fps)) < 0.5
    return any(abs(fps - allowed) < 0.5 for allowed in MICROSCOPE_ALLOWED_FPS)


def extract_microscope_roi(frame_4k: Any, config: dict[str, Any] | None = None) -> Any:
    """从 4K 显微帧按配置中心 1:1 原分辨率裁剪局部 ROI（零插值，返回独立连续数组）。"""
    sh, sw = int(frame_4k.shape[0]), int(frame_4k.shape[1])
    x0, y0, rw, rh, _cx, _cy = microscope_roi_geometry(config, sensor_size=(sw, sh))
    roi = frame_4k[y0 : y0 + rh, x0 : x0 + rw]
    return roi.copy() if hasattr(roi, "copy") else roi


def downscale_microscope_full(frame_4k: Any, config: dict[str, Any] | None = None) -> Any:
    """将 4K 显微全视野帧用 INTER_AREA 缩小到录制尺寸（默认 1280×720）。"""
    target_w, target_h = microscope_save_size(config)
    sh, sw = int(frame_4k.shape[0]), int(frame_4k.shape[1])
    if (sw, sh) == (target_w, target_h):
        return frame_4k
    cv2 = importlib.import_module("cv2")
    return cv2.resize(frame_4k, (target_w, target_h), interpolation=cv2.INTER_AREA)
