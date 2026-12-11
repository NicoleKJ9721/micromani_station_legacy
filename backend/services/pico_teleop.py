# 阅读导航 04｜后端业务与采集
# 职责：轻量化 PICO-4 双臂遥操作服务（直连 XRoboToolkit SDK 或 UDP 49100 JSON，零 ROS 2 依赖，经现有 HAL DDS 驱动滑台并直驱 PGEA 夹爪）。
# 先看：hardware_to_mapper_state_14d → mapper_action_to_hardware_targets → PicoTeleopService。
# 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。

"""轻量化 PICO-4 双臂遥操作桥接服务（支持 XRoboToolkit SDK 优先、UDP JSON 备用及 Mock 离线联调）。"""
from __future__ import annotations

import asyncio
import copy
import importlib
import importlib.util
import json
import math
import os
import socket
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from backend.core.config import SettingsService
from backend.core.gripper_protection import protected_gripper_target_mm
from backend.core.logging import LogService, now_ms
from backend.core.motion_limits import effective_limit_arrays
from backend.core.motion_profile import replay_motion_profile
from backend.core.motion_safety import MotionSafetyGate
from backend.core.operator_view import hardware_side_for_operator_side
from backend.core.units import motion_pulse_per_unit, pulse_to_ui
from backend.core.work_origin import require_current_work_origin
from backend.hal_client.client import HalClient
from backend.teleop_pico import (
    SUPPORTED_FILTER_METHODS,
    BimanualTeleopMapper,
    HandInput,
    XRoboPoller,
    hand_from_json_dict,
    load_teleop_config,
    xrobot_frame_to_hands,
)

AXES = ("X", "Y", "Z", "Roll", "Pitch", "Yaw")
VALID_PICO_SOURCES = ("xrobotoolkit", "udp", "mock")
VALID_PICO_MODES = ("pose_clutch", "joystick_incremental", "hybrid")
VALID_PICO_FRAMES = ("openxr", "unity_lhs", "ros_enu")
VALID_PICO_PRESETS = ("direct_1to1", "coarse", "normal", "fine", "ultra_fine")

# 运动目标死区与夹爪刷新周期，避免静态时刷爆 HAL DDS 4 槽命令队列。
MOTION_DEADBAND_UM = 0.5
MOTION_DEADBAND_DEG = 0.001
GRIPPER_DEADBAND_MM = 0.04
GRIPPER_HEARTBEAT_S = 0.05


def teleop_source_kind(config: dict[str, Any]) -> str:
    """区分当前遥操作主手来源：默认 pico，显式配置 omega7 时回落旧 HAL-native Omega.7。"""
    teleop = config.get("teleop", {}) if isinstance(config.get("teleop"), dict) else {}
    src = str(teleop.get("source", "pico")).strip().lower()
    if src in {"omega7", "omega", "hal_native_omega7"}:
        return "omega7"
    return "pico"


def pico_config_from_app_config(config: dict[str, Any]) -> dict[str, Any]:
    """将应用配置中的 teleop.pico 合并到标准 PICO 映射默认配置。"""
    base = load_teleop_config()
    teleop = config.get("teleop", {}) if isinstance(config.get("teleop"), dict) else {}
    pico = teleop.get("pico", {}) if isinstance(teleop.get("pico"), dict) else {}

    mode = str(pico.get("mode", base.get("mode", "hybrid"))).strip().lower()
    if mode in VALID_PICO_MODES:
        base["mode"] = mode

    frame = str(pico.get("inputFrame", base.get("input_frame", "openxr"))).strip().lower()
    if frame in VALID_PICO_FRAMES:
        base["input_frame"] = frame

    scales = base.setdefault("scales", {})
    preset = str(pico.get("activePreset", scales.get("active_preset", "normal"))).strip()
    if preset in scales.get("presets", {}):
        scales["active_preset"] = preset
    if "rotationLocked" in pico:
        scales["rotation_locked"] = bool(pico["rotationLocked"])

    # 将用户可调各轴使能 / 符号 / 缩放倍率同步进映射器
    for op_side in ("left", "right"):
        hw_side = hardware_side_for_operator_side(op_side)
        axis_enabled_list = teleop.get(f"{hw_side}EnabledAxes")
        if isinstance(axis_enabled_list, list) and len(axis_enabled_list) == 6:
            ax_map = scales.setdefault("axis_enabled", {}).setdefault(op_side, {})
            # 硬件轴序 [X, Y, Z, Roll, Pitch, Yaw] -> mapper 轴序 [x, y, z, rx, rz, ry]
            ax_map["x"] = bool(axis_enabled_list[0])
            ax_map["y"] = bool(axis_enabled_list[1])
            ax_map["z"] = bool(axis_enabled_list[2])
            ax_map["rx"] = bool(axis_enabled_list[3])
            ax_map["ry"] = bool(axis_enabled_list[4])
            ax_map["rz"] = bool(axis_enabled_list[5])
        if isinstance(pico.get("axisSign"), dict) and isinstance(pico["axisSign"].get(op_side), dict):
            scales.setdefault("axis_sign", {}).setdefault(op_side, {}).update(pico["axisSign"][op_side])
        if isinstance(pico.get("axisScaleMultiplier"), dict) and isinstance(pico["axisScaleMultiplier"].get(op_side), dict):
            scales.setdefault("axis_scale_multiplier", {}).setdefault(op_side, {}).update(
                pico["axisScaleMultiplier"][op_side]
            )

    if isinstance(pico.get("clutch"), dict):
        c = pico["clutch"]
        clutch_cfg = base.setdefault("clutch", {})
        if "mode" in c and str(c["mode"]) in ("hold", "toggle"):
            clutch_cfg["mode"] = str(c["mode"])
        if "triggerThreshold" in c:
            clutch_cfg["trigger_threshold"] = float(c["triggerThreshold"])
        if "releaseThreshold" in c:
            clutch_cfg["release_threshold"] = float(c["releaseThreshold"])
        if "requireForJoystick" in c:
            clutch_cfg["require_for_joystick"] = bool(c["requireForJoystick"])

    if isinstance(pico.get("joystick"), dict):
        j = pico["joystick"]
        joy_cfg = base.setdefault("joystick", {})
        if "useRateMode" in j:
            joy_cfg["use_rate_mode"] = bool(j["useRateMode"])
        presets_map = scales.get("presets", {})
        lin_speeds = j.get("linearSpeedMmS")
        if isinstance(lin_speeds, dict):
            for preset_key, mm_s in lin_speeds.items():
                if preset_key in presets_map and isinstance(presets_map[preset_key], dict):
                    presets_map[preset_key]["joystick_linear_speed_m_s"] = max(0.0, float(mm_s)) * 1e-3
        rot_speeds = j.get("rotationSpeedDegS")
        if isinstance(rot_speeds, dict):
            for preset_key, deg_s in rot_speeds.items():
                if preset_key in presets_map and isinstance(presets_map[preset_key], dict):
                    presets_map[preset_key]["joystick_rotation_speed_rad_s"] = math.radians(max(0.0, float(deg_s)))

    if isinstance(pico.get("gripper"), dict):
        g = pico["gripper"]
        g_cfg = base.setdefault("gripper", {})
        if "mode" in g and str(g["mode"]) in ("analog_trigger", "incremental"):
            g_cfg["mode"] = str(g["mode"])
        if "invertTrigger" in g:
            g_cfg["invert_trigger"] = bool(g["invertTrigger"])
        if "smoothingCutoffHz" in g:
            g_cfg["smoothing_cutoff_hz"] = float(g["smoothingCutoffHz"])
        if "pickupEnabled" in g:
            g_cfg["pickup_enabled"] = bool(g["pickupEnabled"])
        if "pickupToleranceMm" in g:
            g_cfg["pickup_tolerance_mm"] = max(0.05, float(g["pickupToleranceMm"]))

    if isinstance(pico.get("filter"), dict):
        f = pico["filter"]
        f_cfg = base.setdefault("filter", {})
        method = str(f.get("method", f_cfg.get("method", "one_euro"))).strip().lower()
        if method in SUPPORTED_FILTER_METHODS:
            f_cfg["method"] = method
        for key in SUPPORTED_FILTER_METHODS:
            if key in f and isinstance(f[key], dict):
                f_cfg.setdefault(key, {}).update(f[key])

    if isinstance(pico.get("deadzone"), dict):
        dz = pico["deadzone"]
        dz_cfg = base.setdefault("deadzone", {})
        if "translationM" in dz:
            dz_cfg["translation_m"] = float(dz["translationM"])
        if "rotationRad" in dz:
            dz_cfg["rotation_rad"] = float(dz["rotationRad"])
        if "joystick" in dz:
            dz_cfg["joystick"] = float(dz["joystick"])
        if "trigger" in dz:
            dz_cfg["trigger"] = float(dz["trigger"])

    safety = base.setdefault("safety", {})
    watchdog_ms = pico.get("watchdogMs")
    if watchdog_ms is not None:
        safety["watchdog_timeout_s"] = min(max(float(watchdog_ms) / 1000.0, 0.05), 2.0)

    return base


