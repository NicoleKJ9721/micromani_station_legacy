# 阅读导航 03｜后端契约与配置
# 职责：读取、迁移、校验与原子保存运行配置；管理参数快照和工作原点迁移。
# 先看：SettingsService → reanchor_motion_soft_limits_to_current_origin。
# 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from backend.core.defaults import (
    DEFAULT_SOFT_LIMITS,
    ICF_CAMERA_DEFAULTS,
    ICF_CAMERA_TUNING_DEFAULTS_VERSION,
    ICF_HOME_REFERENCE_VERSION,
    ICF_KINEMATICS_DEFAULTS,
    ICF_LEFT_MOTION_LEGACY_ANCHORED_LIMITS,
    ICF_LEFT_MOTION_MECHANICAL_LIMITS,
    ICF_LEFT_MOTION_SOFT_LIMITS,
    ICF_RELATIVE_SOFT_LIMIT_DEFAULTS,
    ICF_RIGHT_MOTION_LEGACY_ANCHORED_LIMITS,
    ICF_RIGHT_MOTION_MECHANICAL_LIMITS,
    ICF_RIGHT_MOTION_SOFT_LIMITS,
    ICF_ROTATION_WORK_LIMIT_DEFAULTS,
    ICF_TELEOP_DEFAULTS,
    ICF_TELEOP_PREVIOUS_STRATEGY_VERSION,
    ICF_TELEOP_STRATEGY_VERSION,
    ICF_WORK_ORIGIN_DEFAULTS,
    ICF_WORK_ORIGIN_OFFSET_DEFAULTS,
    ICF_WORK_ORIGIN_VERSION,
    default_config,
    rotation_work_limits_from_soft_limits,
)
from backend.core.force_config import (
    hkvl_tare_sample_count, invalidate_changed_force_mappings, migrate_replay_tracking_limits, validate_force_config,
)
from backend.core.logging import LogService, now_ms, stable_config_hash
from backend.core.work_origin import axis_instance_ids, offset_reference_kinds
from backend.core.motion_limits import (
    WorkOriginMissing,
    config_limit_to_ui,
    effective_limits_ui,
    side_origin_ui,
    ui_limit_to_config,
)
from backend.core.schemas import (
    AppConfig,
    MotionCardSnapshotConfig,
    ParameterSnapshot,
    SnapshotCreateRequest,
    SnapshotScope,
)

SNAPSHOT_ID_SAFE = re.compile(r"[^a-zA-Z0-9_.-]+")
AXIS_KEYS = ("x", "y", "z", "roll", "pitch", "yaw")
# config.json 可能被上一个实例或杀毒软件短暂占用；瞬时读不到不能当成配置损坏。
CONFIG_READ_ATTEMPTS = 5
CONFIG_READ_RETRY_DELAY_S = 0.2


class ConfigUnavailableError(RuntimeError):
    """config.json 存在但持续不可读；此时保留原文件，不用默认配置覆盖。"""


def _compact_config_value(value: Any) -> Any:
    if isinstance(value, dict):
        return "{...}"
    if isinstance(value, list):
        return f"[{len(value)} items]"
    return value


def _changed_config_leaves(old: Any, new: Any, prefix: str = "") -> list[tuple[str, Any, Any]]:
    if isinstance(old, dict) and isinstance(new, dict):
        changes: list[tuple[str, Any, Any]] = []
        for key in sorted(set(old) | set(new)):
            path = f"{prefix}.{key}" if prefix else str(key)
            changes.extend(_changed_config_leaves(old.get(key), new.get(key), path))
        return changes
    if old != new:
        return [(prefix or "config", _compact_config_value(old), _compact_config_value(new))]
    return []


def _relative_soft_limits_from_teleop(config: dict[str, Any], side: str) -> dict[str, Any]:
    teleop = config.get("teleop", {}) if isinstance(config.get("teleop"), dict) else {}
    mins = teleop.get(f"{side}SoftLimitMin")
    maxes = teleop.get(f"{side}SoftLimitMax")
    fallback = ICF_LEFT_MOTION_SOFT_LIMITS if side == "left" else ICF_RIGHT_MOTION_SOFT_LIMITS
    if not isinstance(mins, list) or not isinstance(maxes, list) or len(mins) < 6 or len(maxes) < 6:
        return cast(dict[str, Any], json.loads(json.dumps(fallback)))
    try:
        return {
            axis: {
                "min": ui_limit_to_config(float(mins[index]), index),
                "max": ui_limit_to_config(float(maxes[index]), index),
            }
            for index, axis in enumerate(AXIS_KEYS)
        }
    except (TypeError, ValueError):
        return cast(dict[str, Any], json.loads(json.dumps(fallback)))


def _six_float_list(value: Any, fallback: list[float] | None = None) -> list[float]:
    if isinstance(value, list):
        try:
            values = [float(item) for item in value[:6]]
            return values + [0.0] * max(0, 6 - len(values))
        except (TypeError, ValueError):
            pass
    return list(fallback) if fallback is not None else [0.0] * 6


def _side_valid(root: dict[str, Any], side: str) -> bool:
    key = "leftValid" if side == "left" else "rightValid"
    return bool(root.get(key, root.get("valid", False)))


def _relative_soft_limits_from_motion(config: dict[str, Any], side: str) -> dict[str, Any]:
    motion = config.get("motion", {}) if isinstance(config.get("motion"), dict) else {}
    relative = motion.get("relativeSoftLimits", {}) if isinstance(motion, dict) else {}
    raw_side = relative.get(side) if isinstance(relative, dict) else None
    fallback = _relative_soft_limits_from_teleop(config, side)
    if not isinstance(raw_side, dict):
        return fallback
    normalized: dict[str, Any] = {}
    try:
        for axis_key in AXIS_KEYS:
            raw_axis = raw_side.get(axis_key)
            if not isinstance(raw_axis, dict):
                raise ValueError(axis_key)
            normalized[axis_key] = {
                "min": float(raw_axis["min"]),
                "max": float(raw_axis["max"]),
            }
    except (KeyError, TypeError, ValueError):
        return fallback
    return normalized


