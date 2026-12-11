# 阅读导航 04｜后端业务与采集
# 职责：PICO-4 双手柄微纳遥操作映射器（多档比例、除颤滤波、跳变拒绝、零跳变离合与速度/加速度限幅）。
# 先看：HandInput → BimanualTeleopMapper → step → hand_from_json_dict。
# 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。

"""PICO-4 双手柄微纳遥操作映射与除颤核心（移植自 micro_station_isaac micromani_teleop.mapper）。"""
from __future__ import annotations

import copy
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .filters import (
    BaseVectorFilter,
    EMAFilter,
    SlewRateLimiter,
    apply_deadzone,
    create_filter,
)
from .schema import (
    CONTROL_ORDER,
    DEFAULT_HOME_ACTION,
    JOINT_LIMITS,
)

DEFAULT_TELEOP_CONFIG = Path(__file__).resolve().parent / "pico_teleop.json"
_AXIS_KEYS = ("x", "y", "z", "rx", "rz", "ry")


def load_teleop_config(path: Path | str | None = None) -> dict[str, Any]:
    cfg = json.loads(Path(path or DEFAULT_TELEOP_CONFIG).read_text(encoding="utf-8"))
    return {k: v for k, v in cfg.items() if not k.startswith("_")}


# ---------------- 纯 Python 四元数辅助（xyzw 顺序） ----------------

def _quat_normalize(q: Sequence[float]) -> tuple[float, float, float, float]:
    x, y, z, w = (float(v) for v in q)
    n = math.sqrt(x * x + y * y + z * z + w * w)
    if not math.isfinite(n) or n < 1e-12:
        return (0.0, 0.0, 0.0, 1.0)
    return (x / n, y / n, z / n, w / n)