def _origin_ui_for_hardware_side(config: dict[str, Any], hw_side: str) -> list[float]:
    motion = config.get("motion", {}) if isinstance(config.get("motion"), dict) else {}
    origin = motion.get("origin", {}) if isinstance(motion.get("origin"), dict) else {}
    pulses = origin.get(f"{hw_side}Pulse")
    pulse_offset = 0 if hw_side == "left" else 6
    if isinstance(pulses, list) and len(pulses) == 6 and all(
        isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) for v in pulses
    ):
        coeff = motion_pulse_per_unit(config)
        return [pulse_to_ui(float(pulses[i]), pulse_offset + i, coeff[pulse_offset + i]) for i in range(6)]
    return [0.0] * 6


def _hardware_abs_ui_from_motion_state(
    config: dict[str, Any],
    motion_state: dict[str, Any],
    hw_side: str,
    *,
    strict: bool = False,
    require_pulses: bool = False,
) -> list[float]:
    if not isinstance(motion_state, dict):
        if strict:
            raise RuntimeError(f"硬件 {hw_side} 臂运动状态格式无效")
        return [0.0] * 6
    offset = 0 if hw_side == "left" else 6
    pulses = motion_state.get("pulses")
    if isinstance(pulses, list) and len(pulses) >= 12:
        coeff = motion_pulse_per_unit(config)
        vals = []
        valid = True
        for i in range(6):
            raw = pulses[offset + i]
            if not isinstance(raw, (int, float)) or isinstance(raw, bool) or not math.isfinite(float(raw)):
                valid = False
                break
            vals.append(pulse_to_ui(float(raw), offset + i, coeff[offset + i]))
        if valid:
            return vals
    if require_pulses:
        raise RuntimeError(f"硬件 {hw_side} 臂缺少有效的 12 维脉冲反馈，拒绝以零位替代")
    positions = motion_state.get("positions")
    if isinstance(positions, list) and len(positions) >= 12:
        vals = []
        valid = True
        for i in range(6):
            raw = positions[offset + i]
            if not isinstance(raw, (int, float)) or isinstance(raw, bool) or not math.isfinite(float(raw)):
                valid = False
                break
            vals.append(float(raw))
        if valid:
            return vals
    if strict:
        raise RuntimeError(f"硬件 {hw_side} 臂运动反馈缺失或含无效数值，拒绝以零位替代")
    return [0.0] * 6


def hardware_to_mapper_state_14d(
    config: dict[str, Any],
    motion_state: dict[str, Any],
    gripper_openings_mm: dict[str, float],
    *,
    strict: bool = False,
    require_pulses: bool = False,
) -> tuple[list[float], dict[str, list[float]], dict[str, tuple[list[float], list[float]]]]:
    """将硬件侧 HAL 运动反馈与 PGEA 开口转换为操作者侧 14 维 SI 映射器状态。

    注意两处边界换算（绝不混用）：
    1. 操作者左 = 硬件右，操作者右 = 硬件左（`operator_view.py`）。
    2. 轴顺序交换：硬件/UI 为 [X, Y, Z, Roll, Pitch, Yaw]，mapper 为 [x, y, z, rx(Roll), rz(Yaw), ry(Pitch)]。
    """
    stroke_mm = max(0.001, float(config.get("gripper", {}).get("strokeMm", 10.0)))
    origin_ui_by_hw: dict[str, list[float]] = {}
    limits_by_hw: dict[str, tuple[list[float], list[float]]] = {}
    for hw_side in ("left", "right"):
        origin_ui_by_hw[hw_side] = _origin_ui_for_hardware_side(config, hw_side)
        limits_by_hw[hw_side] = effective_limit_arrays(config, hw_side)

    state_14d: list[float] = []
    for op_side in ("left", "right"):
        hw_side = hardware_side_for_operator_side(op_side)
        abs_ui = _hardware_abs_ui_from_motion_state(
            config,
            motion_state,
            hw_side,
            strict=strict,
            require_pulses=require_pulses,
        )
        origin_ui = origin_ui_by_hw[hw_side]
        rel_ui = [abs_ui[i] - origin_ui[i] for i in range(6)]
        # [X_um, Y_um, Z_um, Roll_deg, Pitch_deg, Yaw_deg] -> [x_m, y_m, z_m, rx_rad, rz_rad, ry_rad]
        opening_mm = float(gripper_openings_mm.get(hw_side, stroke_mm))
        if not math.isfinite(opening_mm):
            opening_mm = stroke_mm
        grip_m = min(max(opening_mm / 2000.0, 0.0), stroke_mm / 2000.0)
        state_14d.extend([
            rel_ui[0] * 1e-6,
            rel_ui[1] * 1e-6,
            rel_ui[2] * 1e-6,
            math.radians(rel_ui[3]),
            math.radians(rel_ui[5]),  # Yaw -> rz
            math.radians(rel_ui[4]),  # Pitch -> ry
            grip_m,
        ])
    return state_14d, origin_ui_by_hw, limits_by_hw


def legacy_joint_limits_for_mapper(
    config: dict[str, Any],
    origin_ui_by_hw: dict[str, list[float]],
    limits_by_hw: dict[str, tuple[list[float], list[float]]],
) -> dict[str, tuple[float, float]]:
    """依据旧平台实际软限位（相对工作原点）生成 mapper 关节限位，避免 URDF 限位过窄引起跳变。"""
    stroke_mm = max(0.001, float(config.get("gripper", {}).get("strokeMm", 10.0)))
    out: dict[str, tuple[float, float]] = {}
    for op_side in ("left", "right"):
        hw_side = hardware_side_for_operator_side(op_side)
        low_abs, high_abs = limits_by_hw[hw_side]
        origin_ui = origin_ui_by_hw[hw_side]
        # 硬件轴 0..5 -> mapper 轴 [x(0), y(1), z(2), rx(3), rz(5), ry(4)]
        axis_map = (
            (f"{op_side}_x_joint", 0, 1e-6),
            (f"{op_side}_y_joint", 1, 1e-6),
            (f"{op_side}_z_joint", 2, 1e-6),
            (f"{op_side}_rx_joint", 3, math.pi / 180.0),
            (f"{op_side}_rz_joint", 5, math.pi / 180.0),
            (f"{op_side}_ry_joint", 4, math.pi / 180.0),
        )
        for name, hw_idx, scale in axis_map:
            lo = (float(low_abs[hw_idx]) - origin_ui[hw_idx]) * scale
            hi = (float(high_abs[hw_idx]) - origin_ui[hw_idx]) * scale
            if not (math.isfinite(lo) and math.isfinite(hi)) or lo >= hi:
                lo, hi = (-0.25, 0.25) if hw_idx < 3 else (-2.0 * math.pi, 2.0 * math.pi)
            out[name] = (lo, hi)
        out[f"{op_side}_gripper"] = (0.0, stroke_mm / 2000.0)
    return out