def _ensure_home_reference_model(config: dict[str, Any], has_current_home_reference_strategy: bool) -> None:
    motion = config.get("motion", {}) if isinstance(config.get("motion"), dict) else {}
    if not isinstance(motion, dict):
        return
    origin = motion.get("origin", {}) if isinstance(motion.get("origin"), dict) else {}
    raw_reference = motion.get("homeReference") if has_current_home_reference_strategy else {}
    raw_offset = motion.get("workOriginOffset") if has_current_home_reference_strategy else {}
    reference = raw_reference if isinstance(raw_reference, dict) else {}
    offset = raw_offset if isinstance(raw_offset, dict) else {}
    default_reference = ICF_WORK_ORIGIN_DEFAULTS
    default_offset = ICF_WORK_ORIGIN_OFFSET_DEFAULTS
    updated_at = reference.get("updatedAt", origin.get("updatedAt", default_reference["updatedAt"]))
    offset_updated_at = offset.get("updatedAt", origin.get("updatedAt", default_offset["updatedAt"]))
    try:
        updated_at = int(updated_at)
    except (TypeError, ValueError):
        updated_at = int(default_reference["updatedAt"])
    try:
        offset_updated_at = int(offset_updated_at)
    except (TypeError, ValueError):
        offset_updated_at = int(default_offset["updatedAt"])

    next_reference: dict[str, Any] = {"updatedAt": updated_at}
    next_offset: dict[str, Any] = {"updatedAt": offset_updated_at}
    for side in ("left", "right"):
        pulse_key = "leftPulse" if side == "left" else "rightPulse"
        delta_key = "leftPulseDelta" if side == "left" else "rightPulseDelta"
        valid_key = "leftValid" if side == "left" else "rightValid"
        default_pulse = list(default_reference[pulse_key])
        if has_current_home_reference_strategy:
            side_reference = _six_float_list(reference.get(pulse_key), default_pulse)
            side_offset = _six_float_list(offset.get(delta_key), list(default_offset[delta_key]))
            side_reference_valid = _side_valid(reference, side)
            side_offset_valid = _side_valid(offset, side)
        else:
            side_reference = _six_float_list(origin.get(pulse_key), default_pulse)
            side_offset = [0.0] * 6
            side_reference_valid = _side_valid(origin, side)
            side_offset_valid = side_reference_valid
        next_reference[pulse_key] = side_reference
        # 历史整侧 valid 不能证明每轴确实完成寻零；只迁移显式逐轴确认。
        raw_confirmed = reference.get(f"{side}AxisConfirmed")
        confirmed = ([value is True for value in raw_confirmed]
                     if isinstance(raw_confirmed, list) and len(raw_confirmed) == 6 else [False] * 6)
        next_reference[f"{side}AxisConfirmed"] = confirmed
        raw_instance_ids = reference.get(f"{side}AxisInstanceId")
        next_reference[f"{side}AxisInstanceId"] = [
            str(raw_instance_ids[index]) if confirmed[index] and isinstance(raw_instance_ids, list)
            and len(raw_instance_ids) == 6 and raw_instance_ids[index] else ""
            for index in range(6)
        ]
        limit_key = f"{side}AxisLimitReference"
        if limit_key in reference:
            raw_limits = reference[limit_key]
            next_reference[limit_key] = [
                index in ((0, 2) if side == "right" else (0, 1)) and confirmed[index] and value is True
                for index, value in enumerate(raw_limits)
            ] if isinstance(raw_limits, list) and len(raw_limits) == 6 else [False] * 6
        # 旧 valid 仅保留给既有偏移/限位计算；返回权限单独检查 AxisConfirmed。
        next_reference[valid_key] = side_reference_valid
        next_offset[delta_key] = side_offset
        next_offset[valid_key] = side_offset_valid
        next_offset[f"{side}AxisReferenceKind"] = offset_reference_kinds(offset, side)
    next_reference["valid"] = bool(next_reference["leftValid"] and next_reference["rightValid"])
    next_offset["valid"] = bool(next_offset["leftValid"] and next_offset["rightValid"])
    motion["homeReferenceVersion"] = ICF_HOME_REFERENCE_VERSION
    motion["homeReference"] = next_reference
    motion["workOriginOffset"] = next_offset

    motion["relativeSoftLimits"] = {
        "left": (
            _relative_soft_limits_from_motion(config, "left")
            if has_current_home_reference_strategy
            else _relative_soft_limits_from_teleop(config, "left")
        ),
        "right": (
            _relative_soft_limits_from_motion(config, "right")
            if has_current_home_reference_strategy
            else _relative_soft_limits_from_teleop(config, "right")
        ),
    }
    for side in ("left", "right"):
        if not isinstance(motion["relativeSoftLimits"].get(side), dict):
            motion["relativeSoftLimits"][side] = json.loads(json.dumps(ICF_RELATIVE_SOFT_LIMIT_DEFAULTS[side]))


def _origin_outside_effective_limits(config: dict[str, Any], side: str) -> bool:
    origin = side_origin_ui(config, side)
    if origin is None:
        return False
    try:
        limits = effective_limits_ui(config, side)
    except WorkOriginMissing:
        return False
    for axis_index in range(3, 6):
        limit = limits[axis_index]
        target = origin[axis_index]
        if limit.min > limit.max or target < limit.min or target > limit.max:
            return True
    return False


def _reanchor_stale_origin_windows(config: dict[str, Any]) -> None:
    for side in ("left", "right"):
        if _origin_outside_effective_limits(config, side):
            reanchor_motion_soft_limits_to_current_origin(config, side)


def _invalidate_origin_sides_outside_effective_limits(config: dict[str, Any]) -> None:
    motion = config.get("motion", {}) if isinstance(config.get("motion"), dict) else {}
    origin = motion.get("origin", {}) if isinstance(motion, dict) else {}
    offset = motion.get("workOriginOffset", {}) if isinstance(motion, dict) else {}
    if not isinstance(origin, dict):
        return
    for side in ("left", "right"):
        valid_key = "leftValid" if side == "left" else "rightValid"
        if not bool(origin.get(valid_key, origin.get("valid", False))):
            continue
        if not _origin_outside_effective_limits(config, side):
            continue
        origin[valid_key] = False
        if isinstance(offset, dict):
            offset[valid_key] = False
    origin["valid"] = bool(origin.get("leftValid", False) and origin.get("rightValid", False))
    if isinstance(offset, dict):
        offset["valid"] = bool(offset.get("leftValid", False) and offset.get("rightValid", False))


def sync_rotation_work_limits_from_relative_soft_limits(config: dict[str, Any], side: str | None = None) -> None:
    """Keep relative rotation work windows in sync without rewriting mechanical soft limits."""
    motion = config.get("motion", {}) if isinstance(config.get("motion"), dict) else {}
    if not isinstance(motion, dict):
        return
    work_limits = motion.get("rotationWorkLimits", {})
    next_work_limits = dict(work_limits) if isinstance(work_limits, dict) else {}
    next_work_limits["enabled"] = bool(next_work_limits.get("enabled", True))
    sides = ("left", "right") if side is None else (side,)
    for active_side in sides:
        if active_side not in {"left", "right"}:
            continue
        current_side = next_work_limits.get(active_side)
        next_side = dict(current_side) if isinstance(current_side, dict) else {}
        relative = _relative_soft_limits_from_motion(config, active_side)
        try:
            for axis_index, axis_key in enumerate(AXIS_KEYS[3:], start=3):
                if isinstance(next_side.get(axis_key), dict):
                    continue
                raw_axis = relative[axis_key]
                next_side[axis_key] = {
                    "min": config_limit_to_ui(raw_axis["min"], axis_index),
                    "max": config_limit_to_ui(raw_axis["max"], axis_index),
                }
        except (KeyError, TypeError, ValueError):
            continue
        next_work_limits[active_side] = next_side
    motion["rotationWorkLimits"] = next_work_limits


def reanchor_motion_soft_limits_to_current_origin(config: dict[str, Any], side: str | None = None) -> None:
    """Compatibility wrapper; mechanical soft limits stay stable."""
    sync_rotation_work_limits_from_relative_soft_limits(config, side)


def _float_close(value: Any, expected: float, tolerance: float = 1e-6) -> bool:
    try:
        return abs(float(value) - expected) <= tolerance
    except (TypeError, ValueError):
        return False


def _normalize_yaw_enabled(config: dict[str, Any]) -> None:
    teleop = config.get("teleop", {}) if isinstance(config.get("teleop"), dict) else {}
    if not isinstance(teleop, dict):
        return
    for side in ("left", "right"):
        key = f"{side}EnabledAxes"
        raw = teleop.get(key)
        if isinstance(raw, list) and len(raw) >= 6:
            axes = [bool(value) for value in raw[:6]]
        else:
            axes = [True] * 6
        axes[5] = True
        teleop[key] = axes


def _normalize_left_yaw_window(config: dict[str, Any]) -> None:
    motion = config.get("motion", {}) if isinstance(config.get("motion"), dict) else {}
    work_limits = motion.get("rotationWorkLimits", {}) if isinstance(motion, dict) else {}
    left_work = work_limits.get("left", {}) if isinstance(work_limits, dict) else {}
    left_yaw_work = left_work.get("yaw", {}) if isinstance(left_work, dict) else {}
    if (
        isinstance(left_yaw_work, dict)
        and _float_close(left_yaw_work.get("min"), -7.0)
        and _float_close(left_yaw_work.get("max"), 7.0)
    ):
        return


def _normalize_right_roll_window(config: dict[str, Any]) -> None:
    teleop = config.get("teleop", {}) if isinstance(config.get("teleop"), dict) else {}
    mins = teleop.get("rightSoftLimitMin") if isinstance(teleop, dict) else None
    maxes = teleop.get("rightSoftLimitMax") if isinstance(teleop, dict) else None
    if (
        isinstance(mins, list)
        and isinstance(maxes, list)
        and len(mins) >= 4
        and len(maxes) >= 4
        and _float_close(mins[3], -100.0)
        and (_float_close(maxes[3], 0.0) or _float_close(maxes[3], 100.0))
    ):
        mins[3] = -95.0
        maxes[3] = 5.0

    motion = config.get("motion", {}) if isinstance(config.get("motion"), dict) else {}
    work_limits = motion.get("rotationWorkLimits", {}) if isinstance(motion, dict) else {}
    right_work = work_limits.get("right", {}) if isinstance(work_limits, dict) else {}
    right_roll_work = right_work.get("roll", {}) if isinstance(right_work, dict) else {}
    if (
        isinstance(right_roll_work, dict)
        and _float_close(right_roll_work.get("min"), -100.0)
        and (_float_close(right_roll_work.get("max"), 0.0) or _float_close(right_roll_work.get("max"), 100.0))
    ):
        right_roll_work["min"] = -95.0
        right_roll_work["max"] = 5.0


