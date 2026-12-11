# 阅读导航 04｜后端业务与采集
# 职责：PICO-4 双臂遥操作 14 维逻辑空间与关节限位定义（零 ROS 2 / Isaac 依赖）。
# 先看：CONTROL_ORDER → JOINT_LIMITS → DEFAULT_HOME_ACTION → clip_control_action。
# 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。

"""纯 Python 14 维双臂遥操作逻辑空间定义（移植自 micro_station_isaac micromani_teleop.schema）。"""
from __future__ import annotations

import math
from collections.abc import Iterable, Mapping

# 14 维逻辑控制顺序（操作者左臂 + 操作者右臂）：
# 单臂: [x, y, z, rx(Roll), rz(Yaw), ry(Pitch), gripper]
# 单位: x/y/z 为 m，rx/rz/ry 为 rad，gripper 为单指行程 m (0..0.005 m，对应 PGEA 0..10 mm 总开口)。
CONTROL_ORDER: tuple[str, ...] = (
    "left_x_joint",
    "left_y_joint",
    "left_z_joint",
    "left_rx_joint",
    "left_rz_joint",
    "left_ry_joint",
    "left_gripper",
    "right_x_joint",
    "right_y_joint",
    "right_z_joint",
    "right_rx_joint",
    "right_rz_joint",
    "right_ry_joint",
    "right_gripper",
)

RAW_DOF_NAMES: tuple[str, ...] = (
    "left_x_joint",
    "left_y_joint",
    "left_z_joint",
    "left_rx_joint",
    "left_rz_joint",
    "left_ry_joint",
    "left_finger_1_joint",
    "left_finger_2_joint",
    "right_x_joint",
    "right_y_joint",
    "right_z_joint",
    "right_rx_joint",
    "right_rz_joint",
    "right_ry_joint",
    "right_finger_1_joint",
    "right_finger_2_joint",
)

GRIPPER_MAP: dict[str, tuple[str, str]] = {
    "left_gripper": ("left_finger_1_joint", "left_finger_2_joint"),
    "right_gripper": ("right_finger_1_joint", "right_finger_2_joint"),
}

GRIPPER_ZERO_GAP_MM: float = 0.4

JOINT_LIMITS: dict[str, tuple[float, float]] = {
    "left_x_joint": (-0.0255, 0.0245),
    "left_y_joint": (-0.0661, 0.0089),
    "left_z_joint": (-0.0132, 0.0618),
    "left_rx_joint": (-3.141593, 3.141593),
    "left_rz_joint": (-0.139626, 0.139626),
    "left_ry_joint": (-3.141593, 3.141593),
    "left_gripper": (0.0, 0.005),
    "right_x_joint": (-0.0260, 0.0240),
    "right_y_joint": (-0.0424, 0.0326),
    "right_z_joint": (-0.0132, 0.0618),
    "right_rx_joint": (-3.141593, 3.141593),
    "right_rz_joint": (-0.139626, 0.139626),
    "right_ry_joint": (-3.141593, 3.141593),
    "right_gripper": (0.0, 0.005),
}

DEFAULT_HOME_ACTION: tuple[float, ...] = (
    0.0, -0.020, 0.0, 0.0, 0.0, 0.0, 0.002,
    0.0, -0.020, 0.0, 0.0, 0.0, 0.0, 0.002,
)


def gripper_opening_mm_to_joint_m(opening_mm: float, zero_gap_mm: float = GRIPPER_ZERO_GAP_MM) -> float:
    """将名义指尖总间距（mm）换算为单指平移量（m）。"""
    value = float(opening_mm)
    if not math.isfinite(value):
        raise ValueError("opening_mm must be finite")
    return (value - float(zero_gap_mm)) / 2000.0


def joint_m_to_gripper_opening_mm(joint_m: float, zero_gap_mm: float = GRIPPER_ZERO_GAP_MM) -> float:
    """将单指平移量（m）换算为名义指尖总间距（mm）。"""
    value = float(joint_m)
    if not math.isfinite(value):
        raise ValueError("joint_m must be finite")
    return float(zero_gap_mm) + 2000.0 * value


def clip_control_action(action: Iterable[float]) -> list[float]:
    values = [float(v) for v in action]
    if len(values) != len(CONTROL_ORDER):
        raise ValueError(f"expected {len(CONTROL_ORDER)} control values, got {len(values)}")
    clipped = []
    for name, value in zip(CONTROL_ORDER, values):
        if not math.isfinite(value):
            raise ValueError(f"{name}: non-finite control value")
        lo, hi = JOINT_LIMITS[name]
        clipped.append(min(max(value, lo), hi))
    return clipped


def control_action_to_raw_targets(action: Iterable[float]) -> dict[str, float]:
    targets = {}
    for name, value in zip(CONTROL_ORDER, clip_control_action(action)):
        if name in GRIPPER_MAP:
            for raw_name in GRIPPER_MAP[name]:
                targets[raw_name] = value
        else:
            targets[name] = value
    return targets


def raw_state_to_control_state(raw_state_by_name: Mapping[str, float]) -> list[float]:
    state = []
    for name in CONTROL_ORDER:
        if name in GRIPPER_MAP:
            raw_names = GRIPPER_MAP[name]
            state.append(sum(float(raw_state_by_name[r]) for r in raw_names) / len(raw_names))
        else:
            state.append(float(raw_state_by_name[name]))
    return state