def mapper_action_to_hardware_targets(
    config: dict[str, Any],
    action_14d: list[float],
    origin_ui_by_hw: dict[str, list[float]],
    limits_by_hw: dict[str, tuple[list[float], list[float]]],
) -> tuple[dict[str, dict[str, Any]], list[float]]:
    """将操作者侧 14 维 SI 目标换算为硬件侧绝对 UI 目标（经旧平台软限位与 ICF 夹爪保护裁剪）及 14 维数据集动作。"""
    stroke_mm = max(0.001, float(config.get("gripper", {}).get("strokeMm", 10.0)))
    hw_targets: dict[str, dict[str, Any]] = {}
    dataset_action_14d = [0.0] * 14

    for op_idx, op_side in enumerate(("left", "right")):
        offset = op_idx * 7
        hw_side = hardware_side_for_operator_side(op_side)
        origin_ui = origin_ui_by_hw[hw_side]
        low_abs, high_abs = limits_by_hw[hw_side]

        x_m, y_m, z_m, rx_rad, rz_rad, ry_rad, grip_m = action_14d[offset : offset + 7]
        # mapper [x, y, z, rx, rz, ry] -> 硬件 UI [X_um, Y_um, Z_um, Roll_deg, Pitch_deg, Yaw_deg]
        rel_ui = [
            x_m * 1e6,
            y_m * 1e6,
            z_m * 1e6,
            math.degrees(rx_rad),
            math.degrees(ry_rad),
            math.degrees(rz_rad),
        ]
        abs_ui = [
            min(max(origin_ui[i] + rel_ui[i], float(low_abs[i])), float(high_abs[i]))
            for i in range(6)
        ]
        clamped_rel = [abs_ui[i] - origin_ui[i] for i in range(6)]
        raw_opening_mm = min(max(grip_m * 2000.0, 0.0), stroke_mm)
        safe_opening_mm = protected_gripper_target_mm(config, raw_opening_mm)

        hw_targets[hw_side] = {
            "absUi": abs_ui,
            "relUi": clamped_rel,
            "low": list(low_abs),
            "high": list(high_abs),
            "gripperMm": safe_opening_mm,
        }
        # 数据集契约（appstation.dual_arm.operator_sides.v2）：操作者左 0..6、操作者右 7..13，平移 um、旋转 0.001 deg、夹爪 mm
        dataset_action_14d[offset + 0] = clamped_rel[0]
        dataset_action_14d[offset + 1] = clamped_rel[1]
        dataset_action_14d[offset + 2] = clamped_rel[2]
        dataset_action_14d[offset + 3] = clamped_rel[3] * 1000.0
        dataset_action_14d[offset + 4] = clamped_rel[4] * 1000.0
        dataset_action_14d[offset + 5] = clamped_rel[5] * 1000.0
        dataset_action_14d[offset + 6] = safe_opening_mm

    return hw_targets, dataset_action_14d


@dataclass
class _SourcePacket:
    left: HandInput | None = None
    right: HandInput | None = None
    head_tracked: bool = False
    stamp_s: float = 0.0
    frame_override: str | None = None