def _normalize_right_pitch_window(config: dict[str, Any]) -> None:
    teleop = config.get("teleop", {}) if isinstance(config.get("teleop"), dict) else {}
    mins = teleop.get("rightSoftLimitMin") if isinstance(teleop, dict) else None
    maxes = teleop.get("rightSoftLimitMax") if isinstance(teleop, dict) else None
    if isinstance(mins, list) and isinstance(maxes, list) and len(mins) >= 5 and len(maxes) >= 5:
        mins[4] = -30.0
        maxes[4] = 30.0

    motion = config.get("motion", {}) if isinstance(config.get("motion"), dict) else {}
    work_limits = motion.get("rotationWorkLimits", {}) if isinstance(motion, dict) else {}
    right_work = work_limits.get("right", {}) if isinstance(work_limits, dict) else {}
    right_pitch_work = right_work.get("pitch", {}) if isinstance(right_work, dict) else {}
    if isinstance(right_pitch_work, dict):
        right_pitch_work["min"] = -30.0
        right_pitch_work["max"] = 30.0


def _default_rotation_work_limits_present(work_limits: dict[str, Any]) -> bool:
    for side in ("left", "right"):
        raw_side = work_limits.get(side)
        default_side = ICF_ROTATION_WORK_LIMIT_DEFAULTS[side]
        if not isinstance(raw_side, dict):
            return False
        for axis_key in ("roll", "pitch", "yaw"):
            raw_axis = raw_side.get(axis_key)
            default_axis = default_side[axis_key]
            if not isinstance(raw_axis, dict):
                return False
            if not _float_close(raw_axis.get("min"), default_axis["min"]):
                return False
            if not _float_close(raw_axis.get("max"), default_axis["max"]):
                return False
    return True


def _reenable_default_rotation_work_limits(config: dict[str, Any]) -> None:
    motion = config.get("motion", {}) if isinstance(config.get("motion"), dict) else {}
    if not isinstance(motion, dict):
        return
    work_limits = motion.get("rotationWorkLimits", {})
    if not isinstance(work_limits, dict) or bool(work_limits.get("enabled", False)):
        return
    if motion.get("leftSoftLimits") != ICF_LEFT_MOTION_MECHANICAL_LIMITS:
        return
    if motion.get("rightSoftLimits") != ICF_RIGHT_MOTION_MECHANICAL_LIMITS:
        return
    if not _default_rotation_work_limits_present(work_limits):
        return
    work_limits["enabled"] = True


def _normalize_camera_tuning_defaults(config: dict[str, Any], has_current_camera_tuning_defaults: bool) -> None:
    cameras = config.get("cameras", {}) if isinstance(config.get("cameras"), dict) else {}
    if not isinstance(cameras, dict):
        return
    if has_current_camera_tuning_defaults:
        return
    tuning = cameras.get("tuning", {})
    if not isinstance(tuning, dict):
        tuning = {}
        cameras["tuning"] = tuning
    default_tuning = ICF_CAMERA_DEFAULTS["tuning"]
    for role, default_profile in default_tuning.items():
        profile = tuning.get(role)
        if not isinstance(profile, dict):
            tuning[role] = json.loads(json.dumps(default_profile))
            continue
        if (
            profile.get("autoExposure") is False
            and profile.get("autoWhiteBalance") is False
            and _float_close(profile.get("exposure"), default_profile["exposure"])
            and _float_close(profile.get("gain"), default_profile["gain"])
        ):
            profile["autoExposure"] = True
            profile["autoWhiteBalance"] = True
    cameras["tuningDefaultsVersion"] = ICF_CAMERA_TUNING_DEFAULTS_VERSION


