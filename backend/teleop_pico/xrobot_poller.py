# 阅读导航 04｜后端业务与采集
# 职责：轻量化纯 Python XRoboToolkit SDK 轮询与帧去重（不依赖 ROS 2）。
# 先看：XRoboControllerFrame → XRoboFrame → read_xrobot_frame → XRoboPoller → xrobot_frame_to_hands。
# 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。

"""轻量化 XRoboToolkit SDK 纯 Python 轮询器（合并双臂仿真平台与新平台去重/跟踪校验逻辑，零 ROS 2 依赖）。"""
from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .mapper import HandInput

ZERO_POSE: tuple[float, ...] = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)


@dataclass
class XRoboControllerFrame:
    pose: tuple[float, ...] = ZERO_POSE  # (x, y, z, qx, qy, qz, qw) OpenXR 世界坐标系 (m)
    tracked: bool = False
    trigger: float = 0.0
    grip: float = 0.0
    axis: tuple[float, float] = (0.0, 0.0)
    primary: bool = False    # 左 X / 右 A
    secondary: bool = False  # 左 Y / 右 B
    axis_click: bool = False
    menu: bool = False


@dataclass
class XRoboFrame:
    stamp_ns: int
    left: XRoboControllerFrame
    right: XRoboControllerFrame
    head_pose: tuple[float, ...] = ZERO_POSE
    head_tracked: bool = False
    received_monotonic: float = 0.0


def _sanitize_pose(raw: Any) -> tuple[float, ...]:
    if raw is None:
        return ZERO_POSE
    try:
        vals = tuple(float(v) for v in raw)
    except (TypeError, ValueError):
        return ZERO_POSE
    return vals[:7] if len(vals) >= 7 else ZERO_POSE


def is_pose_tracked(pose: tuple[float, ...]) -> bool:
    """7 个分量均有限且四元数模方接近 1 时认为手柄正在跟踪。"""
    if len(pose) < 7 or not all(math.isfinite(v) for v in pose[:7]):
        return False
    qn2 = pose[3] * pose[3] + pose[4] * pose[4] + pose[5] * pose[5] + pose[6] * pose[6]
    return 0.5 < qn2 < 1.5


def _normalize_pose_quat(pose: tuple[float, ...]) -> tuple[float, ...]:
    qn = math.sqrt(pose[3] * pose[3] + pose[4] * pose[4] + pose[5] * pose[5] + pose[6] * pose[6])
    if qn <= 1e-9:
        return (pose[0], pose[1], pose[2], 0.0, 0.0, 0.0, 1.0)
    return (pose[0], pose[1], pose[2], pose[3] / qn, pose[4] / qn, pose[5] / qn, pose[6] / qn)


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def _call_optional(sdk: Any, name: str, default: Any = None) -> Any:
    fn = getattr(sdk, name, None)
    if not callable(fn):
        return default
    return fn()


def _read_controller(sdk: Any, side: str) -> XRoboControllerFrame:
    pose = _sanitize_pose(_call_optional(sdk, f"get_{side}_controller_pose"))
    tracked = is_pose_tracked(pose)
    if tracked:
        pose = _normalize_pose_quat(pose)
    axis_raw = _call_optional(sdk, f"get_{side}_axis")
    if axis_raw is not None and len(axis_raw) >= 2:
        ax = (_safe_float(axis_raw[0]), _safe_float(axis_raw[1]))
    else:
        ax = (0.0, 0.0)
    trigger = max(0.0, min(1.0, _safe_float(_call_optional(sdk, f"get_{side}_trigger", 0.0))))
    grip = max(0.0, min(1.0, _safe_float(_call_optional(sdk, f"get_{side}_grip", 0.0))))
    if side == "left":
        primary = bool(_call_optional(sdk, "get_X_button", False))
        secondary = bool(_call_optional(sdk, "get_Y_button", False))
    else:
        primary = bool(_call_optional(sdk, "get_A_button", False))
        secondary = bool(_call_optional(sdk, "get_B_button", False))
    menu = bool(_call_optional(sdk, f"get_{side}_menu_button", False))
    axis_click = bool(_call_optional(sdk, f"get_{side}_axis_click", False))
    return XRoboControllerFrame(
        pose=pose,
        tracked=tracked,
        trigger=trigger,
        # 未跟踪手柄绝不允许锁存离合，防止重新进入视野时突跳。
        grip=grip if tracked else 0.0,
        axis=ax,
        primary=primary,
        secondary=secondary,
        axis_click=axis_click,
        menu=menu,
    )


def read_xrobot_frame(sdk: Any, received_monotonic: float) -> XRoboFrame:
    stamp_ns = int(_call_optional(sdk, "get_time_stamp_ns", 0) or 0)
    head = _sanitize_pose(_call_optional(sdk, "get_headset_pose"))
    head_tracked = is_pose_tracked(head)
    if head_tracked:
        head = _normalize_pose_quat(head)
    return XRoboFrame(
        stamp_ns=stamp_ns,
        left=_read_controller(sdk, "left"),
        right=_read_controller(sdk, "right"),
        head_pose=head,
        head_tracked=head_tracked,
        received_monotonic=received_monotonic,
    )


def controller_frame_to_hand(ctrl: XRoboControllerFrame, stamp_s: float) -> HandInput:
    pos = (ctrl.pose[0], ctrl.pose[1], ctrl.pose[2]) if ctrl.tracked else None
    quat = (ctrl.pose[3], ctrl.pose[4], ctrl.pose[5], ctrl.pose[6]) if ctrl.tracked else None
    return HandInput(
        position=pos,
        orientation=quat,
        thumbstick=ctrl.axis,
        trigger=ctrl.trigger,
        grip=ctrl.grip if ctrl.tracked else 0.0,
        primary_button=ctrl.primary,
        secondary_button=ctrl.secondary,
        thumbstick_click=ctrl.axis_click,
        tracked=ctrl.tracked,
        timestamp=stamp_s,
    )


def xrobot_frame_to_hands(frame: XRoboFrame) -> tuple[HandInput, HandInput]:
    return (
        controller_frame_to_hand(frame.left, frame.received_monotonic),
        controller_frame_to_hand(frame.right, frame.received_monotonic),
    )


@dataclass
class XRoboPoller:
    """轮询 XRoboToolkit SDK，仅输出时间戳严格更新的新帧（零重复旧帧）。"""

    sdk: Any
    stale_s: float = 0.2
    clock: Callable[[], float] = time.monotonic
    last_stamp_ns: int | None = None
    last_new_monotonic: float | None = None
    last_frame: XRoboFrame | None = None
    stats: dict[str, int] = field(default_factory=lambda: {"frames": 0, "repeats": 0, "errors": 0})

    def poll(self) -> XRoboFrame | None:
        now = self.clock()
        try:
            frame = read_xrobot_frame(self.sdk, now)
        except Exception:  # noqa: BLE001
            self.stats["errors"] += 1
            return None
        if frame.stamp_ns <= 0 or frame.stamp_ns == self.last_stamp_ns:
            self.stats["repeats"] += 1
            return None
        # 头盔或 PC Service 重启后时间戳可能回卷，自动重同步。
        if self.last_stamp_ns is not None and frame.stamp_ns < self.last_stamp_ns:
            self.last_stamp_ns = None
        self.last_stamp_ns = frame.stamp_ns
        self.last_new_monotonic = now
        self.last_frame = frame
        self.stats["frames"] += 1
        return frame

    @property
    def connected(self) -> bool:
        return self.last_new_monotonic is not None and (self.clock() - self.last_new_monotonic) <= self.stale_s