def _quat_conjugate(q: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    return (-q[0], -q[1], -q[2], q[3])


def _quat_mul(
    a: tuple[float, float, float, float], b: tuple[float, float, float, float]
) -> tuple[float, float, float, float]:
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return (
        aw * bx + ax * bw + ay * bz - az * by,
        aw * by - ax * bz + ay * bw + az * bx,
        aw * bz + ax * by - ay * bx + az * bw,
        aw * bw - ax * bx - ay * by - az * bz,
    )


def _quat_to_rotvec(q: tuple[float, float, float, float]) -> tuple[float, float, float]:
    x, y, z, w = _quat_normalize(q)
    if w < 0.0:
        x, y, z, w = -x, -y, -z, -w
    sin_half = math.sqrt(x * x + y * y + z * z)
    if sin_half < 1e-9:
        return (2.0 * x, 2.0 * y, 2.0 * z)
    angle = 2.0 * math.atan2(sin_half, w)
    scale = angle / sin_half
    return (x * scale, y * scale, z * scale)


def _mat3_vec(m: Sequence[Sequence[float]], v: Sequence[float]) -> tuple[float, float, float]:
    return (
        m[0][0] * v[0] + m[0][1] * v[1] + m[0][2] * v[2],
        m[1][0] * v[0] + m[1][1] * v[1] + m[1][2] * v[2],
        m[2][0] * v[0] + m[2][1] * v[1] + m[2][2] * v[2],
    )


@dataclass
class HandInput:
    """单只 PICO-4 / PICO-4 Ultra 手柄标准化输入。"""

    position: tuple[float, float, float] | None = None  # (x, y, z) m
    orientation: tuple[float, float, float, float] | None = None  # 四元数 (x, y, z, w)
    thumbstick: tuple[float, float] = (0.0, 0.0)  # (x, y) in [-1, 1]
    trigger: float = 0.0  # 模拟量 [0, 1]
    grip: float = 0.0  # 模拟量 [0, 1]
    primary_button: bool = False  # 左: X, 右: A
    secondary_button: bool = False  # 左: Y, 右: B
    thumbstick_click: bool = False
    tracked: bool = True
    timestamp: float | None = None


@dataclass
class _ArmState:
    clutched: bool = False
    prev_grip_pressed: bool = False
    prev_primary: bool = False
    prev_secondary: bool = False
    anchor_pos: tuple[float, float, float] | None = None
    anchor_quat: tuple[float, float, float, float] | None = None
    anchor_joints: list[float] = field(default_factory=lambda: [0.0] * 6)
    last_raw_pos: tuple[float, float, float] | None = None
    last_raw_quat: tuple[float, float, float, float] | None = None
    jump_rejected_count: int = 0
    pose_filter: BaseVectorFilter | None = None
    gripper_filter: BaseVectorFilter | None = None


class BimanualTeleopMapper:
    """有状态的双臂微纳遥操作映射与除颤器（与仿真 golden_v1 数学一致）。"""

    def __init__(
        self,
        config: Mapping | None = None,
        initial_action: Sequence[float] | None = None,
        *,
        joint_limits: Mapping[str, tuple[float, float]] | None = None,
    ):
        self.cfg: dict[str, Any] = copy.deepcopy(dict(config)) if config is not None else load_teleop_config()
        self._joint_limits: dict[str, tuple[float, float]] = (
            {str(k): (float(v[0]), float(v[1])) for k, v in joint_limits.items()}
            if joint_limits is not None
            else dict(JOINT_LIMITS)
        )
        self.action: list[float] = self._clip_action(
            initial_action if initial_action is not None else DEFAULT_HOME_ACTION
        )
        self.measured_state: list[float] = list(self.action)
        self.last_input_time: float | None = None
        self.active_preset: str = str(self.cfg.get("scales", {}).get("active_preset", "normal"))
        self.rotation_locked: bool = bool(self.cfg.get("scales", {}).get("rotation_locked", False))
        self.recording_toggle_state: bool = False
        self.pending_events: list[str] = []

        self._arms: dict[str, _ArmState] = {"left": _ArmState(), "right": _ArmState()}
        self._slew: SlewRateLimiter | None = None
        self._build_filters()

    def _clip_action(self, action: Sequence[float]) -> list[float]:
        values = [float(v) for v in action]
        if len(values) != len(CONTROL_ORDER):
            raise ValueError(f"expected {len(CONTROL_ORDER)} control values, got {len(values)}")
        clipped = []
        for name, value in zip(CONTROL_ORDER, values):
            if not math.isfinite(value):
                raise ValueError(f"{name}: non-finite control value")
            lo, hi = self._joint_limits.get(name, JOINT_LIMITS[name])
            clipped.append(min(max(value, lo), hi))
        return clipped

    def set_joint_limits(self, joint_limits: Mapping[str, tuple[float, float]]) -> None:
        self._joint_limits = {str(k): (float(v[0]), float(v[1])) for k, v in joint_limits.items()}

    def _build_filters(self) -> None:
        filter_cfg = self.cfg.get("filter", {"method": "one_euro"})
        grip_cut = float(self.cfg.get("gripper", {}).get("smoothing_cutoff_hz", 6.0))
        is_rot = (False, False, False, True, True, True)
        for side in ("left", "right"):
            self._arms[side].pose_filter = create_filter(filter_cfg, dim=6, is_rotation_mask=is_rot)
            self._arms[side].gripper_filter = (
                EMAFilter(1, cutoff_hz=grip_cut) if grip_cut > 0 else create_filter({"method": "none"}, dim=1)
            )
        safety = self.cfg.get("safety", {})
        if safety.get("enable_slew_rate_limiter", True):
            v_lin = float(safety.get("max_linear_vel_m_s", 0.030))
            a_lin = float(safety.get("max_linear_accel_m_s2", 0.150))
            v_ang = float(safety.get("max_angular_vel_rad_s", 0.5236))
            a_ang = float(safety.get("max_angular_accel_rad_s2", 2.618))
            v_grp = float(safety.get("max_gripper_vel_m_s", 0.0333))
            a_grp = float(safety.get("max_gripper_accel_m_s2", 0.300))
            ax_lim = safety.get("axis_limits", {})
            defaults = (
                ("x", v_lin, a_lin),
                ("y", v_lin, a_lin),
                ("z", v_lin, min(a_lin, 0.120)),
                ("rx", v_ang, a_ang),
                ("rz", min(v_ang, 0.2618), min(a_ang, 1.309)),
                ("ry", min(v_ang, 0.3491), min(a_ang, 1.745)),
                ("gripper", v_grp, a_grp),
            )
            side_rates = []
            side_accels = []
            for key, dv, da in defaults:
                entry = ax_lim.get(key, {}) if isinstance(ax_lim, Mapping) else {}
                v_i = float(entry.get("max_vel", dv))
                a_i = float(entry.get("max_accel", da))
                if key in ("x", "y", "z"):
                    v_i = min(v_i, v_lin)
                    a_i = min(a_i, a_lin)
                elif key in ("rx", "rz", "ry"):
                    v_i = min(v_i, v_ang)
                    a_i = min(a_i, a_ang)
                elif key == "gripper":
                    v_i = min(v_i, v_grp)
                    a_i = min(a_i, a_grp)
                side_rates.append(v_i)
                side_accels.append(a_i)
            rates = side_rates * 2
            use_accel = bool(safety.get("enable_acceleration_limiter", True))
            accels = (side_accels * 2) if use_accel else None
            self._slew = SlewRateLimiter(rates, accels)
            self._slew.reset(self.action)
        else:
            self._slew = None

    def reconfigure(self, updates: Mapping[str, Any]) -> None:
        """热更新映射与除颤参数，尽量保持当前目标无跳变。"""
        def _deep_merge(dst: dict, src: Mapping):
            for k, v in src.items():
                if isinstance(v, Mapping) and isinstance(dst.get(k), dict):
                    _deep_merge(dst[k], v)
                else:
                    dst[k] = copy.deepcopy(v)

        _deep_merge(self.cfg, updates)
        prev_preset = self.active_preset
        self.active_preset = str(self.cfg.get("scales", {}).get("active_preset", self.active_preset))
        self.rotation_locked = bool(self.cfg.get("scales", {}).get("rotation_locked", self.rotation_locked))
        if self.active_preset != prev_preset:
            self.reanchor_clutched_arms()
        if "filter" in updates or "safety" in updates or "gripper" in updates:
            self._build_filters()
            for side in ("left", "right"):
                self._arms[side].clutched = False
                self._arms[side].anchor_pos = None
                self._arms[side].anchor_quat = None

    def set_measured_state(self, state_14d: Sequence[float]) -> None:
        self.measured_state = self._clip_action(state_14d)

    def sync_action_to_measured(self, state_14d: Sequence[float]) -> None:
        """同步实测位置与内部目标及限幅器，防止首次接入或恢复时跳变。"""
        clipped = self._clip_action(state_14d)
        self.measured_state = list(clipped)
        self.action = list(clipped)
        if self._slew is not None:
            self._slew.reset(self.action)

    def release_clutches(self) -> None:
        """安全断开双侧离合（如看门狗超时、急停），确保重新握紧时零跳变。"""
        for side in ("left", "right"):
            arm = self._arms[side]
            arm.clutched = False
            arm.anchor_pos = None
            arm.anchor_quat = None
            arm.last_raw_pos = None
            arm.last_raw_quat = None
            if arm.pose_filter is not None:
                arm.pose_filter.reset()

    def reset_home(self) -> list[float]:
        self.action = self._clip_action(DEFAULT_HOME_ACTION)
        for side in ("left", "right"):
            arm = self._arms[side]
            arm.clutched = False
            arm.anchor_pos = None
            arm.anchor_quat = None
            arm.last_raw_pos = None
            arm.last_raw_quat = None
            if arm.pose_filter:
                arm.pose_filter.reset()
            if arm.gripper_filter:
                arm.gripper_filter.reset()
        if self._slew:
            self._slew.reset(self.action)
        return list(self.action)

    def _current_preset(self) -> dict[str, float]:
        scales_cfg = self.cfg.get("scales", {})
        presets = scales_cfg.get("presets", {})
        return presets.get(
            self.active_preset,
            {
                "translation_scale": 0.05,
                "rotation_scale": 0.25,
                "rz_scale": 0.12,
                "joystick_linear_step_m": 0.0003,
                "joystick_rotation_step_rad": 0.010,
            },
        )

    def _frame_matrices(self) -> tuple[list[list[float]], list[list[float]]]:
        frame_name = str(self.cfg.get("input_frame", "openxr"))
        mapping = self.cfg.get("frame_mapping", {}).get(frame_name)
        if mapping is None:
            ident = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
            return ident, ident
        return mapping["translation_matrix"], mapping["rotation_matrix"]

    def reanchor_clutched_arms(self) -> None:
        """在切换档位时无缝重锚已离合手臂，实现零跳变。"""
        for side, offset in (("left", 0), ("right", 7)):
            arm = self._arms[side]
            if not arm.clutched:
                continue
            if arm.last_raw_pos is not None:
                arm.anchor_pos = arm.last_raw_pos
                arm.anchor_quat = arm.last_raw_quat
                arm.anchor_joints = list(self.action[offset : offset + 6])
                if arm.pose_filter is not None:
                    arm.pose_filter.reset([0.0] * 6)
            else:
                arm.anchor_pos = None
                arm.anchor_quat = None

    def _cycle_preset(self) -> str:
        scales_cfg = self.cfg.get("scales", {})
        order = list(scales_cfg.get("preset_order", ["direct_1to1", "coarse", "normal", "fine", "ultra_fine"]))
        if not order:
            return self.active_preset
        idx = order.index(self.active_preset) if self.active_preset in order else 0
        self.active_preset = order[(idx + 1) % len(order)]
        scales_cfg["active_preset"] = self.active_preset
        self.reanchor_clutched_arms()
        return self.active_preset

    def _check_jump(self, arm: _ArmState, pos: tuple[float, float, float], quat: tuple[float, float, float, float]) -> bool:
        safety = self.cfg.get("safety", {})
        max_dp = float(safety.get("max_input_jump_m", 0.15))
        max_dr = float(safety.get("max_input_jump_rad", 0.80))
        if arm.last_raw_pos is not None:
            dp = math.sqrt(sum((a - b) ** 2 for a, b in zip(pos, arm.last_raw_pos)))
            if dp > max_dp:
                arm.jump_rejected_count += 1
                return True
        if arm.last_raw_quat is not None:
            dq = _quat_mul(_quat_conjugate(arm.last_raw_quat), quat)
            rv = _quat_to_rotvec(dq)
            dr = math.sqrt(rv[0] ** 2 + rv[1] ** 2 + rv[2] ** 2)
            if dr > max_dr:
                arm.jump_rejected_count += 1
                return True
        return False

    def step(
        self,
        left: HandInput | None,
        right: HandInput | None,
        dt: float,
        now: float | None = None,
        *,
        apply_reset_home: bool = True,
    ) -> tuple[list[float], dict[str, Any]]:
        """处理一帧双手柄样本并返回 (14D_action, telemetry_status)。"""
        dt = max(float(dt), 1e-4)
        self.pending_events = []
        if now is not None:
            self.last_input_time = float(now)

        mode = str(self.cfg.get("mode", "hybrid")).strip().lower()
        next_action = list(self.action)

        # 处理离散按键上升沿
        if left is not None:
            larm = self._arms["left"]
            if left.primary_button and not larm.prev_primary:
                preset = self._cycle_preset()
                self.pending_events.append(f"scale_preset:{preset}")
            if left.secondary_button and not larm.prev_secondary:
                self.rotation_locked = not self.rotation_locked
                self.cfg.setdefault("scales", {})["rotation_locked"] = self.rotation_locked
                self.pending_events.append(f"rotation_locked:{self.rotation_locked}")
            larm.prev_primary = bool(left.primary_button)
            larm.prev_secondary = bool(left.secondary_button)

        if right is not None:
            rarm = self._arms["right"]
            if right.primary_button and not rarm.prev_primary:
                self.recording_toggle_state = not self.recording_toggle_state
                self.pending_events.append("episode:start" if self.recording_toggle_state else "episode:save_success")
            if right.secondary_button and not rarm.prev_secondary:
                self.pending_events.append("reset_home")
                rarm.prev_primary = bool(right.primary_button)
                rarm.prev_secondary = bool(right.secondary_button)
                if apply_reset_home:
                    action = self.reset_home()
                    return action, self.status_dict()
                # 实机模式由上层按安全门控执行受控回原点，不在此直接单步跳变。
                self.release_clutches()
                return list(self.action), self.status_dict()
            rarm.prev_primary = bool(right.primary_button)
            rarm.prev_secondary = bool(right.secondary_button)

        for side, hand in (("left", left), ("right", right)):
            if hand is not None:
                self._process_hand(side, hand, next_action, dt, mode)

        clipped = self._clip_action(next_action)
        if self._slew is not None:
            raw_slewed = self._slew.update(clipped, dt)
            clipped = self._clip_action(raw_slewed)
            if any(abs(a - b) > 1e-12 for a, b in zip(raw_slewed, clipped)):
                vel = [0.0 if abs(a - b) > 1e-12 else v for a, b, v in zip(raw_slewed, clipped, self._slew.velocity)]
                self._slew.reset(clipped, velocity=vel)
        self.action = clipped
        return list(self.action), self.status_dict()

    def _process_hand(self, side: str, hand: HandInput, target_14d: list[float], dt: float, mode: str) -> None:
        offset = 0 if side == "left" else 7
        arm = self._arms[side]
        clutch_cfg = self.cfg.get("clutch", {})
        thr_on = float(clutch_cfg.get("trigger_threshold", 0.50))
        thr_off = float(clutch_cfg.get("release_threshold", 0.35))
        clutch_mode = str(clutch_cfg.get("mode", "hold"))
        sync_measured = bool(clutch_cfg.get("sync_from_joint_state", True))

        if clutch_mode == "toggle":
            pressed = hand.grip >= thr_on
            if pressed and not arm.prev_grip_pressed:
                arm.clutched = not arm.clutched
            arm.prev_grip_pressed = pressed
        else:
            arm.clutched = (hand.grip >= thr_off) if arm.clutched else (hand.grip >= thr_on)

        preset = self._current_preset()
        scales_cfg = self.cfg.get("scales", {})
        signs = scales_cfg.get("axis_sign", {}).get(side, {k: 1.0 for k in _AXIS_KEYS})
        mults = scales_cfg.get("axis_scale_multiplier", {}).get(side, {k: 1.0 for k in _AXIS_KEYS})
        enabled = scales_cfg.get("axis_enabled", {}).get(side, {k: True for k in (*_AXIS_KEYS, "gripper")})
        dz = self.cfg.get("deadzone", {})

        # 1. 位姿离合 6-DoF 映射
        use_pose = mode in ("pose_clutch", "hybrid") and hand.tracked and hand.position is not None
        if use_pose:
            pos = tuple(float(v) for v in hand.position)
            quat = _quat_normalize(hand.orientation if hand.orientation is not None else (0.0, 0.0, 0.0, 1.0))

            if arm.clutched:
                if arm.anchor_pos is None:
                    arm.anchor_pos = pos
                    arm.anchor_quat = quat
                    arm.last_raw_pos = pos
                    arm.last_raw_quat = quat
                    base_joints = (
                        self.measured_state[offset : offset + 6] if sync_measured else target_14d[offset : offset + 6]
                    )
                    arm.anchor_joints = list(base_joints)
                    if arm.pose_filter is not None:
                        arm.pose_filter.reset([0.0] * 6)
                elif not self._check_jump(arm, pos, quat):
                    arm.last_raw_pos = pos
                    arm.last_raw_quat = quat
                    t_mat, r_mat = self._frame_matrices()

                    dp_raw = (pos[0] - arm.anchor_pos[0], pos[1] - arm.anchor_pos[1], pos[2] - arm.anchor_pos[2])
                    dq_rel = _quat_mul(_quat_conjugate(arm.anchor_quat), quat)
                    dr_raw = _quat_to_rotvec(dq_rel)

                    dp_plat = _mat3_vec(t_mat, dp_raw)
                    dr_plat = _mat3_vec(r_mat, dr_raw)

                    # 平台逻辑顺序: [x, y, z, rx, rz, ry]
                    raw_6d = [dp_plat[0], dp_plat[1], dp_plat[2], dr_plat[0], dr_plat[2], dr_plat[1]]
                    filtered_6d = arm.pose_filter.update(raw_6d, dt) if arm.pose_filter is not None else raw_6d

                    dz_t = float(dz.get("translation_m", 0.0015))
                    dz_r = float(dz.get("rotation_rad", 0.015))
                    cond_6d = apply_deadzone(filtered_6d, [dz_t, dz_t, dz_t, dz_r, dz_r, dz_r])

                    t_scale = float(preset.get("translation_scale", 0.05))
                    r_scale = float(preset.get("rotation_scale", 0.25))
                    rz_scale = float(preset.get("rz_scale", 0.12))
                    per_axis_base_scale = (t_scale, t_scale, t_scale, r_scale, rz_scale, r_scale)

                    for i, ax_key in enumerate(_AXIS_KEYS):
                        if not enabled.get(ax_key, True):
                            continue
                        if i >= 3 and self.rotation_locked:
                            continue
                        sgn = float(signs.get(ax_key, 1.0))
                        mul = float(mults.get(ax_key, 1.0))
                        delta = cond_6d[i] * per_axis_base_scale[i] * sgn * mul
                        target_14d[offset + i] = arm.anchor_joints[i] + delta
            else:
                arm.anchor_pos = None
                arm.anchor_quat = None
                arm.last_raw_pos = pos
                arm.last_raw_quat = quat

        # 2. 摇杆微调：
        #    - 实机安全模式（clutch.require_for_joystick=True）：握把作为全局死人开关，仅按住离合时允许摇杆输出，
        #      且在 hybrid 模式下累加至 anchor_joints 防止被位姿覆盖；松开握把立即全部冻结。
        #    - 仿真兼容模式（clutch.require_for_joystick=False）：保持与 micro_station_isaac 黄金向量一致。
        require_clutch_for_stick = bool(clutch_cfg.get("require_for_joystick", False))
        if require_clutch_for_stick:
            use_stick = mode in ("joystick_incremental", "hybrid") and arm.clutched and hand.tracked
        else:
            use_stick = mode == "joystick_incremental" or (mode == "hybrid" and not arm.clutched)
        if use_stick:
            sx, sy = apply_deadzone(hand.thumbstick, float(dz.get("joystick", 0.08)))
            joy_cfg = self.cfg.get("joystick", {})
            if bool(joy_cfg.get("use_rate_mode", False)):
                # 速率模式：严格乘 dt，与控制频率解耦（默认全档位 < 1 mm/s 微纳安全速率）
                default_lin_speeds = {
                    "direct_1to1": 0.0008,
                    "coarse": 0.0004,
                    "normal": 0.0002,
                    "fine": 0.00005,
                    "ultra_fine": 0.00001,
                }
                default_rot_speeds = {
                    "direct_1to1": math.radians(3.0),
                    "coarse": math.radians(2.0),
                    "normal": math.radians(1.0),
                    "fine": math.radians(0.3),
                    "ultra_fine": math.radians(0.1),
                }
                lin_speed = float(
                    preset.get(
                        "joystick_linear_speed_m_s",
                        default_lin_speeds.get(self.active_preset, 0.0002),
                    )
                )
                rot_speed = float(
                    preset.get(
                        "joystick_rotation_speed_rad_s",
                        default_rot_speeds.get(self.active_preset, math.radians(1.0)),
                    )
                )
                lin_step = lin_speed * dt
                rot_step = rot_speed * dt
            else:
                lin_step = float(preset.get("joystick_linear_step_m", 0.0003))
                rot_step = float(preset.get("joystick_rotation_step_rad", 0.010))

            def _apply_stick_delta(axis_idx: int, delta_val: float) -> None:
                if delta_val == 0.0:
                    return
                if require_clutch_for_stick and use_pose and arm.anchor_pos is not None:
                    arm.anchor_joints[axis_idx] += delta_val
                target_14d[offset + axis_idx] += delta_val

            if not hand.thumbstick_click:
                if enabled.get("x", True):
                    _apply_stick_delta(0, (-sy) * lin_step * float(signs.get("x", 1.0)) * float(mults.get("x", 1.0)))
                if enabled.get("y", True):
                    _apply_stick_delta(1, sx * lin_step * float(signs.get("y", 1.0)) * float(mults.get("y", 1.0)))
            else:
                if enabled.get("z", True):
                    _apply_stick_delta(2, sy * lin_step * float(signs.get("z", 1.0)) * float(mults.get("z", 1.0)))
                if enabled.get("rz", True) and not self.rotation_locked:
                    _apply_stick_delta(4, sx * rot_step * float(signs.get("rz", 1.0)) * float(mults.get("rz", 1.0)))

        # 3. 夹爪扳机控制（独立于手臂离合，随时可抓放）
        if enabled.get("gripper", True):
            grip_cfg = self.cfg.get("gripper", {})
            g_mode = str(grip_cfg.get("mode", "analog_trigger"))
            lo, hi = self._joint_limits.get(f"{side}_gripper", JOINT_LIMITS[f"{side}_gripper"])
            trig = max(0.0, min(1.0, float(hand.trigger)))
            dz_trig = float(dz.get("trigger", 0.02))
            if trig < dz_trig:
                trig = 0.0
            if g_mode == "analog_trigger":
                invert = bool(grip_cfg.get("invert_trigger", True))
                frac = (1.0 - trig) if invert else trig
                raw_g = lo + frac * (hi - lo)
                if arm.gripper_filter is not None:
                    raw_g = arm.gripper_filter.update([raw_g], dt)[0]
                target_14d[offset + 6] = raw_g
            else:
                step_g = float(grip_cfg.get("incremental_step_m", 0.00025))
                if trig > 0.0:
                    target_14d[offset + 6] -= trig * step_g

    def status_dict(self) -> dict[str, Any]:
        preset = self._current_preset()
        scales_cfg = self.cfg.get("scales", {})
        order = list(scales_cfg.get("preset_order", ["direct_1to1", "coarse", "normal", "fine", "ultra_fine"]))
        p_idx = (order.index(self.active_preset) + 1) if self.active_preset in order else 1
        t_scale = float(preset.get("translation_scale", 0.05) or 0.05)
        ratio_text = str(preset.get("ratio_text") or "")
        if not ratio_text:
            if abs(t_scale - 1.0) < 1e-3:
                ratio_text = "1:1"
            elif t_scale > 0.0:
                inv = 1.0 / t_scale
                ratio_text = f"1:{int(round(inv))}" if abs(inv - round(inv)) < 0.05 else f"1:{inv:.1f}"
            else:
                ratio_text = f"{t_scale:g}x"
        preset_label = str(preset.get("label") or f"{ratio_text} ({self.active_preset})")
        return {
            "mode": self.cfg.get("mode", "hybrid"),
            "input_frame": self.cfg.get("input_frame", "openxr"),
            "active_preset": self.active_preset,
            "preset_order": order,
            "preset_index": p_idx,
            "preset_count": max(1, len(order)),
            "preset_label": preset_label,
            "ratio_text": ratio_text,
            "translation_scale": preset.get("translation_scale"),
            "rotation_scale": preset.get("rotation_scale"),
            "rz_scale": preset.get("rz_scale"),
            "rotation_locked": self.rotation_locked,
            "filter_method": self.cfg.get("filter", {}).get("method", "one_euro"),
            "left_clutched": self._arms["left"].clutched,
            "right_clutched": self._arms["right"].clutched,
            "jump_rejected": {
                "left": self._arms["left"].jump_rejected_count,
                "right": self._arms["right"].jump_rejected_count,
            },
            "events": list(self.pending_events),
            "action": list(self.action),
        }


def hand_from_json_dict(hand: Mapping | None) -> HandInput | None:
    """解析 Unity/OpenXR UDP JSON 报文中的单手字典为 HandInput。"""
    if not isinstance(hand, Mapping):
        return None
    pos_raw = hand.get("position")
    pos = None
    if isinstance(pos_raw, Mapping) and all(k in pos_raw for k in ("x", "y", "z")):
        pos = (float(pos_raw["x"]), float(pos_raw["y"]), float(pos_raw["z"]))
    elif isinstance(pos_raw, (list, tuple)) and len(pos_raw) >= 3:
        pos = (float(pos_raw[0]), float(pos_raw[1]), float(pos_raw[2]))

    rot_raw = hand.get("rotation") or hand.get("orientation")
    quat = None
    if isinstance(rot_raw, Mapping) and all(k in rot_raw for k in ("x", "y", "z", "w")):
        quat = (float(rot_raw["x"]), float(rot_raw["y"]), float(rot_raw["z"]), float(rot_raw["w"]))
    elif isinstance(rot_raw, (list, tuple)) and len(rot_raw) >= 4:
        quat = (float(rot_raw[0]), float(rot_raw[1]), float(rot_raw[2]), float(rot_raw[3]))

    stick_raw = hand.get("thumbstick") or hand.get("primary2DAxis")
    if isinstance(stick_raw, Mapping):
        stick = (float(stick_raw.get("x", 0.0)), float(stick_raw.get("y", 0.0)))
    elif isinstance(stick_raw, (list, tuple)) and len(stick_raw) >= 2:
        stick = (float(stick_raw[0]), float(stick_raw[1]))
    else:
        stick = (0.0, 0.0)

    tracked = bool(hand.get("isTracked", hand.get("tracked", True)))
    grip = float(hand.get("grip", hand.get("gripButton", 0.0)) or 0.0)
    return HandInput(
        position=pos,
        orientation=quat,
        thumbstick=stick,
        trigger=float(hand.get("trigger", hand.get("triggerButton", 0.0)) or 0.0),
        grip=grip if tracked else 0.0,
        primary_button=bool(hand.get("primaryButton", False)),
        secondary_button=bool(hand.get("secondaryButton", False)),
        thumbstick_click=bool(hand.get("primary2DAxisClick", hand.get("thumbstickClick", False))),
        tracked=tracked,
    )