class SettingsService:
    def __init__(self, runtime_dir: Path, logs: LogService) -> None:
        self.runtime_dir = runtime_dir
        self.config_path = runtime_dir / "config.json"
        self.snapshot_dir = runtime_dir / "snapshots"
        self.work_origin_backup_dir = runtime_dir / "_work_origin_backups"
        self.logs = logs
        # (文件号, 修改时间 ns, 字节数) -> get_config 的结果。相机快照、位置查询等热路径每次都取配置；Windows 上打开着的
        # 读句柄会让 save_config 的原子替换被拒（WinError 5），11-05 试验录像每 10 ms 取快照时因此多次触发软件急停。
        # save_config 只作废缓存：读取时的迁移与校验仍由下一次 get_config 从文件完成。
        self._cache: tuple[tuple[int, int, int], dict[str, Any]] | None = None
        self._cache_gen = 0
        self._cache_lock = threading.Lock()
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        self.work_origin_backup_dir.mkdir(parents=True, exist_ok=True)
        if not self.config_path.exists():
            self.save_config(default_config(), emit_log=False)

    def _read_config_json(self) -> Any:
        """读取 config.json；只对瞬时占用重试，持续不可读时报错而不改写文件。"""
        last_error: OSError | None = None
        for attempt in range(CONFIG_READ_ATTEMPTS):
            try:
                return json.loads(self.config_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                # 内容损坏交由调用方按默认配置恢复，重试没有意义。
                raise
            except OSError as exc:
                last_error = exc
                if attempt + 1 < CONFIG_READ_ATTEMPTS:
                    time.sleep(CONFIG_READ_RETRY_DELAY_S)
        raise ConfigUnavailableError(
            f"config.json 持续不可读，保留原文件不改写：{type(last_error).__name__}: {last_error}"
        )

    def _file_key(self) -> tuple[int, int, int] | None:
        # 只取文件属性，不打开读句柄，不会挡住原子替换；原子替换每次换新文件号。取不到时交由下面带重试的读取处理。
        try:
            st = os.stat(self.config_path)
        except OSError:
            return None
        return st.st_ino, st.st_mtime_ns, st.st_size

    def get_config(self) -> dict[str, Any]:
        key = self._file_key()
        with self._cache_lock:
            cached, gen = self._cache, self._cache_gen
        if key is not None and cached is not None and cached[0] == key:
            return copy.deepcopy(cached[1])
        try:
            data = self._read_config_json()
            raw_teleop = data.get("teleop", {}) if isinstance(data, dict) else {}
            raw_motion = data.get("motion", {}) if isinstance(data, dict) else {}
            raw_cameras = data.get("cameras", {}) if isinstance(data, dict) else {}
            raw_force = data.get("force", {}) if isinstance(data, dict) else {}
            raw_gripper = data.get("gripper", {}) if isinstance(data, dict) else {}
            has_pgea_gripper_schema = (
                isinstance(raw_gripper, dict)
                and ("driver" in raw_gripper or "model" in raw_gripper)
            )
            has_current_teleop_strategy = (
                isinstance(raw_teleop, dict)
                and raw_teleop.get("strategyVersion") == ICF_TELEOP_STRATEGY_VERSION
            )
            has_current_work_origin_strategy = (
                isinstance(raw_motion, dict)
                and raw_motion.get("workOriginStrategyVersion") == ICF_WORK_ORIGIN_VERSION
            )
            has_current_home_reference_strategy = (
                isinstance(raw_motion, dict)
                and raw_motion.get("homeReferenceVersion") == ICF_HOME_REFERENCE_VERSION
            )
            has_current_camera_tuning_defaults = (
                isinstance(raw_cameras, dict)
                and raw_cameras.get("tuningDefaultsVersion") == ICF_CAMERA_TUNING_DEFAULTS_VERSION
            )
            has_axis_sign_calibration = (
                isinstance(raw_force, dict)
                and isinstance(raw_force.get("axisSign"), dict)
            )
            merged = self._migrate_config(
                self._merge_defaults(data),
                has_current_teleop_strategy,
                has_current_work_origin_strategy,
                has_current_home_reference_strategy,
                has_current_camera_tuning_defaults,
                has_axis_sign_calibration,
                has_pgea_gripper_schema,
            )
            force = merged.get("force", {})
            if isinstance(force, dict) and str(force.get("source", "hkvl_serial")).lower() == "hkvl_serial":
                try:
                    hkvl_tare_sample_count(force.get("tareSamples", 0))
                except ValueError:
                    # 旧版允许不足的样本窗口；只迁移这一项，不能因此重置整份设备配置。
                    old_samples = force.get("tareSamples")
                    force["tareSamples"] = 0
                    self.logs.warning("[FORCE]", f"旧 HKVL Tare 样本数 {old_samples!r} 不再支持，已改为默认 200")
            # 同理只迁移回放跟踪阈值，避免严格校验让设置无法修复或触发整份配置重置。
            replay_notes = migrate_replay_tracking_limits(merged.get("safety"))
            for note in replay_notes:
                self.logs.warning("[BACKEND]", note)
            validated = AppConfig.model_validate(merged).model_dump(mode="json")
            # True == 1.0 在 Python 中相等，按迁移记录决定写回，确保磁盘上的旧值也被修正。
            if merged != data or replay_notes:
                return self.save_config(validated, emit_log=False, source="startup")
            elif key is not None:
                # 读取期间若有 save_config，本次结果可能是旧内容，不存缓存。
                with self._cache_lock:
                    if self._cache_gen == gen:
                        self._cache = (key, copy.deepcopy(validated))
            return validated
        except (json.JSONDecodeError, ValueError) as exc:
            config = default_config()
            self.save_config(config, source="startup")
            self.logs.warning(
                "[BACKEND]",
                f"config.json was invalid; default config restored: {type(exc).__name__}: {exc}",
            )
            return config

    def save_config(
        self,
        config: dict[str, Any],
        emit_log: bool = True,
        *,
        source: str = "ui",
        op_id: str | None = None,
        before_commit: Callable[[], None] | None = None,
        home_reference_update: bool = False,
        work_origin_update: bool = False,
        confirm_mapping_side: str | None = None,
    ) -> dict[str, Any]:
        old_config: dict[str, Any] = {}
        if self.config_path.exists():
            try:
                loaded = json.loads(self.config_path.read_text(encoding="utf-8"))
                old_config = loaded if isinstance(loaded, dict) else {}
            except (OSError, json.JSONDecodeError):
                old_config = {}
        if isinstance(config, dict):
            _normalize_right_pitch_window(config)
            raw_motion = config.get("motion", {}) if isinstance(config.get("motion"), dict) else {}
            # 兼容旧配置/快照，但不再保存已移除的开机自动运动设置。
            raw_motion.pop("homeOnStartup", None)
            _ensure_home_reference_model(
                config,
                isinstance(raw_motion, dict)
                and raw_motion.get("homeReferenceVersion") == ICF_HOME_REFERENCE_VERSION,
            )
            if not work_origin_update:
                # 旧设置页/快照只能保留未改动坐标的证明，不能自行激活旧计数或偏移。
                old_motion = old_config.get("motion", {})
                old_origin = old_motion.get("origin", {})
                origin = config["motion"].get("origin", {})
                old_offset = old_motion.get("workOriginOffset", {})
                offset = config["motion"]["workOriginOffset"]
                for side in ("left", "right"):
                    old_pulses = old_origin.get(f"{side}Pulse", [])
                    new_pulses = origin.get(f"{side}Pulse", [])
                    same_pulses = [isinstance(old_pulses, list) and len(old_pulses) == 6
                                   and isinstance(new_pulses, list) and len(new_pulses) == 6
                                   and old_pulses[i] == new_pulses[i] for i in range(6)]
                    ids = axis_instance_ids(old_origin, f"{side}AxisInstanceId")
                    origin[f"{side}AxisInstanceId"] = [ids[i] if same_pulses[i] else "" for i in range(6)]
                    key = f"previous{side.title()}AxisInstanceId"
                    previous_pulses = f"previous{side.title()}Pulse"
                    origin[key] = axis_instance_ids(old_origin, key) if old_origin.get(previous_pulses) == origin.get(previous_pulses) else [""] * 6
                    kinds = offset_reference_kinds(old_offset, side)
                    old_deltas = old_offset.get(f"{side}PulseDelta", [])
                    offset[f"{side}AxisReferenceKind"] = [
                        kinds[i] if same_pulses[i]
                        and isinstance(old_deltas, list) and len(old_deltas) == 6
                        and old_deltas[i] == offset[f"{side}PulseDelta"][i]
                        else "" for i in range(6)
                    ]
            if not home_reference_update:
                # 普通设置保存/旧快照不能伪造或恢复寻零完成标记；改目标脉冲则撤销确认。
                previous = old_config.get("motion", {}).get("homeReference", {})
                reference = config["motion"]["homeReference"]
                for side in ("left", "right"):
                    old_flags = previous.get(f"{side}AxisConfirmed", [])
                    old_pulses = previous.get(f"{side}Pulse", [])
                    reference[f"{side}AxisConfirmed"] = [
                        index < len(old_flags) and old_flags[index] is True
                        and index < len(old_pulses) and old_pulses[index] == reference[f"{side}Pulse"][index]
                        for index in range(6)
                    ]
                    old_instance_ids = previous.get(f"{side}AxisInstanceId", [])
                    reference[f"{side}AxisInstanceId"] = [
                        str(old_instance_ids[index]) if reference[f"{side}AxisConfirmed"][index]
                        and isinstance(old_instance_ids, list) and index < len(old_instance_ids)
                        and old_instance_ids[index] else ""
                        for index in range(6)
                    ]
                    limit_key = f"{side}AxisLimitReference"
                    old_limits = previous.get(limit_key, [])
                    if limit_key in previous or limit_key in reference:
                        reference[limit_key] = [
                            reference[f"{side}AxisConfirmed"][index]
                            and index < len(old_limits) and old_limits[index] is True
                            for index in range(6)
                        ]
        invalidate_changed_force_mappings(old_config, config, confirm_side=confirm_mapping_side)
        validate_force_config(config)
        validated = AppConfig.model_validate(config).model_dump(mode="json")
        old_hash = stable_config_hash(old_config) if old_config else "-"
        new_hash = stable_config_hash(validated)
        self._backup_current_work_origin(old_config)
        self._atomic_write_json(self.config_path, validated, before_commit=before_commit)
        with self._cache_lock:
            self._cache, self._cache_gen = None, self._cache_gen + 1
        if emit_log:
            changes = _changed_config_leaves(old_config, validated)
            for key, old, new in changes[:50]:
                self.logs.event(
                    "[BACKEND]",
                    "INFO",
                    "config_write",
                    component="CONFIG",
                    op_id=op_id,
                    source=source,
                    scope=key.split(".", 1)[0],
                    key=key,
                    old=old,
                    new=new,
                    oldHash=old_hash,
                    newHash=new_hash,
                    configPath=str(self.config_path),
                )
            if len(changes) > 50:
                self.logs.event(
                    "[BACKEND]",
                    "WARNING",
                    "config_write",
                    component="CONFIG",
                    op_id=op_id,
                    source=source,
                    scope="all",
                    key="truncated",
                    old=f"{len(changes)} changes",
                    new="first 50 logged",
                    oldHash=old_hash,
                    newHash=new_hash,
                    configPath=str(self.config_path),
                )
        return validated

    def apply_config(
        self, config: dict[str, Any] | None = None, *,
        before_commit: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        active = self.save_config(config, before_commit=before_commit) if config is not None else self.get_config()
        self.logs.info("[HAL]", "settings applied to backend runtime config")
        return active

    def list_snapshots(self, scope: SnapshotScope | None = None) -> list[dict[str, Any]]:
        snapshots: list[ParameterSnapshot] = []
        for path in sorted(self.snapshot_dir.glob("*.json"), reverse=True):
            try:
                snapshot = ParameterSnapshot.model_validate(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError, ValueError):
                continue
            if scope is None or snapshot.scope == scope:
                snapshots.append(snapshot)
        return [snapshot.model_dump(mode="json") for snapshot in snapshots]

    def create_snapshot(self, request: SnapshotCreateRequest) -> dict[str, Any]:
        config = request.config if request.config is not None else self._snapshot_config(request.scope)
        if isinstance(config, MotionCardSnapshotConfig):
            payload: dict[str, Any] | MotionCardSnapshotConfig = config
        else:
            payload = dict(config)
        snapshot = ParameterSnapshot(
            id=self._snapshot_id(request.scope, request.name),
            name=request.name,
            createdAt=now_ms(),
            scope=request.scope,
            config=payload,
        )
        self._write_snapshot(snapshot)
        self.logs.info("[BACKEND]", f"{self._scope_label(request.scope)}快照已保存：{request.name}")
        return snapshot.model_dump(mode="json")

    def apply_snapshot(
        self, snapshot_id: str, *, before_commit: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        snapshot = self._read_snapshot(snapshot_id)
        next_config = self._snapshot_config_for_apply(snapshot)
        saved = self.save_config(next_config, emit_log=False, before_commit=before_commit)
        self.logs.info("[BACKEND]", f"{self._scope_label(snapshot.scope)}快照已应用：{snapshot.name}")
        return saved

    def preview_snapshot(self, snapshot_id: str) -> dict[str, Any]:
        snapshot = self._read_snapshot(snapshot_id)
        return self._snapshot_config_for_apply(snapshot)

    def _snapshot_config_for_apply(self, snapshot: ParameterSnapshot) -> dict[str, Any]:
        active = self.get_config()
        if snapshot.scope == "all":
            candidate = AppConfig.model_validate(snapshot.config).model_dump(mode="json")
            # 旧全量快照可能含字符串回放阈值：只迁移候选副本，快照文件保持原样。
            for note in migrate_replay_tracking_limits(candidate.get("safety")):
                self.logs.warning("[BACKEND]", f"快照“{snapshot.name}”{note}")
            invalidate_changed_force_mappings(active, candidate)
            return candidate
        motion_config = MotionCardSnapshotConfig.model_validate(snapshot.config)
        return self._apply_motion_snapshot(active, snapshot.scope, motion_config)

    def delete_snapshot(self, snapshot_id: str) -> None:
        path = self._snapshot_path(snapshot_id)
        if not path.exists():
            raise FileNotFoundError(snapshot_id)
        path.unlink()
        self.logs.info("[BACKEND]", "参数快照已删除")

    def _snapshot_config(self, scope: SnapshotScope) -> dict[str, Any]:
        config = self.get_config()
        if scope == "all":
            return config
        side = "left" if scope == "motion-left" else "right"
        return {
            "cardNo": config["motion"][f"{side}CardNo"],
            "motionThreadHz": config["motion"]["motionThreadHz"],
            "yawSoftLimitDeg": config["motion"]["yawSoftLimitDeg"],
            "positionSource": config["motion"]["positionSource"],
            "profile": config["motion"][f"{side}Profile"],
            "softLimits": config["motion"][f"{side}SoftLimits"],
        }

    def _apply_motion_snapshot(
        self,
        config: dict[str, Any],
        scope: SnapshotScope,
        snapshot: MotionCardSnapshotConfig,
    ) -> dict[str, Any]:
        side = "left" if scope == "motion-left" else "right"
        next_config: dict[str, Any] = json.loads(json.dumps(config))
        next_config["motion"][f"{side}CardNo"] = snapshot.cardNo
        next_config["motion"]["motionThreadHz"] = snapshot.motionThreadHz
        next_config["motion"]["yawSoftLimitDeg"] = snapshot.yawSoftLimitDeg
        next_config["motion"]["positionSource"] = snapshot.positionSource
        next_config["motion"][f"{side}Profile"] = snapshot.profile.model_dump(mode="json")
        next_config["motion"][f"{side}SoftLimits"] = snapshot.softLimits.model_dump(mode="json")
        return next_config

    def _snapshot_id(self, scope: SnapshotScope, name: str) -> str:
        safe_name = SNAPSHOT_ID_SAFE.sub("-", name.strip())[:48].strip("-") or "snapshot"
        return f"{scope}-{now_ms()}-{safe_name}"

    def _snapshot_path(self, snapshot_id: str) -> Path:
        safe_id = SNAPSHOT_ID_SAFE.sub("-", snapshot_id)
        return self.snapshot_dir / f"{safe_id}.json"

    def _write_snapshot(self, snapshot: ParameterSnapshot) -> None:
        self._snapshot_path(snapshot.id).write_text(
            json.dumps(snapshot.model_dump(mode="json"), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _backup_current_work_origin(self, config: dict[str, Any]) -> None:
        motion = config.get("motion") if isinstance(config, dict) else None
        if not isinstance(motion, dict):
            return
        origin = motion.get("origin")
        if not isinstance(origin, dict):
            return
        if not bool(origin.get("valid") or origin.get("leftValid") or origin.get("rightValid")):
            return
        origin_copy = json.loads(json.dumps(origin))
        origin_hash = stable_config_hash({"origin": origin_copy})
        backup_path = self.work_origin_backup_dir / f"work-origin-{origin_hash[:12]}.json"
        if backup_path.exists():
            return
        payload: dict[str, Any] = {
            "createdAt": now_ms(),
            "sourceConfigPath": str(self.config_path),
            "sourceConfigHash": stable_config_hash(config),
            "originHash": origin_hash,
            "origin": origin_copy,
        }
        home_reference = motion.get("homeReference")
        if isinstance(home_reference, dict):
            payload["homeReference"] = json.loads(json.dumps(home_reference))
        work_origin_offset = motion.get("workOriginOffset")
        if isinstance(work_origin_offset, dict):
            payload["workOriginOffset"] = json.loads(json.dumps(work_origin_offset))
        self._atomic_write_json(backup_path, payload)

    def _atomic_write_json(
        self, path: Path, payload: dict[str, Any], *,
        before_commit: Callable[[], None] | None = None,
    ) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=path.parent,
                prefix=f"{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temp_file:
                temp_name = temp_file.name
                temp_file.write(json.dumps(payload, ensure_ascii=False, indent=2))
                temp_file.flush()
                os.fsync(temp_file.fileno())
            for attempt in range(5):
                if before_commit is not None:
                    before_commit()
                try:
                    os.replace(temp_name, path)
                    break
                except PermissionError as exc:
                    # Windows 读句柄可能短暂阻止替换；只重试落盘，不重发设备命令。
                    if getattr(exc, "winerror", None) not in {5, 32, 33} or attempt == 4:
                        raise
                    time.sleep(0.05)
        finally:
            if temp_name is not None:
                temp_path = Path(temp_name)
                if temp_path.exists():
                    temp_path.unlink(missing_ok=True)

    def _read_snapshot(self, snapshot_id: str) -> ParameterSnapshot:
        path = self._snapshot_path(snapshot_id)
        if not path.exists():
            raise FileNotFoundError(snapshot_id)
        return ParameterSnapshot.model_validate(json.loads(path.read_text(encoding="utf-8")))

    def _scope_label(self, scope: SnapshotScope) -> str:
        if scope == "all":
            return "全局硬件"
        if scope == "motion-left":
            return "左臂运动控制卡"
        return "右臂运动控制卡"

    def _merge_defaults(self, data: dict[str, Any]) -> dict[str, Any]:
        def merge(default: Any, current: Any) -> Any:
            if isinstance(default, dict) and isinstance(current, dict):
                result = dict(default)
                for key, value in current.items():
                    result[key] = merge(default.get(key), value) if key in default else value
                return result
            return current if current is not None else default

        merged = cast(dict[str, Any], merge(default_config(), data))
        if isinstance(merged.get("motion"), dict):
            merged["motion"].pop("homeOnStartup", None)
        return merged

    def _migrate_config(
        self,
        config: dict[str, Any],
        has_current_teleop_strategy: bool,
        has_current_work_origin_strategy: bool,
        has_current_home_reference_strategy: bool,
        has_current_camera_tuning_defaults: bool,
        has_axis_sign_calibration: bool,
        has_pgea_gripper_schema: bool = True,
    ) -> dict[str, Any]:
        force = config.get("force", {})
        if isinstance(force, dict) and not has_axis_sign_calibration:
            compliance = force.get("compliance", {})
            if isinstance(compliance, dict):
                compliance["enabled"] = False
                for side in ("left", "right"):
                    side_config = compliance.get(side, {})
                    if isinstance(side_config, dict):
                        side_config["mappingConfirmed"] = False
        teleop = config.get("teleop", {})
        has_previous_yaw_disabled_strategy = (
            isinstance(teleop, dict)
            and teleop.get("strategyVersion") == ICF_TELEOP_PREVIOUS_STRATEGY_VERSION
        )
        if has_previous_yaw_disabled_strategy:
            _normalize_yaw_enabled(config)
            teleop["strategyVersion"] = ICF_TELEOP_STRATEGY_VERSION
        if (
            isinstance(teleop, dict)
            and not has_current_teleop_strategy
            and not has_previous_yaw_disabled_strategy
        ):
            for key, value in ICF_TELEOP_DEFAULTS.items():
                teleop[key] = json.loads(json.dumps(value))
            teleop["leftGravityCompensation"] = True
            teleop["rightGravityCompensation"] = True
            teleop["leftForceFeedback"] = True
            teleop["rightForceFeedback"] = True
            teleop["leftGravityScale"] = ICF_TELEOP_DEFAULTS["leftGravityScale"]
            teleop["rightGravityScale"] = ICF_TELEOP_DEFAULTS["rightGravityScale"]
            motion = config.get("motion", {})
            if isinstance(motion, dict):
                motion["leftSoftLimits"] = json.loads(json.dumps(ICF_LEFT_MOTION_SOFT_LIMITS))
                motion["rightSoftLimits"] = json.loads(json.dumps(ICF_RIGHT_MOTION_SOFT_LIMITS))
                motion["yawSoftLimitDeg"] = 7
                motion["kinematics"] = json.loads(json.dumps(ICF_KINEMATICS_DEFAULTS))
            safety = config.get("safety", {})
            if isinstance(safety, dict):
                safety["yawSoftLimitDeg"] = 7
            gripper = config.get("gripper", {})
            if isinstance(gripper, dict) and not has_pgea_gripper_schema:
                gripper.setdefault("leftPort", "COM8")
                gripper.setdefault("rightPort", "COM9")
                gripper["model"] = "PGEA-2-10-O-S"
                gripper["driver"] = "pgea"
                gripper["leftSlaveId"] = 1
                gripper["rightSlaveId"] = 1
                gripper["strokeMm"] = 10.0
                gripper["workerTransport"] = "pgea_serial"
                gripper["processWorkersEnabled"] = False
            gripper_teleop = teleop.get("gripperTeleop", {})
            if isinstance(gripper_teleop, dict):
                gripper_teleop["enabled"] = True
                gripper_teleop["leftGapMinMm"] = 0.0
                gripper_teleop["leftGapMaxMm"] = 25.0
                gripper_teleop["rightGapMinMm"] = 0.0
                gripper_teleop["rightGapMaxMm"] = 25.0
                gripper_teleop["leftGapInvert"] = False
                gripper_teleop["rightGapInvert"] = False
                gripper_teleop["gripSpeed"] = 255
                gripper_teleop["gripTorque"] = 1
                gripper_teleop["positionDeadbandCounts"] = 1
                gripper_teleop["minCommandIntervalMs"] = 20
                gripper_teleop["autoGapCalibration"] = True
                gripper_teleop["autoGapMinSpanMm"] = 2.0
                gripper_teleop["autoGapMarginMm"] = 1.0
                gripper_teleop["leftSourceHand"] = "PhysicalLeft"
                gripper_teleop["rightSourceHand"] = "PhysicalRight"
        if isinstance(teleop, dict):
            teleop.pop("engine", None)
            teleop.setdefault("controlMode", "incremental_position")
            teleop.setdefault("mappingMode", ICF_TELEOP_DEFAULTS["mappingMode"])
            if teleop.get("mappingMode") not in {"direct", "legacy"}:
                teleop["mappingMode"] = ICF_TELEOP_DEFAULTS["mappingMode"]
            if teleop.get("controlMode") == "incremental":
                teleop["controlMode"] = "incremental_position"
            if teleop.get("controlMode") == "velocity_admittance":
                teleop["controlMode"] = "incremental_position"
            teleop.setdefault("nativeLoopHz", 100)
            teleop.setdefault("nativeTranslationDeadzoneM", 0.002)
            teleop.setdefault("nativeTranslationFullScaleM", 0.04)
            teleop.setdefault("nativeRotationDeadzoneDeg", 2.0)
            teleop.setdefault("nativeRotationFullScaleDeg", 30.0)
            teleop.setdefault("nativeVelocitySmoothingMs", 40.0)
        if isinstance(teleop, dict):
            if teleop.get("swapHands") is True:
                teleop["swapHands"] = ICF_TELEOP_DEFAULTS["swapHands"]
            if teleop.get("swapTeleopChannels") is False:
                teleop["swapTeleopChannels"] = ICF_TELEOP_DEFAULTS["swapTeleopChannels"]
            try:
                scale_defaults = (
                    float(teleop.get("leftTranslationScale", 0.0)),
                    float(teleop.get("rightTranslationScale", 0.0)),
                    float(teleop.get("leftRotationScale", 0.0)),
                    float(teleop.get("rightRotationScale", 0.0)),
                )
            except (TypeError, ValueError):
                scale_defaults = (0.0, 0.0, 0.0, 0.0)
            if scale_defaults == (1.25, 1.25, 1.20, 1.20):
                teleop["leftTranslationScale"] = ICF_TELEOP_DEFAULTS["leftTranslationScale"]
                teleop["rightTranslationScale"] = ICF_TELEOP_DEFAULTS["rightTranslationScale"]
                teleop["leftRotationScale"] = ICF_TELEOP_DEFAULTS["leftRotationScale"]
                teleop["rightRotationScale"] = ICF_TELEOP_DEFAULTS["rightRotationScale"]
            try:
                translation_speed = (
                    float(teleop.get("translationStartVelocityUmS", 0.0)),
                    float(teleop.get("translationMaxVelocityUmS", 0.0)),
                )
            except (TypeError, ValueError):
                translation_speed = (0.0, 0.0)
            if translation_speed in {(400.0, 5000.0), (600.0, 8000.0), (900.0, 12000.0)}:
                teleop["translationStartVelocityUmS"] = ICF_TELEOP_DEFAULTS["translationStartVelocityUmS"]
                teleop["translationMaxVelocityUmS"] = ICF_TELEOP_DEFAULTS["translationMaxVelocityUmS"]
            try:
                rotation_speed = (
                    float(teleop.get("rotationStartVelocityDegS", 0.0)),
                    float(teleop.get("rotationMaxVelocityDegS", 0.0)),
                )
            except (TypeError, ValueError):
                rotation_speed = (0.0, 0.0)
            if rotation_speed in {(1.0, 12.0), (1.5, 18.0)}:
                teleop["rotationStartVelocityDegS"] = ICF_TELEOP_DEFAULTS["rotationStartVelocityDegS"]
                teleop["rotationMaxVelocityDegS"] = ICF_TELEOP_DEFAULTS["rotationMaxVelocityDegS"]
            try:
                profile_times = (
                    float(teleop.get("motionProfileAccSec", 0.0)),
                    float(teleop.get("motionProfileDecSec", 0.0)),
                )
            except (TypeError, ValueError):
                profile_times = (0.0, 0.0)
            if profile_times in {(0.05, 0.05), (0.04, 0.04)}:
                teleop["motionProfileAccSec"] = ICF_TELEOP_DEFAULTS["motionProfileAccSec"]
                teleop["motionProfileDecSec"] = ICF_TELEOP_DEFAULTS["motionProfileDecSec"]
            if teleop.get("leftAxisOutputScale") == [0.65, 0.45, 0.45, 0.60, 0.16, 0.20]:
                teleop["leftAxisOutputScale"] = json.loads(json.dumps(ICF_TELEOP_DEFAULTS["leftAxisOutputScale"]))
            if teleop.get("rightAxisOutputScale") == [0.65, 0.45, 0.45, 0.55, 0.16, 0.25]:
                teleop["rightAxisOutputScale"] = json.loads(json.dumps(ICF_TELEOP_DEFAULTS["rightAxisOutputScale"]))
            if teleop.get("leftAxisOutputScale") == [0.40, 0.25, 0.25, 0.40, 0.20, 0.20]:
                teleop["leftAxisOutputScale"] = json.loads(json.dumps(ICF_TELEOP_DEFAULTS["leftAxisOutputScale"]))
            if teleop.get("rightAxisOutputScale") == [0.40, 0.25, 0.25, 0.40, 0.20, 0.20]:
                teleop["rightAxisOutputScale"] = json.loads(json.dumps(ICF_TELEOP_DEFAULTS["rightAxisOutputScale"]))
            if teleop.get("leftAxisOutputScale") == [0.40, 0.25, 0.25, 0.40, 0.10, 0.15]:
                teleop["leftAxisOutputScale"] = json.loads(json.dumps(ICF_TELEOP_DEFAULTS["leftAxisOutputScale"]))
            if teleop.get("rightAxisOutputScale") == [0.40, 0.25, 0.25, 0.40, 0.10, 0.15]:
                teleop["rightAxisOutputScale"] = json.loads(json.dumps(ICF_TELEOP_DEFAULTS["rightAxisOutputScale"]))
            if teleop.get("leftAxisOutputScale") == [0.40, 0.25, 0.25, 0.40, 0.08, 0.10]:
                teleop["leftAxisOutputScale"] = json.loads(json.dumps(ICF_TELEOP_DEFAULTS["leftAxisOutputScale"]))
            if teleop.get("rightAxisOutputScale") == [0.40, 0.25, 0.25, 0.35, 0.08, 0.15]:
                teleop["rightAxisOutputScale"] = json.loads(json.dumps(ICF_TELEOP_DEFAULTS["rightAxisOutputScale"]))
            if teleop.get("leftAxisOutputScale") == [0.20, 0.20, 0.20, 0.25, 0.25, 1.00]:
                teleop["leftAxisOutputScale"] = json.loads(json.dumps(ICF_TELEOP_DEFAULTS["leftAxisOutputScale"]))
            if teleop.get("rightAxisOutputScale") == [0.20, 0.20, 0.20, 0.25, 0.25, 1.00]:
                teleop["rightAxisOutputScale"] = json.loads(json.dumps(ICF_TELEOP_DEFAULTS["rightAxisOutputScale"]))
            if teleop.get("leftAxisOutputScale") == [1, 1, 1, 1, 1, 1]:
                teleop["leftAxisOutputScale"] = json.loads(json.dumps(ICF_TELEOP_DEFAULTS["leftAxisOutputScale"]))
            if teleop.get("rightAxisOutputScale") == [1, 1, 1, 1, 1, 1]:
                teleop["rightAxisOutputScale"] = json.loads(json.dumps(ICF_TELEOP_DEFAULTS["rightAxisOutputScale"]))
            if teleop.get("leftAxisOutputScale") == [0.60, 0.30, 0.30, 1.50, 0.30, 1.00]:
                teleop["leftAxisOutputScale"] = json.loads(json.dumps(ICF_TELEOP_DEFAULTS["leftAxisOutputScale"]))
            if teleop.get("rightAxisOutputScale") == [0.60, 0.30, 0.30, 1.50, 0.30, 0.30]:
                teleop["rightAxisOutputScale"] = json.loads(json.dumps(ICF_TELEOP_DEFAULTS["rightAxisOutputScale"]))
            if teleop.get("leftAxisOutputScale") == [0.60, 0.30, 0.30, 1.50, 1.00, 1.00]:
                teleop["leftAxisOutputScale"] = json.loads(json.dumps(ICF_TELEOP_DEFAULTS["leftAxisOutputScale"]))
            if teleop.get("rightAxisOutputScale") == [0.60, 0.30, 0.30, 1.50, 1.00, 0.30]:
                teleop["rightAxisOutputScale"] = json.loads(json.dumps(ICF_TELEOP_DEFAULTS["rightAxisOutputScale"]))
            if float(teleop.get("translationDeadzone", 0.0)) == 0.00001:
                teleop["translationDeadzone"] = ICF_TELEOP_DEFAULTS["translationDeadzone"]
            if float(teleop.get("rotationDeadzone", 0.0)) == 0.02:
                teleop["rotationDeadzone"] = ICF_TELEOP_DEFAULTS["rotationDeadzone"]
            if float(teleop.get("translationPulseDeadband", 0.0)) == 2:
                teleop["translationPulseDeadband"] = ICF_TELEOP_DEFAULTS["translationPulseDeadband"]
            if float(teleop.get("rotationPulseDeadband", 0.0)) == 2:
                teleop["rotationPulseDeadband"] = ICF_TELEOP_DEFAULTS["rotationPulseDeadband"]
            if float(teleop.get("translationInputEpsilon", 0.0)) in {0.000005, 0.00002}:
                teleop["translationInputEpsilon"] = ICF_TELEOP_DEFAULTS["translationInputEpsilon"]
            if float(teleop.get("rotationInputEpsilon", 0.0)) in {0.03, 0.08, 0.12}:
                teleop["rotationInputEpsilon"] = ICF_TELEOP_DEFAULTS["rotationInputEpsilon"]
            if float(teleop.get("translationMinActivePulse", 0.0)) == 3:
                teleop["translationMinActivePulse"] = ICF_TELEOP_DEFAULTS["translationMinActivePulse"]
            if float(teleop.get("rotationMinActivePulse", 0.0)) == 3:
                teleop["rotationMinActivePulse"] = ICF_TELEOP_DEFAULTS["rotationMinActivePulse"]
            if int(teleop.get("continuousMicroConfirmTicks", 0)) == 2:
                teleop["continuousMicroConfirmTicks"] = ICF_TELEOP_DEFAULTS["continuousMicroConfirmTicks"]
            if teleop.get("leftDirectionSign") != ICF_TELEOP_DEFAULTS["leftDirectionSign"]:
                teleop["leftDirectionSign"] = json.loads(json.dumps(ICF_TELEOP_DEFAULTS["leftDirectionSign"]))
            if teleop.get("rightDirectionSign") != ICF_TELEOP_DEFAULTS["rightDirectionSign"]:
                teleop["rightDirectionSign"] = json.loads(json.dumps(ICF_TELEOP_DEFAULTS["rightDirectionSign"]))
            if teleop.get("leftImpulseCoeff") != ICF_TELEOP_DEFAULTS["leftImpulseCoeff"]:
                teleop["leftImpulseCoeff"] = json.loads(json.dumps(ICF_TELEOP_DEFAULTS["leftImpulseCoeff"]))
            if teleop.get("rightImpulseCoeff") != ICF_TELEOP_DEFAULTS["rightImpulseCoeff"]:
                teleop["rightImpulseCoeff"] = json.loads(json.dumps(ICF_TELEOP_DEFAULTS["rightImpulseCoeff"]))
            if teleop.get("syncImpulseCoeffFromKinematics") is not False:
                teleop["syncImpulseCoeffFromKinematics"] = False
        cameras = config.get("cameras", {})
        if isinstance(cameras, dict):
            # 只迁移已发布的旧默认路径，保留用户后来确认的稳定绑定。
            if cameras.get("globalIdentity") in {
                r"USB\VID_0ABD&PID_8050&MI_00\7&1396F44D&0&0000",
                r"USB\VID_0ABD&PID_8050&MI_00\7&124CCBA8&0&0000",
            }:
                cameras["global"] = ICF_CAMERA_DEFAULTS["global"]
                cameras["globalIdentity"] = ICF_CAMERA_DEFAULTS["globalIdentity"]
                old_wrist_identities = {
                    r"USB\VID_0ABD&PID_8050&MI_00\7&398F0A3&0&0000",
                    r"USB\VID_0ABD&PID_8050&MI_00\7&7861A93&0&0000",
                    r"USB\VID_0ABD&PID_8050&MI_00\8&3724732E&0&0000",
                }
                for role in ("wristLeft", "wristRight"):
                    if cameras.get(f"{role}Identity") in old_wrist_identities:
                        cameras[role] = "index -1"
                        cameras[f"{role}Identity"] = ""
            # 新绑定的稳定身份优先于历史 index 标签，重载时不能被默认迁移覆盖。
            has_explicit_camera_identity = any(
                cameras.get(key) and cameras[key] != ICF_CAMERA_DEFAULTS[key]
                for key in ("globalIdentity", "wristLeftIdentity", "wristRightIdentity")
            )
            has_legacy_reversed_wrist_cameras = (
                cameras.get("global") == "AR0234 / index 2"
                and cameras.get("wristLeft") == "IMX258 / index 1"
                and cameras.get("wristRight") == "IMX258 / index 0"
            )
            has_legacy_cyclic_camera_roles = (
                cameras.get("global") == "AR0234 / index 2"
                and cameras.get("wristLeft") == "IMX258 / index 0"
                and cameras.get("wristRight") == "IMX258 / index 1"
            )
            has_previous_imx258_camera_defaults = (
                cameras.get("global") == "AR0234 / index 1"
                and cameras.get("wristLeft") == "IMX258 / index 2"
                and cameras.get("wristRight") == "IMX258 / index 0"
            )
            has_previous_imx335_camera_defaults = (
                cameras.get("global") == "IMX335 / index 1"
                and cameras.get("wristLeft") == "IMX335 / index 2"
                and cameras.get("wristRight") == "IMX335 / index 0"
            )
            if not has_explicit_camera_identity and (
                has_legacy_reversed_wrist_cameras
                or has_legacy_cyclic_camera_roles
                or has_previous_imx258_camera_defaults
                or has_previous_imx335_camera_defaults
            ):
                for key, value in ICF_CAMERA_DEFAULTS.items():
                    if key in {"tuning", "microscopeEnabled", "microscopeIdentity"}:
                        continue
                    cameras[key] = json.loads(json.dumps(value))
            _normalize_camera_tuning_defaults(config, has_current_camera_tuning_defaults)
        motion = config.get("motion", {})
        if isinstance(motion, dict):
            # 仅迁移 Card 0 Yaw 的旧默认当量，保留用户自定义标定。
            kinematics = motion.get("kinematics")
            if isinstance(kinematics, dict):
                for key in ("rightPulsePerUnit", "rightSignedPulsePerUnit"):
                    values = kinematics.get(key)
                    if isinstance(values, list) and len(values) == 6 and values[5] == 333.3333:
                        kinematics[key] = [*values[:5], 3333.3333]
            if self._uses_legacy_motion_profile(motion.get("leftProfile")):
                motion["leftProfile"] = json.loads(json.dumps(default_config()["motion"]["leftProfile"]))
            if self._uses_legacy_motion_profile(motion.get("rightProfile")):
                motion["rightProfile"] = json.loads(json.dumps(default_config()["motion"]["rightProfile"]))
            if self._uses_pre_icf_rotation_profile(motion.get("leftProfile")):
                motion["leftProfile"] = json.loads(json.dumps(default_config()["motion"]["leftProfile"]))
            if self._uses_pre_icf_rotation_profile(motion.get("rightProfile")):
                motion["rightProfile"] = json.loads(json.dumps(default_config()["motion"]["rightProfile"]))
            if motion.get("leftSoftLimits") == DEFAULT_SOFT_LIMITS:
                motion["leftSoftLimits"] = json.loads(json.dumps(ICF_LEFT_MOTION_SOFT_LIMITS))
            if motion.get("rightSoftLimits") == DEFAULT_SOFT_LIMITS:
                motion["rightSoftLimits"] = json.loads(json.dumps(ICF_RIGHT_MOTION_SOFT_LIMITS))
            if motion.get("leftSoftLimits") == ICF_LEFT_MOTION_LEGACY_ANCHORED_LIMITS:
                motion["leftSoftLimits"] = json.loads(json.dumps(ICF_LEFT_MOTION_MECHANICAL_LIMITS))
            if motion.get("rightSoftLimits") == ICF_RIGHT_MOTION_LEGACY_ANCHORED_LIMITS:
                motion["rightSoftLimits"] = json.loads(json.dumps(ICF_RIGHT_MOTION_MECHANICAL_LIMITS))
        if isinstance(motion, dict) and not has_current_work_origin_strategy:
            origin = motion.get("origin", {})
            origin_valid = isinstance(origin, dict) and bool(origin.get("valid", False))
            if not origin_valid:
                motion["origin"] = json.loads(json.dumps(ICF_WORK_ORIGIN_DEFAULTS))
            left_limits = motion.get("leftSoftLimits")
            right_limits = motion.get("rightSoftLimits")
            left_limits = left_limits if isinstance(left_limits, dict) else ICF_LEFT_MOTION_SOFT_LIMITS
            right_limits = right_limits if isinstance(right_limits, dict) else ICF_RIGHT_MOTION_SOFT_LIMITS
            motion["rotationWorkLimits"] = rotation_work_limits_from_soft_limits(left_limits, right_limits)
            motion["leftSoftLimits"] = json.loads(json.dumps(ICF_LEFT_MOTION_MECHANICAL_LIMITS))
            motion["rightSoftLimits"] = json.loads(json.dumps(ICF_RIGHT_MOTION_MECHANICAL_LIMITS))
            motion["workOriginStrategyVersion"] = ICF_WORK_ORIGIN_VERSION
        if isinstance(motion, dict):
            motion.setdefault("rotationWorkLimits", json.loads(json.dumps(ICF_ROTATION_WORK_LIMIT_DEFAULTS)))
            _ensure_home_reference_model(config, has_current_home_reference_strategy)
        _normalize_left_yaw_window(config)
        _normalize_right_roll_window(config)
        _normalize_right_pitch_window(config)
        _reenable_default_rotation_work_limits(config)
        if isinstance(motion, dict):
            reanchor_motion_soft_limits_to_current_origin(config)
            if has_current_home_reference_strategy:
                _invalidate_origin_sides_outside_effective_limits(config)
        if not has_current_home_reference_strategy:
            _reanchor_stale_origin_windows(config)
        gripper_teleop = teleop.get("gripperTeleop", {})
        if isinstance(gripper_teleop, dict):
            default_thresholds = (
                float(gripper_teleop.get("openThreshold", 0.30)) == 0.30
                and float(gripper_teleop.get("closeThreshold", 0.70)) == 0.70
            )
            if default_thresholds:
                for key in ("leftGapMaxMm", "rightGapMaxMm"):
                    if float(gripper_teleop.get(key, 25.0)) == 50.0:
                        gripper_teleop[key] = 25.0
            if (
                gripper_teleop.get("leftSourceHand") == "PhysicalRight"
                and gripper_teleop.get("rightSourceHand") == "PhysicalLeft"
            ):
                gripper_teleop["leftSourceHand"] = "PhysicalLeft"
                gripper_teleop["rightSourceHand"] = "PhysicalRight"
            gripper_teleop.setdefault("leftSourceHand", "PhysicalLeft")
            gripper_teleop.setdefault("rightSourceHand", "PhysicalRight")
            gripper_teleop.setdefault("leftGapInvert", False)
            if gripper_teleop.get("rightGapInvert") is True:
                gripper_teleop["rightGapInvert"] = False
            gripper_teleop.setdefault("rightGapInvert", False)
        gripper = config.get("gripper", {})
        if isinstance(gripper, dict):
            gripper.pop("sampleMode", None)
            # 从旧版 Jodell 配置升级到 PGEA-2-10-O-S：保留 COM 口，只迁移旧 26 mm / 从站 10,9 默认值。
            if not has_pgea_gripper_schema:
                gripper["model"] = "PGEA-2-10-O-S"
                gripper["driver"] = "pgea"
                if _float_close(gripper.get("strokeMm"), 26.0):
                    gripper["strokeMm"] = 10.0
                if gripper.get("leftSlaveId") == 10:
                    gripper["leftSlaveId"] = 1
                if gripper.get("rightSlaveId") == 9:
                    gripper["rightSlaveId"] = 1
                if gripper.get("workerTransport") in {"dll", "modbus"}:
                    gripper["workerTransport"] = "pgea_serial"
                gripper["processWorkersEnabled"] = False
                stroke = float(gripper.get("strokeMm", 10.0))
                for key in ("targetLeftMm", "targetRightMm"):
                    try:
                        gripper[key] = min(max(float(gripper.get(key, stroke)), 0.0), stroke)
                    except (TypeError, ValueError):
                        gripper[key] = stroke
                storage_cfg = config.get("storage", {})
                if isinstance(storage_cfg, dict) and "recordStartGripperMm" in storage_cfg:
                    try:
                        start_mm = float(storage_cfg["recordStartGripperMm"])
                        if start_mm > stroke or _float_close(start_mm, 26.0):
                            storage_cfg["recordStartGripperMm"] = stroke
                    except (TypeError, ValueError):
                        storage_cfg["recordStartGripperMm"] = stroke
        return config

    def _uses_legacy_motion_profile(self, profile: object) -> bool:
        if not isinstance(profile, dict):
            return False
        translation = profile.get("translation")
        rotation = profile.get("rotation")
        if not isinstance(translation, dict) or not isinstance(rotation, dict):
            return False
        try:
            return (
                float(translation.get("startSpeed", 0.0)) == 100.0
                and float(translation.get("maxSpeed", 0.0)) == 1000.0
                and float(rotation.get("startSpeed", 0.0)) == 0.3
                and float(rotation.get("maxSpeed", 0.0)) == 3.0
                and float(rotation.get("accTimeSec", 0.0)) == 0.02
                and float(rotation.get("decTimeSec", 0.0)) == 0.02
            )
        except (TypeError, ValueError):
            return False

    def _uses_pre_icf_rotation_profile(self, profile: object) -> bool:
        if not isinstance(profile, dict):
            return False
        rotation = profile.get("rotation")
        if not isinstance(rotation, dict):
            return False
        try:
            return (
                float(rotation.get("startSpeed", 0.0)) == 0.25
                and float(rotation.get("maxSpeed", 0.0)) == 3.0
            )
        except (TypeError, ValueError):
            return False