class _XRoboSource:
    """轻量化 XRoboToolkit SDK 后台轮询源（优先路径，零 ROS 2）。"""

    def __init__(self, sdk_module: str = "xrobotoolkit_sdk", poll_hz: float = 120.0, stale_s: float = 0.2) -> None:
        self.sdk_module = sdk_module
        self.poll_hz = max(20.0, float(poll_hz))
        self.stale_s = max(0.05, float(stale_s))
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._sdk: Any = None
        self._poller: XRoboPoller | None = None
        self._latest: _SourcePacket | None = None
        self._error: str = ""
        self._frames = 0
        self._hz_window_start = time.monotonic()
        self._hz_window_count = 0
        self._measured_hz = 0.0

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._error = ""
        try:
            sdk = importlib.import_module(self.sdk_module)
            if hasattr(sdk, "init"):
                sdk.init()
            self._sdk = sdk
            self._poller = XRoboPoller(sdk, stale_s=self.stale_s)
        except Exception as exc:  # noqa: BLE001
            self._error = (
                f"无法初始化 {self.sdk_module}（请确认已安装 xrobotoolkit-sdk 且 XRoboToolkit-PC-Service 已启动）: {exc}"
            )
            raise RuntimeError(self._error) from exc
        self._thread = threading.Thread(target=self._run, name="pico-xrobot-poller", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        period = 1.0 / self.poll_hz
        while not self._stop.is_set():
            t0 = time.monotonic()
            poller = self._poller
            if poller is not None:
                frame = poller.poll()
                if frame is not None:
                    lh, rh = xrobot_frame_to_hands(frame)
                    with self._lock:
                        self._latest = _SourcePacket(
                            left=lh,
                            right=rh,
                            head_tracked=frame.head_tracked,
                            stamp_s=frame.received_monotonic,
                        )
                        self._frames += 1
                        self._hz_window_count += 1
                        dt_w = frame.received_monotonic - self._hz_window_start
                        if dt_w >= 0.5:
                            self._measured_hz = self._hz_window_count / dt_w
                            self._hz_window_start = frame.received_monotonic
                            self._hz_window_count = 0
            sleep_s = period - (time.monotonic() - t0)
            if sleep_s > 0.0:
                self._stop.wait(sleep_s)

    def latest(self) -> _SourcePacket | None:
        with self._lock:
            return self._latest

    def stats(self) -> dict[str, Any]:
        with self._lock:
            poller_stats = dict(self._poller.stats) if self._poller is not None else {}
            age_ms = (
                round((time.monotonic() - self._latest.stamp_s) * 1000.0, 1)
                if self._latest is not None
                else None
            )
            return {
                "transport": "xrobotoolkit",
                "sdkModule": self.sdk_module,
                "connected": bool(self._poller is not None and self._poller.connected),
                "frames": self._frames,
                "measuredHz": round(self._measured_hz, 1),
                "ageMs": age_ms,
                "error": self._error,
                **poller_stats,
            }

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._thread = None
        if self._sdk is not None:
            close_fn = getattr(self._sdk, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:  # noqa: BLE001
                    pass
            self._sdk = None
        self._poller = None


class _UdpSource:
    """轻量化 UDP 49100 JSON 接收源（备用，兼容 PICO Unity OpenXR 发包端，零 ROS 2）。"""

    def __init__(self, host: str = "0.0.0.0", port: int = 49100, stale_s: float = 0.2) -> None:
        self.host = str(host or "0.0.0.0")
        self.port = int(port)
        self.stale_s = max(0.05, float(stale_s))
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._latest: _SourcePacket | None = None
        self._error = ""
        self._frames = 0
        self._dropped = 0
        self._hz_window_start = time.monotonic()
        self._hz_window_count = 0
        self._measured_hz = 0.0

    @property
    def bound_port(self) -> int:
        if self._sock is None:
            return self.port
        try:
            return int(self._sock.getsockname()[1])
        except OSError:
            return self.port

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._error = ""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 262144)
        except OSError:
            pass
        try:
            sock.bind((self.host, self.port))
        except OSError as exc:
            sock.close()
            self._error = f"无法监听 PICO UDP {self.host}:{self.port}: {exc}"
            raise RuntimeError(self._error) from exc
        sock.settimeout(0.1)
        self._sock = sock
        self._thread = threading.Thread(target=self._run, name="pico-udp-rx", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        sock = self._sock
        if sock is None:
            return
        while not self._stop.is_set():
            try:
                raw, _addr = sock.recvfrom(65535)
            except TimeoutError:
                continue
            except OSError:
                break
            # 排空积压队列，始终消费最新一包（零排队延迟）。
            sock.setblocking(False)
            restore_failed = False
            try:
                for _ in range(32):
                    try:
                        raw, _addr = sock.recvfrom(65535)
                    except BlockingIOError:
                        break
            finally:
                try:
                    sock.settimeout(0.1)
                except OSError:
                    restore_failed = True
            if restore_failed:
                break
            now_s = time.monotonic()
            try:
                pkt = json.loads(raw.decode("utf-8"))
                if not isinstance(pkt, dict):
                    continue
                pkt_frame = str(pkt.get("frame", "")).strip().lower()
                frame_override: str | None = pkt_frame if pkt_frame in VALID_PICO_FRAMES else None
                if frame_override is None and "unity" in str(pkt.get("source", "")).lower():
                    frame_override = "unity_lhs"
                lh = hand_from_json_dict(pkt.get("left"))
                rh = hand_from_json_dict(pkt.get("right"))
                head_raw = pkt.get("head")
                head_tracked = isinstance(head_raw, dict) and "position" in head_raw
                if lh is not None:
                    lh.timestamp = now_s
                if rh is not None:
                    rh.timestamp = now_s
                with self._lock:
                    self._latest = _SourcePacket(
                        left=lh,
                        right=rh,
                        head_tracked=head_tracked,
                        stamp_s=now_s,
                        frame_override=frame_override,
                    )
                    self._frames += 1
                    self._hz_window_count += 1
                    dt_w = now_s - self._hz_window_start
                    if dt_w >= 0.5:
                        self._measured_hz = self._hz_window_count / dt_w
                        self._hz_window_start = now_s
                        self._hz_window_count = 0
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._dropped += 1
                    self._error = f"无效 UDP JSON 包: {exc}"

    def latest(self) -> _SourcePacket | None:
        with self._lock:
            return self._latest

    def stats(self) -> dict[str, Any]:
        with self._lock:
            now_s = time.monotonic()
            connected = self._latest is not None and (now_s - self._latest.stamp_s) <= self.stale_s
            age_ms = round((now_s - self._latest.stamp_s) * 1000.0, 1) if self._latest is not None else None
            return {
                "transport": "udp",
                "host": self.host,
                "port": self.bound_port,
                "connected": connected,
                "frames": self._frames,
                "dropped": self._dropped,
                "measuredHz": round(self._measured_hz, 1),
                "ageMs": age_ms,
                "error": self._error,
            }

    def close(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._thread = None


class PicoTeleopService:
    """管理 PICO-4 遥操作输入源、除颤映射循环、安全门控、HAL DDS 下发与 PGEA 夹爪联动。"""

    def __init__(
        self,
        settings: SettingsService,
        hal: HalClient,
        logs: LogService,
        *,
        pgea_gripper: Any | None = None,
        safety: MotionSafetyGate | None = None,
        telemetry: Any | None = None,
        on_episode_event: Callable[[str], Awaitable[None] | None] | None = None,
        on_return_home: Callable[[], Awaitable[None] | None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.hal = hal
        self.logs = logs
        self.pgea_gripper = pgea_gripper
        self.safety = safety if safety is not None else MotionSafetyGate()
        self.telemetry = telemetry
        self._on_episode_event = on_episode_event
        self._on_return_home = on_return_home
        self._clock = clock

        self._lock = threading.RLock()
        self._transition_lock = asyncio.Lock()
        self._source: _XRoboSource | _UdpSource | None = None
        self._source_kind: str = "xrobotoolkit"
        self._mapper: BimanualTeleopMapper = BimanualTeleopMapper()
        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        self._arm_sources: set[str] = set()
        self._recording_preparing = False
        self._estop_latched = False
        self._force_latched = False
        self._watchdog_tripped = False
        self._synced_initial = False
        self._last_error = ""
        self._last_block_reason = ""
        self._last_mapper_status: dict[str, Any] = self._mapper.status_dict()
        self._last_hands: dict[str, dict[str, Any]] = {"left": {}, "right": {}}
        self._last_sent_motion: dict[str, list[float]] = {}
        self._last_sent_gripper: dict[str, tuple[float, float]] = {}
        # 夹爪对位接管标志（按硬件侧索引）：启动/重连/急停/看门狗/手柄休眠后复位，须扳机对准当前开口再接管。
        self._gripper_synced: dict[str, bool] = {"left": False, "right": False}
        self._last_step_s: float | None = None
        self._loop_hz_measured = 0.0
        self._loop_tick_count = 0
        self._loop_window_start = clock()
        self._commands_sent = 0
        self._sdk_module_name = "xrobotoolkit_sdk"
        # 14 维绝对目标历史（操作者侧、数据集单位：um / mdeg / mm），供录制器对齐 action。
        self._action_history: deque[tuple[float, list[float]]] = deque(maxlen=1500)
        self._recent_events: deque[dict[str, Any]] = deque(maxlen=30)

    def set_callbacks(
        self,
        *,
        on_episode_event: Callable[[str], Awaitable[None] | None] | None = None,
        on_return_home: Callable[[], Awaitable[None] | None] | None = None,
    ) -> None:
        if on_episode_event is not None:
            self._on_episode_event = on_episode_event
        if on_return_home is not None:
            self._on_return_home = on_return_home

    def set_estop_latched(self, latched: bool) -> None:
        with self._lock:
            self._estop_latched = bool(latched)
            if latched:
                self._mapper.release_clutches()
                self._reset_gripper_pickup()

    def set_force_latched(self, latched: bool) -> None:
        with self._lock:
            self._force_latched = bool(latched)
            if latched:
                self._mapper.release_clutches()
                self._reset_gripper_pickup()

    def _reset_gripper_pickup(self, hw_side: str | None = None) -> None:
        if hw_side is None:
            self._gripper_synced["left"] = False
            self._gripper_synced["right"] = False
            self._last_sent_gripper.clear()
        else:
            self._gripper_synced[hw_side] = False
            self._last_sent_gripper.pop(hw_side, None)

    def control_active(self) -> bool:
        return bool(self._arm_sources) and self._task is not None and not self._task.done()

    def latest_action_at(self, target_monotonic_s: float, max_age_s: float = 0.5) -> list[float] | None:
        """查询给定单调时刻之前最近一条 14 维 PICO 绝对动作目标（供录制器写入 action）。"""
        with self._lock:
            best: list[float] | None = None
            best_t: float | None = None
            for stamp_s, vec in reversed(self._action_history):
                if stamp_s <= target_monotonic_s + 0.02:
                    if target_monotonic_s - stamp_s <= max_age_s:
                        best = list(vec)
                        best_t = stamp_s
                    break
            return best if best_t is not None else None

    def _real_mode(self, config: dict[str, Any]) -> bool:
        env = os.environ.get("APPSTATION_HAL_MODE")
        mode = str(env or config.get("hal", {}).get("mode", "real")).lower()
        return mode == "real"

    def _open_source(self, config: dict[str, Any]) -> _XRoboSource | _UdpSource:
        pico = config.get("teleop", {}).get("pico", {}) if isinstance(config.get("teleop"), dict) else {}
        src_kind = str(pico.get("source", "xrobotoolkit")).strip().lower()
        if src_kind not in VALID_PICO_SOURCES:
            src_kind = "xrobotoolkit"
        stale_s = min(max(float(pico.get("watchdogMs", 200.0)) / 1000.0, 0.05), 2.0)
        poll_hz = min(max(float(pico.get("pollHz", 120.0)), 20.0), 240.0)
        if src_kind == "udp":
            host = str(pico.get("udpHost", "0.0.0.0"))
            port = int(pico.get("udpPort", 49100))
            source: _XRoboSource | _UdpSource = _UdpSource(host=host, port=port, stale_s=stale_s)
        elif src_kind == "mock":
            source = _XRoboSource(
                sdk_module="backend.teleop_pico.mock_xrobot_sdk",
                poll_hz=poll_hz,
                stale_s=max(stale_s, 0.5),
            )
        else:
            raw_mod = str(pico.get("sdkModule", "xrobotoolkit_sdk")).strip() or "xrobotoolkit_sdk"
            if raw_mod == "xrobotoolkit_sdk" and not self._real_mode(config):
                sdk_module = "backend.teleop_pico.mock_xrobot_sdk"
                stale_s = max(stale_s, 0.5)
            else:
                sdk_module = raw_mod
            source = _XRoboSource(sdk_module=sdk_module, poll_hz=poll_hz, stale_s=stale_s)
        source.start()
        self._source_kind = src_kind
        return source

    async def start(
        self,
        source: str = "teleop-connect",
        home_side: str | None = None,
        *,
        pre_home: bool = True,
        prepare_only: bool = False,
    ) -> dict[str, Any]:
        """启动 PICO-4 遥操作（按来源引用计数共享，支持录制准备阶段冻结）。"""
        _ = (home_side, pre_home)
        async with self._transition_lock:
            config = await asyncio.to_thread(self.settings.get_config)
            if self._estop_latched or self.safety.latched or bool(getattr(self.telemetry, "estop_active", False)):
                raise RuntimeError("急停处于激活状态，请先安全复位后再启动 PICO-4 遥操作")
            if self._force_latched:
                raise RuntimeError("力安全保护处于锁存状态，请先安全复位后再启动 PICO-4 遥操作")
            self._arm_sources.add(source)
            if source == "recording" and prepare_only:
                self._recording_preparing = True

            # 同步映射器配置
            with self._lock:
                pico_cfg = config.get("teleop", {}).get("pico", {}) if isinstance(config.get("teleop"), dict) else {}
                self._sdk_module_name = str(pico_cfg.get("sdkModule", "xrobotoolkit_sdk")).strip() or "xrobotoolkit_sdk"
                self._mapper.reconfigure(pico_config_from_app_config(config))
                self._watchdog_tripped = False
                self._last_error = ""

            # 同步当前实测位置，确保首次启动零跳变；读取失败或数值无效直接拒绝启动（严禁回退全零）
            opened_new_source = False
            if self._source is None:
                try:
                    self._source = await asyncio.to_thread(self._open_source, config)
                    opened_new_source = True
                except Exception as exc:
                    self._arm_sources.discard(source)
                    self._last_error = str(exc)
                    if source == "recording":
                        self._recording_preparing = False
                    raise

            with self._lock:
                self._reset_gripper_pickup()

            try:
                await self._sync_initial_state(config)
            except Exception as exc:
                self._arm_sources.discard(source)
                self._last_error = str(exc)
                if source == "recording":
                    self._recording_preparing = False
                if opened_new_source and not self._arm_sources and self._source is not None:
                    src_to_close = self._source
                    self._source = None
                    await asyncio.to_thread(src_to_close.close)
                raise

            if self.pgea_gripper is not None:
                self.pgea_gripper.set_teleop_active(True)

            if self._task is None or self._task.done():
                self._stop_event = asyncio.Event()
                self._last_step_s = None
                self._task = asyncio.create_task(self._bridge_loop(), name="pico-teleop-bridge")
                self.logs.info("[HAL]", f"PICO-4 遥操作已启动（来源={self._source_kind}, 入口={source}）")
            return self.status()

    async def release_recording(self) -> None:
        async with self._transition_lock:
            self._recording_preparing = False
            self._synced_initial = False

    async def stop(self, source: str | None = None, *, force: bool = False) -> dict[str, Any]:
        """停止指定来源或强制停止全部 PICO-4 遥操作并下发滑台停止。"""
        async with self._transition_lock:
            if force or source is None:
                self._arm_sources.clear()
                self._recording_preparing = False
            else:
                self._arm_sources.discard(source)
                if source == "recording":
                    self._recording_preparing = False
            if self._arm_sources:
                return self.status()

            was_active = self._task is not None or self._source is not None or bool(self._last_sent_motion)
            if self._stop_event is not None:
                self._stop_event.set()
            task = self._task
            self._task = None
            if task is not None and not task.done():
                try:
                    await asyncio.wait_for(task, timeout=2.0)
                except (TimeoutError, asyncio.CancelledError):
                    task.cancel()

            src = self._source
            self._source = None
            if src is not None:
                await asyncio.to_thread(src.close)

            with self._lock:
                self._mapper.release_clutches()
                self._reset_gripper_pickup()
                self._last_sent_motion.clear()
                self._last_sent_gripper.clear()
                self._synced_initial = False
                self._last_mapper_status = self._mapper.status_dict()

            if self.pgea_gripper is not None:
                self.pgea_gripper.set_teleop_active(False)

            if was_active:
                await self._stop_active_motion_sides()
                self.logs.info("[HAL]", "PICO-4 遥操作已停止")
            return self.status()

    async def shutdown(self) -> None:
        await self.stop(force=True)

    async def _stop_active_motion_sides(self) -> None:
        for side in ("left", "right"):
            try:
                await self.hal.command("motion.teleop_stop_side", {"side": side})
            except Exception:  # noqa: BLE001
                pass

    def _live_pgea_opening_mm(self, config: dict[str, Any], hw_side: str) -> float | None:
        """读取已确认在线且已初始化的夹爪实测开口；离线/未初始化/锁存断使能时返回 None（拒绝对位接管）。"""
        if self.pgea_gripper is not None:
            latest_snap_fn = getattr(self.pgea_gripper, "latest_snapshot", None)
            if callable(latest_snap_fn):
                snap = latest_snap_fn(hw_side)
                if snap is not None:
                    if (
                        not snap.online
                        or not snap.initialized
                        or snap.disable_latched
                        or not math.isfinite(snap.opening_mm)
                    ):
                        return None
                    return float(snap.opening_mm)
                return None
            val = self.pgea_gripper.latest_opening_mm(hw_side)
            return float(val) if val is not None and math.isfinite(val) else None
        if self.telemetry is not None:
            pos = getattr(self.telemetry, "gripper_positions", None)
            idx = 0 if hw_side == "left" else 1
            if isinstance(pos, list) and len(pos) > idx:
                v = float(pos[idx])
                if math.isfinite(v) and v >= 0.0:
                    return v
        return None

    def _raw_trigger_opening_mm(self, config: dict[str, Any], hand: HandInput | None) -> float | None:
        if hand is None or not hand.tracked:
            return None
        stroke_mm = max(0.001, float(config.get("gripper", {}).get("strokeMm", 10.0)))
        grip_cfg = self._mapper.cfg.get("gripper", {})
        dz_trig = float(self._mapper.cfg.get("deadzone", {}).get("trigger", 0.02))
        trig = max(0.0, min(1.0, float(hand.trigger)))
        if trig < dz_trig:
            trig = 0.0
        invert = bool(grip_cfg.get("invert_trigger", True))
        frac = (1.0 - trig) if invert else trig
        raw_mm = min(max(frac * stroke_mm, 0.0), stroke_mm)
        return protected_gripper_target_mm(config, raw_mm)

    def _read_pgea_openings(self, config: dict[str, Any]) -> dict[str, float]:
        stroke = max(0.001, float(config.get("gripper", {}).get("strokeMm", 10.0)))
        out = {"left": stroke, "right": stroke}
        for side in ("left", "right"):
            live_val = self._live_pgea_opening_mm(config, side)
            if live_val is not None:
                out[side] = live_val
        return out

    async def _sync_initial_state(self, config: dict[str, Any]) -> None:
        try:
            motion = await self.hal.motion_state()
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"无法读取机械臂当前位置，拒绝启动 PICO-4 遥操作: {exc}") from exc
        if bool(motion.get("estop_active", False)):
            self.set_estop_latched(True)
            raise RuntimeError("机械臂急停处于激活状态，拒绝启动 PICO-4 遥操作")
        openings = self._read_pgea_openings(config)
        state_14d, origin_ui_by_hw, limits_by_hw = hardware_to_mapper_state_14d(
            config,
            motion,
            openings,
            strict=True,
            require_pulses=self._real_mode(config),
        )
        jlimits = legacy_joint_limits_for_mapper(config, origin_ui_by_hw, limits_by_hw)
        with self._lock:
            self._mapper.set_joint_limits(jlimits)
            self._mapper.sync_action_to_measured(state_14d)
            self._synced_initial = True

    def _active_hardware_sides(self, config: dict[str, Any]) -> list[str]:
        teleop = config.get("teleop", {}) if isinstance(config.get("teleop"), dict) else {}
        sides = [side for side in ("left", "right") if bool(teleop.get(f"{side}Connected", False))]
        return sides or ["left", "right"]

    async def _bridge_loop(self) -> None:
        assert self._stop_event is not None
        while not self._stop_event.is_set():
            t0 = self._clock()
            try:
                config = await asyncio.to_thread(self.settings.get_config)
                pico_cfg = config.get("teleop", {}).get("pico", {}) if isinstance(config.get("teleop"), dict) else {}
                loop_hz = min(max(float(pico_cfg.get("loopHz", 50.0)), 10.0), 100.0)
                period = 1.0 / loop_hz
                await self.step_once(config)
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                self._last_error = str(exc)
                self.logs.warning("[HAL]", f"PICO-4 桥接循环异常: {exc}")
                period = 0.05

            elapsed = self._clock() - t0
            self._loop_tick_count += 1
            win_dt = self._clock() - self._loop_window_start
            if win_dt >= 0.5:
                self._loop_hz_measured = self._loop_tick_count / win_dt
                self._loop_tick_count = 0
                self._loop_window_start = self._clock()
            sleep_s = max(0.001, period - elapsed)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=sleep_s)
            except TimeoutError:
                pass

    async def step_once(self, config: dict[str, Any], *, injected_packet: _SourcePacket | None = None) -> dict[str, Any]:
        """执行单拍 PICO-4 映射、安全检查与目标下发（独立暴露便于精确单元测试）。"""
        now_s = self._clock()
        dt = 0.02 if self._last_step_s is None else min(max(now_s - self._last_step_s, 1e-3), 0.1)
        self._last_step_s = now_s

        # 1. 安全门控：急停、力安全锁存、录制准备冻结
        estop = self._estop_latched or self.safety.latched or bool(getattr(self.telemetry, "estop_active", False))
        force_latched = self._force_latched
        if estop or force_latched or self._recording_preparing:
            reason = (
                "急停已激活" if estop else ("力安全保护已锁存" if force_latched else "录制起点准备中")
            )
            with self._lock:
                was_clutched = self._mapper._arms["left"].clutched or self._mapper._arms["right"].clutched
                self._mapper.release_clutches()
                self._reset_gripper_pickup()
                self._last_block_reason = reason
                self._last_mapper_status = self._mapper.status_dict()
            if was_clutched:
                await self._stop_active_motion_sides()
            return self.status()

        self._last_block_reason = ""

        # 2. 获取最新手柄包并检查 200 ms 新鲜度看门狗
        pkt = injected_packet if injected_packet is not None else (self._source.latest() if self._source is not None else None)
        watchdog_s = float(self._mapper.cfg.get("safety", {}).get("watchdog_timeout_s", 0.2))
        if pkt is None or (now_s - pkt.stamp_s) > watchdog_s:
            with self._lock:
                had_activity = (
                    self._mapper._arms["left"].clutched
                    or self._mapper._arms["right"].clutched
                    or (pkt is not None and not self._watchdog_tripped)
                )
                self._mapper.release_clutches()
                self._reset_gripper_pickup()
                if pkt is not None:
                    self._watchdog_tripped = True
                self._last_mapper_status = self._mapper.status_dict()
            if had_activity:
                self.logs.warning("[HAL]", f"PICO-4 输入超时（>{watchdog_s * 1000:.0f} ms），已自动释放离合并停机")
                await self._stop_active_motion_sides()
            return self.status()

        self._watchdog_tripped = False
        if pkt.frame_override and pkt.frame_override != self._mapper.cfg.get("input_frame"):
            with self._lock:
                self._mapper.cfg["input_frame"] = pkt.frame_override

        # 3. 读取 HAL 运动实测 + PGEA 夹爪实测，保持离合零跳变；反馈无效时绝不回退全零
        try:
            motion = await self.hal.motion_state()
        except Exception as exc:  # noqa: BLE001
            self._last_error = f"读取运动状态失败: {exc}"
            self._last_block_reason = "运动状态读取失败"
            with self._lock:
                self._mapper.release_clutches()
                self._reset_gripper_pickup()
            return self.status()
        if bool(motion.get("estop_active", False)):
            self.set_estop_latched(True)
            await self._stop_active_motion_sides()
            return self.status()

        live_openings = {side: self._live_pgea_opening_mm(config, side) for side in ("left", "right")}
        openings = self._read_pgea_openings(config)
        try:
            state_14d, origin_ui_by_hw, limits_by_hw = hardware_to_mapper_state_14d(
                config,
                motion,
                openings,
                strict=True,
                require_pulses=self._real_mode(config),
            )
        except RuntimeError as exc:
            self._last_error = str(exc)
            self._last_block_reason = "运动状态反馈无效"
            with self._lock:
                self._mapper.release_clutches()
                self._reset_gripper_pickup()
            return self.status()
        jlimits = legacy_joint_limits_for_mapper(config, origin_ui_by_hw, limits_by_hw)

        with self._lock:
            self._mapper.set_joint_limits(jlimits)
            if not self._synced_initial:
                self._mapper.sync_action_to_measured(state_14d)
                self._synced_initial = True
            else:
                self._mapper.set_measured_state(state_14d)
            action_14d, m_status = self._mapper.step(
                pkt.left,
                pkt.right,
                dt,
                now=now_s,
                apply_reset_home=False,
            )
            self._last_mapper_status = m_status
            self._last_hands = {
                "left": self._hand_summary(pkt.left),
                "right": self._hand_summary(pkt.right),
            }

        # 4. 处理离散按键事件（X 切档、Y 锁旋转、A 录制起止、B 安全回原点）
        for ev in m_status.get("events", []):
            self._recent_events.append({"ts": now_ms(), "event": ev})
            self.logs.info("[HAL]", f"PICO-4 按键事件: {ev}")
            if ev.startswith("episode:") and self._on_episode_event is not None:
                res = self._on_episode_event(ev.split(":", 1)[1])
                if asyncio.iscoroutine(res):
                    await res
            elif ev == "reset_home" and self._on_return_home is not None:
                res = self._on_return_home()
                if asyncio.iscoroutine(res):
                    await res

        # 5. 转换为硬件侧绝对目标并经软限位与 ICF 夹爪保护裁剪 + 实机夹爪对位接管（防启动/重连松爪）
        hw_targets, dataset_action_14d = mapper_action_to_hardware_targets(
            config, action_14d, origin_ui_by_hw, limits_by_hw
        )
        grip_cfg_app = config.get("teleop", {}).get("pico", {}).get("gripper", {})
        pickup_enabled = bool(grip_cfg_app.get("pickupEnabled", True)) if isinstance(grip_cfg_app, dict) else True
        pickup_tol_mm = max(0.05, float(grip_cfg_app.get("pickupToleranceMm", 0.5))) if isinstance(grip_cfg_app, dict) else 0.5
        hands_by_op = {"left": pkt.left, "right": pkt.right}
        for op_idx, op_side in enumerate(("left", "right")):
            hw_side = hardware_side_for_operator_side(op_side)
            op_hand = hands_by_op[op_side]
            actual_mm = live_openings[hw_side]
            if not pickup_enabled:
                hw_targets[hw_side]["gripperSynced"] = bool(op_hand is not None and op_hand.tracked)
                continue
            # 手柄失踪/休眠或夹爪离线/未初始化：立即放弃接管，恢复后重新对位
            if op_hand is None or not op_hand.tracked or actual_mm is None:
                with self._lock:
                    self._reset_gripper_pickup(hw_side)
                hold_mm = actual_mm if actual_mm is not None else openings[hw_side]
                hw_targets[hw_side]["gripperSynced"] = False
                hw_targets[hw_side]["gripperMm"] = hold_mm
                dataset_action_14d[op_idx * 7 + 6] = hold_mm
                with self._lock:
                    self._mapper.action[op_idx * 7 + 6] = hold_mm / 2000.0
                continue
            if not self._gripper_synced[hw_side]:
                raw_trig_mm = self._raw_trigger_opening_mm(config, op_hand)
                if raw_trig_mm is not None and abs(raw_trig_mm - actual_mm) <= pickup_tol_mm:
                    with self._lock:
                        self._gripper_synced[hw_side] = True
                        arm_obj = self._mapper._arms[op_side]
                        if arm_obj.gripper_filter is not None:
                            arm_obj.gripper_filter.reset([actual_mm / 2000.0])
                        self._mapper.action[op_idx * 7 + 6] = actual_mm / 2000.0
                    hw_targets[hw_side]["gripperSynced"] = True
                    hw_targets[hw_side]["gripperMm"] = raw_trig_mm
                    dataset_action_14d[op_idx * 7 + 6] = raw_trig_mm
                    self.logs.info("[GRIPPER]", f"PICO-4 {op_side}夹爪已完成对位接管（当前 {actual_mm:.2f} mm）")
                else:
                    hw_targets[hw_side]["gripperSynced"] = False
                    hw_targets[hw_side]["gripperMm"] = actual_mm
                    dataset_action_14d[op_idx * 7 + 6] = actual_mm
                    with self._lock:
                        self._mapper.action[op_idx * 7 + 6] = actual_mm / 2000.0
            else:
                hw_targets[hw_side]["gripperSynced"] = True

        with self._lock:
            self._action_history.append((now_s, dataset_action_14d))

        # 6. 串行下发至已连接硬件侧（HAL DDS motion.replay_absolute_target + PGEA 串口）
        active_sides = self._active_hardware_sides(config)
        teleop_cfg = config.get("teleop", {}) if isinstance(config.get("teleop"), dict) else {}
        real_mode = self._real_mode(config)
        instance_id = ""
        if real_mode:
            try:
                instance_id = await require_current_work_origin(config, self.hal, active_sides)
            except Exception as exc:  # noqa: BLE001
                self._last_block_reason = f"工作原点未就绪: {exc}"
                return self.status()

        profile = replay_motion_profile(config)
        for hw_side in active_sides:
            target = hw_targets[hw_side]
            abs_ui = target["absUi"]
            prev = self._last_sent_motion.get(hw_side)
            changed = prev is None or any(
                abs(abs_ui[i] - prev[i]) >= (MOTION_DEADBAND_UM if i < 3 else MOTION_DEADBAND_DEG)
                for i in range(6)
            )
            if changed:
                enabled_axes = teleop_cfg.get(f"{hw_side}EnabledAxes", [True] * 6)
                payload = {
                    "side": hw_side,
                    "deltas": dict(zip(AXES, abs_ui)),
                    "expectedInstanceId": instance_id,
                    "enabledAxes": list(enabled_axes)[:6],
                    "syncZeroDeltaTarget": True,
                    "softLimitMin": target["low"],
                    "softLimitMax": target["high"],
                    "translationStepLimitPulse": float(teleop_cfg.get("translationStepLimitPulse", 4000.0)),
                    "rotationStepLimitPulse": float(teleop_cfg.get("rotationStepLimitPulse", 1250.0)),
                    **profile,
                }
                await self.hal.command("motion.replay_absolute_target", payload)
                self._last_sent_motion[hw_side] = list(abs_ui)
                self._commands_sent += 1

            # PGEA 夹爪目标下发（未完成对位接管绝不下发；已接管后按死区 + 50 ms 保活）
            if self.pgea_gripper is not None and bool(target.get("gripperSynced", False)):
                grip_mm = float(target["gripperMm"])
                prev_g = self._last_sent_gripper.get(hw_side)
                if prev_g is None or abs(grip_mm - prev_g[0]) >= GRIPPER_DEADBAND_MM or (now_s - prev_g[1]) >= GRIPPER_HEARTBEAT_S:
                    self.pgea_gripper.submit_teleop_target(config, hw_side, grip_mm)
                    self._last_sent_gripper[hw_side] = (grip_mm, now_s)

        self._last_error = ""
        return self.status()

    @staticmethod
    def _hand_summary(hand: HandInput | None) -> dict[str, Any]:
        if hand is None:
            return {"tracked": False, "trigger": 0.0, "grip": 0.0, "thumbstick": [0.0, 0.0]}
        return {
            "tracked": bool(hand.tracked),
            "position": [round(v, 4) for v in hand.position] if hand.position is not None else None,
            "trigger": round(float(hand.trigger), 3),
            "grip": round(float(hand.grip), 3),
            "thumbstick": [round(float(hand.thumbstick[0]), 3), round(float(hand.thumbstick[1]), 3)],
            "primary": bool(hand.primary_button),
            "secondary": bool(hand.secondary_button),
        }

    # ---------------- 热更新控制接口 ----------------

    def set_gear(self, preset: str | int | None = None) -> dict[str, Any]:
        with self._lock:
            scales = self._mapper.cfg.get("scales", {})
            order = list(scales.get("preset_order", VALID_PICO_PRESETS))
            presets = scales.get("presets", {})
            if preset is None or preset == "cycle":
                self._mapper._cycle_preset()
            elif isinstance(preset, int) and not isinstance(preset, bool):
                if preset < 0 or preset >= len(order):
                    raise ValueError(f"档位索引越界: {preset}（可选 0..{len(order) - 1}）")
                self._mapper.reconfigure({"scales": {"active_preset": order[preset]}})
            else:
                preset_key = str(preset)
                if preset_key not in presets:
                    raise ValueError(f"未知档位: {preset_key}")
                self._mapper.reconfigure({"scales": {"active_preset": preset_key}})
            self._last_mapper_status = self._mapper.status_dict()
        return self.status()

    def set_rotation_lock(self, locked: bool) -> dict[str, Any]:
        with self._lock:
            self._mapper.reconfigure({"scales": {"rotation_locked": bool(locked)}})
            self._last_mapper_status = self._mapper.status_dict()
        return self.status()

    def set_filter(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        method_norm = str(method).strip().lower()
        if method_norm not in SUPPORTED_FILTER_METHODS:
            raise ValueError(f"不支持的除颤滤波器: {method}，可选 {SUPPORTED_FILTER_METHODS}")
        updates: dict[str, Any] = {"filter": {"method": method_norm}}
        if isinstance(params, dict) and params:
            updates["filter"][method_norm] = copy.deepcopy(params)
        with self._lock:
            self._mapper.reconfigure(updates)
            self._last_mapper_status = self._mapper.status_dict()
        return self.status()

    def reconfigure_from_config(self, config: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            pico_cfg = config.get("teleop", {}).get("pico", {}) if isinstance(config.get("teleop"), dict) else {}
            src = str(pico_cfg.get("source", self._source_kind)).strip().lower()
            if src in VALID_PICO_SOURCES and self._source is None:
                self._source_kind = src
            raw_mod = str(pico_cfg.get("sdkModule", self._sdk_module_name)).strip()
            if raw_mod:
                self._sdk_module_name = raw_mod
            prev_invert = bool(self._mapper.cfg.get("gripper", {}).get("invert_trigger", True))
            prev_gmode = str(self._mapper.cfg.get("gripper", {}).get("mode", "analog_trigger"))
            new_cfg = pico_config_from_app_config(config)
            self._mapper.reconfigure(new_cfg)
            if (
                bool(self._mapper.cfg.get("gripper", {}).get("invert_trigger", True)) != prev_invert
                or str(self._mapper.cfg.get("gripper", {}).get("mode", "analog_trigger")) != prev_gmode
            ):
                self._reset_gripper_pickup()
            self._last_mapper_status = self._mapper.status_dict()
        return self.status()

    def _check_sdk_available(self, config: dict[str, Any] | None = None) -> bool:
        mod_name = self._sdk_module_name
        if isinstance(config, dict):
            pico_cfg = config.get("teleop", {}).get("pico", {}) if isinstance(config.get("teleop"), dict) else {}
            mod_name = str(pico_cfg.get("sdkModule", mod_name)).strip() or mod_name
        try:
            return importlib.util.find_spec(mod_name) is not None
        except (ImportError, ValueError):
            return False

    def status(self, config: dict[str, Any] | None = None) -> dict[str, Any]:
        src_stats = self._source.stats() if self._source is not None else {
            "transport": self._source_kind,
            "connected": False,
            "frames": 0,
            "measuredHz": 0.0,
            "ageMs": None,
            "error": self._last_error,
        }
        with self._lock:
            m = copy.deepcopy(self._last_mapper_status)
            hands = copy.deepcopy(self._last_hands)
            events = list(self._recent_events)[-10:]
            scales_cfg = self._mapper.cfg.get("scales", {})
            presets_cfg = scales_cfg.get("presets", {}) if isinstance(scales_cfg, dict) else {}
            order = list(m.get("preset_order") or scales_cfg.get("preset_order") or VALID_PICO_PRESETS)
            active_preset = str(m.get("active_preset") or "normal")
            gear_index = order.index(active_preset) if active_preset in order else 0
            gear_names = [
                str(presets_cfg.get(k, {}).get("label") or k) if isinstance(presets_cfg.get(k), dict) else str(k)
                for k in order
            ]
            commands_sent = self._commands_sent
        src_connected = bool(src_stats.get("connected", False))
        left_h = hands.get("left") if isinstance(hands.get("left"), dict) else {}
        right_h = hands.get("right") if isinstance(hands.get("right"), dict) else {}
        left_stick = left_h.get("thumbstick") if isinstance(left_h.get("thumbstick"), list) and len(left_h["thumbstick"]) >= 2 else [0.0, 0.0]
        right_stick = right_h.get("thumbstick") if isinstance(right_h.get("thumbstick"), list) and len(right_h["thumbstick"]) >= 2 else [0.0, 0.0]
        filter_method = str(m.get("filter_method", "one_euro"))
        running = self.control_active()
        estop_latched = bool(self._estop_latched or self.safety.latched)
        return {
            "running": running,
            "active": running,
            "source": self._source_kind,
            "mode": str(m.get("mode", "hybrid")),
            "inputFrame": str(m.get("input_frame", "openxr")),
            "armSources": sorted(self._arm_sources),
            "recordingPreparing": self._recording_preparing,
            "connected": src_connected,
            "watchdogTripped": self._watchdog_tripped,
            "estopLatched": estop_latched,
            "forceLatched": self._force_latched,
            "blockReason": self._last_block_reason,
            "error": self._last_error or str(src_stats.get("error", "")),
            "loopHz": round(self._loop_hz_measured, 1),
            "frameAgeMs": src_stats.get("ageMs"),
            "framesReceived": int(src_stats.get("frames", 0)),
            "commandsSent": commands_sent,
            "sdkAvailable": self._check_sdk_available(config),
            "gearPreset": active_preset,
            "gearPresetKeys": order,
            "gearPresetNames": gear_names,
            "gearIndex": gear_index,
            "gearName": str(m.get("preset_label", active_preset)),
            "gearScale": float(m.get("translation_scale") or 0.05),
            "rotationLocked": bool(m.get("rotation_locked", False)),
            "filterType": filter_method,
            "filterEnabled": filter_method != "none",
            "left": {
                "tracked": bool(left_h.get("tracked", False)),
                "connected": bool(src_connected and left_h.get("tracked", False)),
                "clutch": bool(m.get("left_clutched", False)),
                "gripperSynced": bool(self._gripper_synced[hardware_side_for_operator_side("left")]),
                "trigger": float(left_h.get("trigger", 0.0)),
                "grip": float(left_h.get("grip", 0.0)),
                "stick": [float(left_stick[0]), float(left_stick[1])],
                "buttonX": bool(left_h.get("primary", False)),
                "buttonY": bool(left_h.get("secondary", False)),
            },
            "right": {
                "tracked": bool(right_h.get("tracked", False)),
                "connected": bool(src_connected and right_h.get("tracked", False)),
                "clutch": bool(m.get("right_clutched", False)),
                "gripperSynced": bool(self._gripper_synced[hardware_side_for_operator_side("right")]),
                "trigger": float(right_h.get("trigger", 0.0)),
                "grip": float(right_h.get("grip", 0.0)),
                "stick": [float(right_stick[0]), float(right_stick[1])],
                "buttonA": bool(right_h.get("primary", False)),
                "buttonB": bool(right_h.get("secondary", False)),
            },
            "gripperSynced": dict(self._gripper_synced),
            "sourceStats": src_stats,
            "hands": hands,
            "recentEvents": events,
            **m,
        }
