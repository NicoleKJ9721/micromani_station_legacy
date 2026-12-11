# 阅读导航 04｜后端业务与采集
# 职责：离线无头盔测试用纯 Python Mock XRoboToolkit SDK。
# 先看：init → get_left_controller_pose → get_right_controller_pose → get_left_grip。
# 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。

"""纯 Python 模拟 xrobotoolkit_sdk，用于无 PICO-4 硬件时的联调与自动化测试。"""
from __future__ import annotations

import math
import time

_T0: float = 0.0
_INITIALIZED: bool = False


def _quat_from_euler_xyz(rx: float, ry: float, rz: float) -> list[float]:
    cx, sx = math.cos(rx * 0.5), math.sin(rx * 0.5)
    cy, sy = math.cos(ry * 0.5), math.sin(ry * 0.5)
    cz, sz = math.cos(rz * 0.5), math.sin(rz * 0.5)
    return [
        sx * cy * cz - cx * sy * sz,
        cx * sy * cz + sx * cy * sz,
        cx * cy * sz - sx * sy * cz,
        cx * cy * cz + sx * sy * sz,
    ]


def init() -> None:
    global _T0, _INITIALIZED
    _T0 = time.monotonic()
    _INITIALIZED = True


def close() -> None:
    global _INITIALIZED
    _INITIALIZED = False


def _elapsed() -> float:
    return max(0.0, time.monotonic() - _T0) if _INITIALIZED else 0.0


def get_time_stamp_ns() -> int:
    return int(time.monotonic_ns()) if _INITIALIZED else 0


def get_headset_pose() -> list[float]:
    return [0.0, 1.50, 0.0, 0.0, 0.0, 0.0, 1.0]


def get_left_controller_pose() -> list[float]:
    t = _elapsed()
    w = 2.0 * math.pi * 0.25 * t
    wt = 2.0 * math.pi * 10.0 * t
    pos = [
        -0.20 + 0.06 * math.sin(w) + 0.003 * math.sin(wt),
        1.00 + 0.03 * math.sin(0.5 * w) + 0.003 * math.cos(wt * 1.05),
        -0.35 + 0.04 * (1.0 - math.cos(w)) + 0.003 * math.sin(wt * 0.95),
    ]
    return pos + _quat_from_euler_xyz(0.12 * math.sin(w), 0.10 * math.sin(w), 0.08 * math.sin(w))


def get_right_controller_pose() -> list[float]:
    t = _elapsed()
    w = 2.0 * math.pi * 0.25 * t
    wt = 2.0 * math.pi * 10.0 * t
    pos = [
        0.20 - 0.06 * math.sin(w) + 0.003 * math.cos(wt),
        1.00 + 0.03 * math.sin(0.5 * w + 0.3) + 0.003 * math.sin(wt * 1.03),
        -0.35 + 0.04 * (1.0 - math.cos(w + 0.4)) + 0.003 * math.cos(wt * 0.97),
    ]
    return pos + _quat_from_euler_xyz(-0.12 * math.sin(w), -0.10 * math.sin(w), -0.08 * math.sin(w))


def get_left_trigger() -> float:
    return 0.5 * (1.0 - math.cos(2.0 * math.pi * 0.25 * _elapsed()))


def get_right_trigger() -> float:
    return 0.5 * (1.0 - math.cos(2.0 * math.pi * 0.25 * _elapsed() + 0.7))


def get_left_grip() -> float:
    return 1.0 if _elapsed() >= 0.2 else 0.0


def get_right_grip() -> float:
    return 1.0 if _elapsed() >= 0.2 else 0.0


def get_left_axis() -> list[float]:
    return [0.0, 0.0]


def get_right_axis() -> list[float]:
    return [0.0, 0.0]


def get_X_button() -> bool:
    return False


def get_Y_button() -> bool:
    return False


def get_A_button() -> bool:
    return False


def get_B_button() -> bool:
    return False


def get_left_menu_button() -> bool:
    return False


def get_right_menu_button() -> bool:
    return False


def get_left_axis_click() -> bool:
    return False


def get_right_axis_click() -> bool:
    return False
