# 阅读导航 04｜后端业务与采集
# 职责：执行手动运动、原点、使能与安全命令；在调用 HAL 前检查配置与录制状态。
# 先看：axis_enabled_feedback_unreadable → normalize_motion_axis_enabled → CommandService。
# 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。

"""Validate operator commands before they reach HAL or simulated telemetry.

Command handlers are the backend safety boundary for manual jog, work-origin,
gripper, and emergency-stop operations. The comments below emphasize checks
that protect real hardware or keep frontend state aligned with command effects.
"""

from __future__ import annotations

import asyncio
import math
import os
import time
from collections.abc import Callable
from copy import deepcopy
from typing import Any, cast

from backend.core.config import SettingsService, reanchor_motion_soft_limits_to_current_origin
from backend.core.force_config import hkvl_tare_sample_count
from backend.core.gripper_force import effective_grip_torque
from backend.core.jodell_modbus import GOBJ_MOVING
from backend.core.pgea_modbus import GripState
from backend.core.gripper_protection import (
    icf_target_min_gap_mm,
    icf_target_protection_enabled,
    protected_gripper_target_mm,
)
from backend.core.logging import LogService, now_ms, stable_config_hash
from backend.core.motion_limits import (
    WorkOriginMissing,
    effective_limits_ui,
    manual_axis_limits_ui,
    side_origin_ui,
    side_positions_ui,
    target_allowed_with_recovery,
)
from backend.core.schemas import GripperCommandRequest, ManualAxisMoveRequest, SettingsCommandRequest
from backend.core.motion_safety import MotionSafetyGate, motion_operation
from backend.core.units import motion_pulse_per_unit, pulse_to_ui
from backend.core.work_origin import PreviousOriginInstance, axis_instance_ids, offset_reference_kinds, require_current_work_origin
from backend.hal_client.client import HalClient
from backend.services.control_watchdog import request_control_session
from backend.services.gripper_backend import (
    NativeGripperAdapter,
    hal_response_message,
    native_teleop_enabled,
)
from backend.services.gripper_router import GripperRouter
from backend.services.hardware_service import HardwareService
from backend.services.telemetry_hub import TelemetryHub

AXIS_ORDER = ["X", "Y", "Z", "Roll", "Pitch", "Yaw"]
AXIS_LABELS = ["X", "Y", "Z", "Roll", "Pitch", "Yaw"]
# 与 LTDMCDriver.cpp 的回工作原点免移动范围一致，避免 HAL 已到位而后端永远拒绝确认。
WORK_ORIGIN_SETTLED_PULSE_TOLERANCE = 100.0
# 会让夹爪手指移动的命令；stop/disable/clear_error 不计入。PGEA 的 enable 不再移动手指。
GRIPPER_MOTION_COMMANDS = {"open", "close", "home", "target", "enable", "initialize"}
MANUAL_AXIS_STEP_LIMIT_PULSE = 100000.0
MANUAL_TRANSLATION_STEP_LIMIT_UM = 5000.0
MANUAL_ROTATION_STEP_LIMIT_DEG = 2.0
MANUAL_COARSE_ROTATION_STEP_LIMIT_DEG = 10.0
MANUAL_AXIS_CHUNK_WAIT_POLL_SEC = 0.02
MANUAL_AXIS_CHUNK_WAIT_MIN_TIMEOUT_SEC = 3.0
MANUAL_AXIS_CHUNK_WAIT_TIMEOUT_MARGIN_SEC = 1.0
ORIGIN_DRIFT_TRANSLATION_CONFIRM_UM = 5000.0
ORIGIN_DRIFT_ROTATION_CONFIRM_DEG = 1.0
ORIGIN_MUTATION_LOCKED_MESSAGE = "motion work origin cannot be changed while recording session is active"
UNREADABLE_SEVON_FEEDBACK_AXES: set[tuple[str, str]] = {("right", axis) for axis in AXIS_ORDER}
MANUAL_AXIS_DIRECTION_SIGN: dict[str, list[int]] = {
    "left": [1, -1, 1, 1, 1, 1],
    "right": [-1, -1, -1, 1, 1, 1],
}


def axis_enabled_feedback_unreadable(side: str, axis: str) -> bool:
    return (side, axis) in UNREADABLE_SEVON_FEEDBACK_AXES


def sample_after(stamp: object, boundary: int, now: int) -> bool:
    return (isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and math.isfinite(stamp)
            and boundary < stamp <= now + 100)


def _gripper_stopped(detail: object, boundary: int, now: int) -> bool | None:
    """缺少新鲜状态返回 None；明确移动返回 False。"""
    if not isinstance(detail, dict) or not sample_after(detail.get("positionSampleTs"), boundary, now):
        return None
    sample = detail.get("sample")
    if not isinstance(sample, dict) or detail.get("positionOk") is False:
        return None
    if sample.get("protocol") == "pgea" or sample.get("transport") == "pgea_serial":
        if detail.get("positionOk") is not True or sample.get("statusValid") is not True or sample.get("fault", 0):
            return None
        gobj = sample.get("gOBJ")
        if type(gobj) is not int:
            return None
        return gobj != int(GripState.MOVING)
    gobj = sample.get("gOBJ")
    if type(gobj) is not int or gobj not in range(4):
        return None
    if sample.get("transport") == "dll":
        if (detail.get("positionOk") is not True or sample.get("positionValid") is not True
                or not sample_after(sample.get("dllStatusReadStartedTs"), boundary, now)):
            return None
        return gobj != GOBJ_MOVING
    gto = sample.get("gGTO")
    if sample.get("statusValid") is not True or type(gto) is not int or gto not in (0, 1) or sample.get("fault", 0):
        return None
    return not (gto == 1 and gobj == GOBJ_MOVING)


def normalize_motion_axis_enabled(side: str, values: list[Any]) -> list[bool | None]:
    normalized: list[bool | None] = [bool(value) for value in values[:6]]
    for axis_index, axis in enumerate(AXIS_ORDER[: len(normalized)]):
        if axis_enabled_feedback_unreadable(side, axis) and normalized[axis_index] is not True:
            normalized[axis_index] = None
    return normalized


class OriginContinuityConfirmationRequired(RuntimeError):
    def __init__(self, message: str, confirmation: str):
        super().__init__(message)
        self.confirmation = confirmation


class CommandService:
    """Dispatch UI commands through policy checks, telemetry updates, and HAL."""

    def __init__(
        self,
        settings: SettingsService,
        telemetry: TelemetryHub,
        hal: HalClient,
        logs: LogService,
        hardware: HardwareService | None = None,
        origin_mutation_locked: Callable[[], bool] | None = None,
        teleop: Any | None = None,
        pico_teleop: Any | None = None,
        gripper_router: Any | None = None,
        safety: MotionSafetyGate | None = None,
    ) -> None:
        self.settings = settings
        self.telemetry = telemetry
        self.hal = hal
        self.safety = safety if safety is not None else MotionSafetyGate()
        self.logs = logs
        self.hardware = hardware
        self.teleop = teleop
        self.pico_teleop = pico_teleop
        self.gripper_router = gripper_router
        if self.gripper_router is None:
            self.gripper_router = GripperRouter(native=NativeGripperAdapter(hal, teleop))
        self._origin_mutation_locked = origin_mutation_locked or (lambda: False)
        # 夹爪运动不在 12 轴 moving 标志内；断线判定需要在途命令数，以及按侧尚未确认停止的运动命令时刻。
        self._gripper_motion_inflight = 0
        self._gripper_unconfirmed_since_ms: dict[str, int] = {}

    def gripper_motion_inflight(self) -> bool:
        return self._gripper_motion_inflight > 0

    def note_gripper_motion(self, side: str) -> None:
        """手动命令与回放目标共用：记下该侧最近一次运动命令，待其后的停止反馈确认。"""
        self._gripper_unconfirmed_since_ms[side] = now_ms()

    def unconfirmed_gripper_sides(self) -> dict[str, int]:
        """下发过开合/到位命令、尚未收到其后停止反馈的硬件侧及命令时刻；反馈缺失时一直保留。"""
        return dict(self._gripper_unconfirmed_since_ms)

    def confirm_gripper_stopped(self, side: str, sample_ts: float) -> None:
        """只有晚于最近一次运动命令的有效停止样本才能清除待确认状态。"""
        since = self._gripper_unconfirmed_since_ms.get(side)
        if since is not None and sample_ts > since:
            self._gripper_unconfirmed_since_ms.pop(side, None)

    async def wait_for_grippers_stopped(self, requested_at: int, deadline: float) -> bool:
        while self._gripper_unconfirmed_since_ms:
            if self.gripper_motion_inflight() or time.monotonic() >= deadline:
                return False
            try:
                config = await self._get_config_async()
                if self.gripper_router is not None and hasattr(self.gripper_router, "is_pgea") and self.gripper_router.is_pgea(config):
                    router_status = await self.gripper_router.status(config)
                    status = {"grippers": router_status.get("sides", {})} if isinstance(router_status, dict) else {}
                else:
                    status = (await self.hal.command("teleop.native.status", {})).get("response", {})
            except (RuntimeError, TimeoutError):
                status = {}
            if time.monotonic() >= deadline or self.gripper_motion_inflight():
                return False
            grippers = status.get("grippers") if isinstance(status, dict) else None
            for side, since in self.unconfirmed_gripper_sides().items():
                detail = grippers.get(side) if isinstance(grippers, dict) else None
                stopped = _gripper_stopped(detail, max(requested_at, since), now_ms())
                if stopped is False:
                    return False
                if stopped:
                    self.confirm_gripper_stopped(side, detail["positionSampleTs"])
            if self._gripper_unconfirmed_since_ms:
                await asyncio.sleep(.02)
        return True

    def set_origin_mutation_lock_checker(self, checker: Callable[[], bool]) -> None:
        self._origin_mutation_locked = checker

    async def _get_config_async(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.settings.get_config)

    async def _save_config_async(self, config: dict[str, Any], *, emit_log: bool = False,
                                 home_reference_update: bool = False, work_origin_update: bool = False) -> dict[str, Any]:
        options = {"home_reference_update": True} if home_reference_update else {}
        if work_origin_update:
            options["work_origin_update"] = True
        return await asyncio.to_thread(self.settings.save_config, config, emit_log=emit_log, **options)

    def _ensure_origin_mutation_allowed(self) -> None:
        if self._origin_mutation_locked():
            raise RuntimeError(ORIGIN_MUTATION_LOCKED_MESSAGE)

    async def _ensure_motion_return_allowed(self) -> dict[str, Any]:
        if bool(getattr(self.telemetry, "estop_active", False)):
            raise RuntimeError("emergency stop active; acknowledge safety before returning to work origin")
        state = await self.hal.motion_state()
        if bool(state.get("estop_active", False)):
            raise RuntimeError("emergency stop active; acknowledge safety before returning to work origin")
        return state

    def require_stationary_motion(self, state: dict[str, Any]) -> None:
        moving = state.get("moving")
        stamp = state.get("timestamp_ms")
        if not isinstance(stamp, (int, float)) or not math.isfinite(stamp) or not -100 <= now_ms() - stamp <= 500:
            raise RuntimeError("stationary motion feedback is stale or unavailable")
        if not isinstance(moving, list) or len(moving) != 12 or any(value is not False for value in moving):
            raise RuntimeError("operation requires confirmed stationary axes")

    async def _confirm_work_origin(self, targets: dict[str, list[float]], requested_at: int, token,
                                   enabled_axes: list[bool] | None = None) -> None:
        """回原点应答后再等待新鲜的静止、到位反馈；未确认不能投影成功。"""
        deadline = time.monotonic() + 2.0
        while True:
            self.safety.check(token)
            try:
                state = await self.hal.motion_state()
            except RuntimeError as exc:
                # 遥测并发读取可能短暂占满通道；仅重试读取，保留原期限与到位检查。
                busy = str(exc) == "dds-motion-state channel is busy; request was not queued"
                if not busy and str(exc) != "DDS motion controller sample timestamp is stale or unavailable":
                    raise
                self.safety.check(token)
                if time.monotonic() >= deadline:
                    reason = str(exc) if busy else "fresh stationary position feedback required"
                    raise RuntimeError(f"work origin result unconfirmed: {reason}") from exc
                await asyncio.sleep(0.05)
                continue
            self.safety.check(token)
            pulses = self._motion_state_pulses(state)
            moving = state.get("moving")
            stamp = state.get("timestamp_ms")
            fresh = (isinstance(stamp, (float, int))
                     and math.isfinite(stamp) and requested_at <= stamp <= now_ms() + 100
                     and now_ms() - stamp <= 500)
            confirmed = fresh and not state.get("estop_active", False) and isinstance(moving, list) and len(moving) == 12
            for side, target in targets.items():
                offset = 0 if side == "left" else 6
                confirmed = confirmed and all(moving[offset + axis] is False and abs(pulses[offset + axis] - target[axis]) <= WORK_ORIGIN_SETTLED_PULSE_TOLERANCE for axis in range(6) if enabled_axes is None or enabled_axes[axis])
            if confirmed:
                return
            if time.monotonic() >= deadline:
                raise RuntimeError("work origin result unconfirmed: fresh stationary position feedback required")
            await asyncio.sleep(0.05)

    async def _stop_manual_teleop_connect_before_motion_return(self) -> None:
        teleop = getattr(self, "teleop", None)
        if teleop is None:
            return
        status_fn = getattr(teleop, "status", None)
        stop_fn = getattr(teleop, "stop", None)
        if not callable(status_fn) or not callable(stop_fn):
            return
        status = await asyncio.to_thread(status_fn)
        sources = status.get("sources") if isinstance(status, dict) else None
        if not isinstance(sources, list) or "teleop-connect" not in sources:
            return
        await stop_fn("teleop-connect", restart_remaining=False)
        self.logs.info("[HAL]", "teleop-connect stopped before return-to-work-origin")

    async def _stop_native_teleop_after_origin_change(self) -> None:
        teleop = getattr(self, "teleop", None)
        if teleop is None:
            return
        status_fn = getattr(teleop, "status", None)
        stop_fn = getattr(teleop, "stop", None)
        if not callable(status_fn) or not callable(stop_fn):
            return
        status = await asyncio.to_thread(status_fn)
        if not isinstance(status, dict):
            return
        raw_sources = status.get("sources")
        sources = [str(source) for source in raw_sources] if isinstance(raw_sources, list) else []
        if not sources and not (bool(status.get("running")) or bool(status.get("armed"))):
            return
        for source in sources or ["teleop-connect"]:
            await stop_fn(source, restart_remaining=False)
        self.logs.info("[HAL]", "native teleop stopped after work origin change")

    async def generic_command(self, request: SettingsCommandRequest) -> dict[str, object]:
        self.logs.append(request.channel, request.level, request.msg)
        return {"accepted": True, "mode": "backend"}

    async def reconnect_hal(self) -> dict[str, object]:
        result = await self.hal.command("hal.reconnect")
        self.logs.info("[HAL]", "HAL reconnect requested")
        return result

    async def emergency_stop(self) -> dict[str, object]:
        self.safety.interrupt(emergency=True)
        # 同步通知 PICO-4 遥操作立即锁存急停并释放离合（零 await 延迟，不抢占硬件急停 DDS 首包）。
        if self.pico_teleop is not None:
            try:
                self.pico_teleop.set_estop_latched(True)
            except Exception as exc:
                self.logs.error("[SAFETY]", f"PICO teleop emergency stop latch failed: {exc}")
        # 同步通知 PGEA 夹爪循环进入急停保护性保持（运动中规划停止、夹持中最小力原地保持）。
        pgea_service = getattr(self.gripper_router, "pgea_service", None)
        if pgea_service is not None:
            try:
                pgea_service.set_estop_latched(True)
            except Exception as exc:
                self.logs.error("[SAFETY]", f"PGEA emergency stop latch failed: {exc}")
        # 先更新本地遥测状态，再请求 HAL 急停，让 UI 能立即进入安全态。
        try:
            self.telemetry.emergency_stop()
        except Exception as exc:
            # 显示状态更新异常不能阻断真正的硬件急停。
            self.logs.error("[SAFETY]", f"local emergency stop projection failed: {exc}")
        result = await self.hal.command("motion.emergency_stop")
        if self.pico_teleop is not None and self.pico_teleop.control_active():
            try:
                await self.pico_teleop.stop(force=True)
            except Exception as exc:
                self.logs.error("[SAFETY]", f"PICO teleop stop after estop failed: {exc}")
        self.logs.error("[SAFETY]", "hardware emergency stop requested")
        return result

    @motion_operation()
    async def home_all(self) -> dict[str, object]:
        safety_token = self.safety.capture()
        self.safety.check(safety_token)
        motion_state = await self._ensure_motion_return_allowed()
        config = await self._get_config_async()
        op_id = self.logs.new_op_id("work_origin")
        self.logs.event(
            "[HAL]",
            "INFO",
            "work_origin_op",
            component="MOTION",
            op_id=op_id,
            action="home_all",
            phase="start",
        )
        origin = self._normalized_motion_origin(config)
        if not bool(origin["valid"]):
            raise RuntimeError("motion work origin is not captured")
        left_pulse = cast(list[float], origin["leftPulse"])
        right_pulse = cast(list[float], origin["rightPulse"])
        left_enabled_axes = self._home_enabled_axes("left", config)
        right_enabled_axes = self._home_enabled_axes("right", config)
        instance_id = await require_current_work_origin(config, self.hal, ("left", "right"))
        await self._stop_manual_teleop_connect_before_motion_return()
        self._validate_work_origin_target(config, "left", left_enabled_axes)
        self._validate_work_origin_target(config, "right", right_enabled_axes)
        self._validate_motion_axes_enabled_for_work_origin(motion_state, "left", left_enabled_axes)
        self._validate_motion_axes_enabled_for_work_origin(motion_state, "right", right_enabled_axes)
        current_pulses = self._motion_state_pulses(motion_state)
        self._log_work_origin_moves(
            config,
            op_id,
            "home_all",
            "planned",
            "left",
            left_pulse,
            left_enabled_axes,
            current_pulses=current_pulses[:6],
        )
        self._log_work_origin_moves(
            config,
            op_id,
            "home_all",
            "planned",
            "right",
            right_pulse,
            right_enabled_axes,
            current_pulses=current_pulses[6:12],
        )
        self.safety.check(safety_token)
        requested_at = now_ms()
        result = await self.hal.command(
            "motion.home_all",
            {
                "leftPulse": left_pulse,
                "rightPulse": right_pulse,
                "leftEnabledAxes": left_enabled_axes,
                "rightEnabledAxes": right_enabled_axes,
                "expectedInstanceId": instance_id,
            },
        )
        await self._confirm_work_origin({"left": left_pulse, "right": right_pulse}, requested_at, safety_token)
        self.telemetry.home_all()
        self._log_work_origin_moves(config, op_id, "home_all", "complete", "left", left_pulse, left_enabled_axes)
        self._log_work_origin_moves(config, op_id, "home_all", "complete", "right", right_pulse, right_enabled_axes)
        self.logs.event(
            "[HAL]",
            "INFO",
            "work_origin_op",
            component="MOTION",
            op_id=op_id,
            action="home_all",
            phase="complete",
            summary="accepted",
        )
        return result

    @motion_operation("side")
    async def return_motion_origin_side(self, side: str, axes: list[str] | None = None,
                                        *, confirm_unchanged_counts: str | None = None) -> dict[str, object]:
        safety_token = self.safety.capture(side)
        self.safety.check(safety_token)
        self._validate_side(side)
        motion_state = await self._ensure_motion_return_allowed()
        config = await self._get_config_async()
        op_id = self.logs.new_op_id("work_origin")
        self.logs.event(
            "[HAL]",
            "INFO",
            "work_origin_op",
            component="MOTION",
            op_id=op_id,
            action="home_origin_side",
            phase="start",
            side=side,
        )
        origin = self._normalized_motion_origin(config)
        valid_key = "leftValid" if side == "left" else "rightValid"
        pulse_key = "leftPulse" if side == "left" else "rightPulse"
        if not bool(origin[valid_key]):
            raise RuntimeError(f"{side} motion work origin is not captured")
        pulse = cast(list[float], origin[pulse_key])
        if axes is not None and (not axes or len(set(axes)) != len(axes) or any(axis not in AXIS_ORDER for axis in axes)):
            raise RuntimeError("invalid work origin return axes")
        enabled_axes = [axis in axes for axis in AXIS_ORDER] if axes is not None else self._home_enabled_axes(side, config)
        try:
            instance_id = await require_current_work_origin(config, self.hal, (side,), enabled_axes)
        except PreviousOriginInstance as exc:
            self._ensure_origin_mutation_allowed()
            self.require_stationary_motion(motion_state)
            confirmation = stable_config_hash([exc.current, side, enabled_axes, config["motion"],
                                               safety_token.generation, request_control_session.get()])
            if confirm_unchanged_counts is None:
                raise OriginContinuityConfirmationRequired(str(exc), confirmation) from exc
            if confirm_unchanged_counts != confirmation:
                raise RuntimeError("确认期间控制器、坐标或安全状态已变化，请重新点击回工作原点") from exc
            instance_id = exc.current
            original_config_hash = stable_config_hash(config)
            # 先只修改内存副本。旧参考未确认或来自另一次计数基准时，不能随工作原点恢复。
            motion = config["motion"]
            ref = motion["homeReference"]
            key = f"{side}AxisInstanceId"
            for i, selected in enumerate(enabled_axes):
                if selected:
                    motion["origin"][key][i] = instance_id
                    if ref[f"{side}AxisConfirmed"][i] and ref[key][i] == exc.previous:
                        ref[key][i] = instance_id
        else:
            if confirm_unchanged_counts is not None:
                raise RuntimeError("原确认已失效，请重新点击回工作原点")
        await self._stop_manual_teleop_connect_before_motion_return()
        self._validate_work_origin_target(config, side, enabled_axes)
        self._validate_motion_axes_enabled_for_work_origin(motion_state, side, enabled_axes)
        current_pulses = self._motion_state_pulses(motion_state)
        side_offset = 0 if side == "left" else 6
        self._log_work_origin_moves(
            config,
            op_id,
            "home_origin_side",
            "planned",
            side,
            pulse,
            enabled_axes,
            current_pulses=current_pulses[side_offset : side_offset + 6],
        )
        self.safety.check(safety_token)
        requested_at = now_ms()
        result = await self.hal.command(
            "motion.home_origin_side",
            {
                "side": side,
                "pulse": pulse,
                "enabledAxes": enabled_axes,
                "expectedInstanceId": instance_id,
            },
        )
        await self._confirm_work_origin({side: pulse}, requested_at, safety_token, enabled_axes)
        if confirm_unchanged_counts is not None:
            await require_current_work_origin(config, self.hal, (side,), enabled_axes)

            def check_before_save() -> None:
                self.safety.check(safety_token)
                self._ensure_origin_mutation_allowed()
                if stable_config_hash(self.settings.get_config()) != original_config_hash:
                    raise RuntimeError("回工作原点期间配置已变化，未保存坐标确认")

            await asyncio.to_thread(self.settings.save_config, config, emit_log=False, before_commit=check_before_save,
                                    home_reference_update=True, work_origin_update=True)
            self.logs.info("[HAL]", f"{side} 已按操作员确认沿用工作原点计数，HAL={instance_id}")
        self.telemetry.home_side(side, enabled_axes)
        self._log_work_origin_moves(config, op_id, "home_origin_side", "complete", side, pulse, enabled_axes)
        self.logs.event(
            "[HAL]",
            "INFO",
            "work_origin_op",
            component="MOTION",
            op_id=op_id,
            action="home_origin_side",
            phase="complete",
            side=side,
            summary="accepted",
        )
        return result

    @motion_operation("side")
    async def enable_motion_side(self, side: str, enabled_axes: list[bool] | None = None) -> dict[str, object]:
        self._validate_side(side)
        safety_token = self.safety.capture(side)
        self.safety.check(safety_token)
        if enabled_axes is None:
            config = await self._get_config_async()
            enabled_axes = self._home_enabled_axes(side, config)
        payload: dict[str, object] = {"side": side}
        payload["enabledAxes"] = list(enabled_axes)
        self.safety.check(safety_token)
        result = await self.hal.command("motion.enable_side", payload)
        await self._refresh_motion_enabled(side)
        side_label = "left" if side == "left" else "right"
        self.logs.info("[HAL]", f"{side_label} motion axes enable requested")
        return result

    async def disable_motion_side(self, side: str) -> dict[str, object]:
        self._validate_side(side)
        self.safety.interrupt(side)
        result = await self.hal.command("motion.disable_side", {"side": side})
        await self._refresh_motion_enabled(side)
        side_label = "left" if side == "left" else "right"
        self.logs.info("[HAL]", f"{side_label} motion axes disable requested")
        return result

    async def stop_motion_side(self, side: str) -> dict[str, object]:
        self._validate_side(side)
        self.safety.interrupt(side)
        result = await self.hal.command("motion.teleop_stop_side", {"side": side})
        side_label = "left" if side == "left" else "right"
        self.logs.warning("[HAL]", f"{side_label} motion stop requested")
        return result

    def _hardware_home_payload(
        self, config: dict[str, Any], side: str, enabled_axes: list[bool], reference_mode: str
    ) -> dict[str, object]:
        if reference_mode not in {"origin", "positive_limit"}:
            raise RuntimeError("invalid hardware reference mode")
        if reference_mode == "positive_limit":
            allowed = {0, 2} if side == "right" else {0, 1}
            invalid = [AXIS_ORDER[index] for index, selected in enumerate(enabled_axes) if selected and index not in allowed]
            if invalid:
                raise RuntimeError(f"{side} positive-limit reference is not configured for {', '.join(invalid)}")
        motion = config.get("motion", {}) if isinstance(config.get("motion"), dict) else {}
        root = motion.get("hardwareHome", {}) if isinstance(motion.get("hardwareHome"), dict) else {}
        side_cfg = root.get(side, {}) if isinstance(root.get(side), dict) else {}
        defaults: dict[str, list[float | int]] = {
            "direction": [0] * 6,
            "velocityMode": [1] * 6,
            "mode": [0] * 6,
            "ezCount": [1] * 6,
            "logic": [1] * 6,
            "lowVelocityUi": [300.0, 300.0, 300.0, 0.5, 0.5, 0.5],
            "highVelocityUi": [1000.0, 1000.0, 1000.0, 2.0, 2.0, 2.0],
            "accTimeSec": [0.2] * 6,
            "decTimeSec": [0.2] * 6,
            "maxSearchUi": [55000.0, 82500.0, 82500.0, 90.0, 90.0, 90.0],
        }
        values: dict[str, list[float | int]] = {}
        for key, fallback in defaults.items():
            raw = side_cfg.get(key)
            if not isinstance(raw, list) or len(raw) != 6:
                raw = fallback
            parsed: list[float | int] = []
            for value in raw:
                if isinstance(fallback[0], int):
                    if type(value) not in {int, float} or not math.isfinite(float(value)) or float(value).is_integer() is False:
                        raise RuntimeError(f"invalid motion.hardwareHome.{side}.{key}")
                    parsed.append(int(value))
                else:
                    if not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                        raise RuntimeError(f"invalid motion.hardwareHome.{side}.{key}")
                    parsed.append(float(value))
            values[key] = parsed
        for index in range(6):
            if values["direction"][index] not in (0, 1) or values["velocityMode"][index] not in (0, 1) or values["logic"][index] not in (0, 1):
                raise RuntimeError(f"invalid binary hardware HOME parameter for {side} {AXIS_ORDER[index]}")
            if not 0 <= int(values["mode"][index]) <= 16 or not 0 <= int(values["ezCount"][index]) <= 1000:
                raise RuntimeError(f"invalid hardware HOME mode/EZ count for {side} {AXIS_ORDER[index]}")
            low = float(values["lowVelocityUi"][index]); high = float(values["highVelocityUi"][index])
            acc = float(values["accTimeSec"][index]); dec = float(values["decTimeSec"][index]); search = float(values["maxSearchUi"][index])
            if low <= 0 or high <= 0 or low > high or acc <= 0 or dec <= 0 or search <= 0:
                raise RuntimeError(f"hardware HOME velocity/ramp/search must be positive and ordered for {side} {AXIS_ORDER[index]}")
        limit_parameters: dict[str, float] = {}
        if side == "left" and reference_mode == "positive_limit":
            for key, default, maximum in (
                ("positiveLimitFastVelocityUi", 4000.0, 4000.0),
                ("positiveLimitBackoffUi", 2000.0, 5000.0),
                ("positiveLimitTimeoutSec", 60.0, 60.0),
            ):
                value = side_cfg.get(key, default)
                if type(value) not in (int, float) or not math.isfinite(float(value)) or not 0 < value <= maximum:
                    raise RuntimeError(f"motion.hardwareHome.left.{key} must be finite and in (0, {maximum}]")
                limit_parameters[key] = float(value)
            for index, selected in enumerate(enabled_axes):
                if selected and float(values["maxSearchUi"][index]) < limit_parameters["positiveLimitBackoffUi"] + 1000:
                    raise RuntimeError("positiveLimit final search exceeds configured travel budget")
        return {
            "side": side,
            "enabledAxes": enabled_axes,
            "referenceMode": reference_mode,
            **limit_parameters,
            "homeDirection": values["direction"],
            "homeVelocityMode": values["velocityMode"],
            "homeMode": values["mode"],
            "homeEzCount": values["ezCount"],
            "homeLogic": values["logic"],
            "homeLowVelocityUi": values["lowVelocityUi"],
            "homeHighVelocityUi": values["highVelocityUi"],
            "homeAccTimeSec": values["accTimeSec"],
            "homeDecTimeSec": values["decTimeSec"],
            "homeMaxSearchUi": values["maxSearchUi"],
        }

    async def _current_reference_instance_id(self, config: dict[str, Any]) -> str:
        if not self._real_hardware_mode(config):
            return "test-hal-instance"
        health = await self.hal.health()
        if not health.connected or not health.ltdmc_ok or not health.instance_id:
            raise RuntimeError("HAL instance identity is unavailable; hardware reference cannot be trusted")
        return health.instance_id

    @motion_operation("side")
    async def return_hardware_reference_side(self, side: str, axes: list[str]) -> dict[str, object]:
        self._validate_side(side)
        token = self.safety.capture(side)
        self.safety.check(token)
        self._ensure_origin_mutation_allowed()
        config = await self._get_config_async()
        reference = self._normalized_home_reference(config)
        if not axes or len(set(axes)) != len(axes) or any(axis not in AXIS_ORDER for axis in axes):
            raise RuntimeError("invalid hardware reference return axes")
        enabled_axes = [axis in axes for axis in AXIS_ORDER]
        confirmed = cast(list[bool], reference[f"{side}AxisConfirmed"])
        missing = [axis for index, axis in enumerate(AXIS_ORDER) if enabled_axes[index] and not confirmed[index]]
        if missing:
            raise RuntimeError(f"{side} hardware reference unconfirmed for {', '.join(missing)}; entire return refused")
        instance_id = await self._current_reference_instance_id(config)
        instance_ids = cast(list[str], reference[f"{side}AxisInstanceId"])
        stale = [axis for index, axis in enumerate(AXIS_ORDER)
                 if enabled_axes[index] and instance_ids[index] != instance_id]
        if stale:
            raise RuntimeError(
                f"{side} hardware reference belongs to another HAL/controller instance for {', '.join(stale)}; re-home required"
            )
        target = cast(list[float], reference[f"{side}Pulse"])
        await self._stop_manual_teleop_connect_before_motion_return()
        self.safety.check(token)
        state = await self._ensure_motion_return_allowed()
        self.require_stationary_motion(state)
        self._validate_motion_axes_enabled_for_work_origin(state, side, enabled_axes)
        current = self._motion_state_pulses(state)
        offset = 0 if side == "left" else 6
        coefficients = motion_pulse_per_unit(config)
        limits = effective_limits_ui(config, side)
        for index, pulse in enumerate(target):
            if not enabled_axes[index]:
                continue
            target_ui = pulse_to_ui(pulse, offset + index, coefficients[offset + index])
            limit = limits[index]
            if not all(math.isfinite(v) for v in (target_ui, limit.min, limit.max)) or not limit.min <= target_ui <= limit.max:
                raise RuntimeError(f"{side} {AXIS_ORDER[index]} hardware reference exceeds soft limit")
            delta_ui = pulse_to_ui(pulse - current[offset + index], offset + index, coefficients[offset + index])
            # 不对旋转角取模；疑似跨圈/失效计数基准时整次拒绝，其他轴也不能先动。
            if index >= 3 and abs(delta_ui) > 180.0:
                raise RuntimeError(f"{side} {AXIS_ORDER[index]} hardware reference return exceeds 180 degrees; verify calibration")
        self.safety.check(token)
        requested_at = now_ms()
        result = await self.hal.command("motion.return_home_reference", {
            "side": side, "pulse": target, "enabledAxes": enabled_axes, "expectedInstanceId": instance_id,
        })
        if self._real_hardware_mode(config) and result.get("response", {}).get("referenceReturnCompleted") is not True:
            raise RuntimeError("HAL did not confirm hardware reference return completion; deploy matching HAL binaries")
        await self._confirm_work_origin({side: target}, requested_at, token, enabled_axes)
        if await self._current_reference_instance_id(config) != instance_id:
            raise RuntimeError("HAL/controller instance changed during hardware reference return; completion is untrusted")
        self.logs.info("[HAL]", f"{side} returned to saved hardware reference; calibration unchanged")
        return result

    @motion_operation("side")
    async def home_motion_side(
        self, side: str, axes: list[str] | None = None, *, reference_mode: str = "origin"
    ) -> dict[str, object]:
        self._validate_side(side)
        if reference_mode == "origin" and side == "left" and (axes is None or any(axis in {"X", "Y"} for axis in axes)):
            raise RuntimeError("执行臂 X、Y 未安装原点开关，不能机械寻零；请使用正限位建参考，并单独选择有原点开关的轴")
        safety_token = self.safety.capture(side)
        self.safety.check(safety_token)
        self._ensure_origin_mutation_allowed()
        await self._stop_manual_teleop_connect_before_motion_return()
        config = await self._get_config_async()
        if axes is not None and (not axes or len(set(axes)) != len(axes) or any(axis not in AXIS_ORDER for axis in axes)):
            raise RuntimeError("invalid hardware home axes")
        enabled_axes = [axis in axes for axis in AXIS_ORDER] if axes is not None else self._home_enabled_axes(side, config)
        home_reference = self._normalized_home_reference(config)
        pulse_key = f"{side}Pulse"
        instance_id = await self._current_reference_instance_id(config)
        # 开始前持久化撤销所选轴的确认；失败、急停、断连不能保留旧成功标记。
        origin = self._normalized_motion_origin(config)
        if reference_mode == "origin":
            for index, selected in enumerate(enabled_axes):
                if selected:
                    origin[f"{side}AxisInstanceId"][index] = ""
        config["motion"]["origin"] = origin
        confirmed = cast(list[bool], home_reference[f"{side}AxisConfirmed"])
        limit_key = f"{side}AxisLimitReference"
        for index, selected in enumerate(enabled_axes):
            if selected:
                confirmed[index] = False
                home_reference[f"{side}AxisInstanceId"][index] = ""
                if limit_key in home_reference:
                    home_reference[limit_key][index] = False
        config["motion"]["homeReference"] = home_reference
        await self._save_config_async(config, emit_log=False, home_reference_update=True, work_origin_update=True)
        self.safety.check(safety_token)
        result = await self.hal.command(
            "motion.home_side",
            self._hardware_home_payload(config, side, enabled_axes, reference_mode),
        )
        if self._real_hardware_mode(config) and result.get("response", {}).get("homeCompleted") is not True:
            raise RuntimeError("HAL did not confirm hardware home completion; deploy matching HAL binaries")
        if await self._current_reference_instance_id(config) != instance_id:
            raise RuntimeError("HAL/controller instance changed during hardware home; reference not saved")
        limit_reference_axes = result.get("response", {}).get("limitReferenceAxes", [False] * 6)
        if (
            not isinstance(limit_reference_axes, list) or len(limit_reference_axes) != 6
            or any(type(value) is not bool for value in limit_reference_axes)
            or any(value and (index not in ((0, 2) if side == "right" else (0, 1)) or not enabled_axes[index])
                   for index, value in enumerate(limit_reference_axes))
        ):
            raise RuntimeError("invalid HAL limit reference axes; reference not saved")
        if reference_mode == "origin" and any(limit_reference_axes):
            raise RuntimeError("strict hardware home returned a limit reference; reference not saved")
        if reference_mode == "positive_limit" and any(
            enabled_axes[index] != limit_reference_axes[index] for index in range(6)
        ):
            raise RuntimeError("positive-limit reference did not confirm every selected axis; reference not saved")
        completed_at = now_ms()
        deadline = time.monotonic() + 2.0
        while True:
            self.safety.check(safety_token)
            try:
                state = await self.hal.motion_state()
            except RuntimeError as exc:
                # 命令快照没有控制卡采样时间；在原期限内等待新的实测反馈。
                if str(exc) != "DDS motion controller sample timestamp is stale or unavailable":
                    raise
                self.safety.check(safety_token)
                if time.monotonic() >= deadline:
                    raise RuntimeError("fresh stationary feedback missing after hardware home completion") from exc
                await asyncio.sleep(0.02)
                continue
            self.safety.check(safety_token)
            if state.get("estop_active"):
                raise RuntimeError("emergency stop interrupted hardware home")
            stamp = state.get("timestamp_ms", 0)
            moving = state.get("moving")
            offset = 0 if side == "left" else 6
            if not self._real_hardware_mode(config) or (
                isinstance(stamp, (int, float)) and completed_at <= stamp <= now_ms() + 100 and now_ms() - stamp <= 500
                and isinstance(moving, list) and len(moving) == 12
                and all(moving[offset + index] is False for index, selected in enumerate(enabled_axes) if selected)
            ):
                break
            if time.monotonic() >= deadline:
                raise RuntimeError("fresh stationary feedback missing after hardware home completion")
            await asyncio.sleep(0.02)
        if await self._current_reference_instance_id(config) != instance_id:
            raise RuntimeError("HAL/controller instance changed before hardware reference commit; reference not saved")
        pulses = self._motion_state_pulses(state)
        origin = self._normalized_motion_origin(config)
        previous_origin_pulse = list(origin[pulse_key])
        work_origin_offset = self._normalized_work_origin_offset(config)
        updated_at = now_ms()
        # 部分回零不能用未参与轴的当前位置覆盖它们原有的参考点。
        offset = 0 if side == "left" else 6
        for index, selected in enumerate(enabled_axes):
            if not selected:
                pulses[offset + index] = home_reference[pulse_key][index]
        self._set_home_reference_side(home_reference, side, pulses, updated_at, enabled_axes, instance_id)
        limit_sources = list(home_reference.get(limit_key, [False] * 6))
        for index, selected in enumerate(enabled_axes):
            if selected:
                limit_sources[index] = limit_reference_axes[index]
        home_reference[limit_key] = limit_sources
        valid_key = "leftValid" if side == "left" else "rightValid"
        origin_ids = origin[f"{side}AxisInstanceId"]
        kinds = work_origin_offset[f"{side}AxisReferenceKind"]
        for index, selected in enumerate(enabled_axes):
            if not selected:
                continue
            kind = "positive_limit" if limit_reference_axes[index] else "origin"
            if kind == "positive_limit" and origin_ids[index] == instance_id:
                # 同一计数基准内重复测量时保持工作位置，记录新的参考距离。
                work_origin_offset[f"{side}PulseDelta"][index] = previous_origin_pulse[index] - home_reference[pulse_key][index]
                kinds[index] = kind
                work_origin_offset[valid_key] = True
                work_origin_offset["updatedAt"] = updated_at
            elif work_origin_offset[valid_key] and kinds[index] == kind:
                # 重启后使用已标定的物理参考距离，不能以旧绝对计数反算新距离。
                origin[pulse_key][index] = home_reference[pulse_key][index] + work_origin_offset[f"{side}PulseDelta"][index]
                origin_ids[index] = instance_id
                origin[valid_key] = True
                origin["updatedAt"] = updated_at
            else:
                origin_ids[index] = ""
        origin["valid"] = bool(origin["leftValid"] and origin["rightValid"])
        work_origin_offset["valid"] = bool(work_origin_offset["leftValid"] and work_origin_offset["rightValid"])
        config["motion"]["origin"] = origin
        config["motion"]["homeReference"] = home_reference
        config["motion"]["workOriginOffset"] = work_origin_offset
        reanchor_motion_soft_limits_to_current_origin(config, side)
        work_origin_invalidated = False
        if bool(origin.get(valid_key)):
            try:
                self._validate_work_origin_target(config, side, enabled_axes)
            except RuntimeError as exc:
                origin[valid_key] = False
                origin["valid"] = bool(origin["leftValid"] and origin["rightValid"])
                work_origin_offset[valid_key] = False
                work_origin_offset["valid"] = bool(
                    work_origin_offset["leftValid"] and work_origin_offset["rightValid"]
                )
                config["motion"]["origin"] = origin
                config["motion"]["workOriginOffset"] = work_origin_offset
                work_origin_invalidated = True
                self.logs.warning(
                    "[HAL]",
                    f"{side} motion work origin invalidated after hardware zero refresh: {exc}",
                )
        self.safety.check(safety_token)
        saved = await self._save_config_async(config, emit_log=False, home_reference_update=True, work_origin_update=True)
        self.telemetry.home_side(side, [selected and not limit_reference_axes[index]
                                       for index, selected in enumerate(enabled_axes)])
        side_label = "left" if side == "left" else "right"
        if reference_mode == "positive_limit":
            limit_names = ", ".join(axis for index, axis in enumerate(AXIS_ORDER) if limit_reference_axes[index])
            self.logs.info("[HAL]", f"{side_label} positive-limit reference saved: {limit_names}; pulse counters unchanged")
        else:
            self.logs.info("[HAL]", f"{side_label} strict ORG hardware home completed")
        return {
            **result,
            "origin": saved["motion"]["origin"],
            "homeReference": saved["motion"]["homeReference"],
            "workOriginOffset": saved["motion"]["workOriginOffset"],
            "workOriginInvalidated": work_origin_invalidated,
        }

    def motion_origin_status(self) -> dict[str, object]:
        config = self.settings.get_config()
        return {
            "origin": self._normalized_motion_origin(config),
            "homeReference": self._normalized_home_reference(config),
            "workOriginOffset": self._normalized_work_origin_offset(config),
            "previousRestore": self.previous_motion_origin_restore_status(config),
        }

    @staticmethod
    def _previous_origin_side_valid(origin: dict[str, object], side: str) -> bool:
        return bool(origin.get(f"previous{side.title()}Valid", origin["previousValid"]))

    def _swap_in_previous_motion_origin(self, config: dict[str, Any], origin: dict[str, object]) -> tuple[str, ...]:
        """按侧把上一个原点换回当前（当前值成为新的上一个），只处理有上一个原点的侧并返回这些侧。"""
        sides = tuple(side for side in ("left", "right") if self._previous_origin_side_valid(origin, side))
        if not bool(origin["previousValid"]) or not sides:
            raise RuntimeError("previous motion work origin is not available")
        current_updated_at = int(cast(Any, origin["updatedAt"]))
        for side in sides:
            title = side.title()
            current_valid = bool(origin[f"{side}Valid"])
            current_pulse = list(cast(list[float], origin[f"{side}Pulse"]))
            current_ids = list(origin[f"{side}AxisInstanceId"])
            origin[f"{side}Pulse"] = list(cast(list[float], origin[f"previous{title}Pulse"]))
            origin[f"{side}AxisInstanceId"] = list(origin[f"previous{title}AxisInstanceId"])
            origin[f"{side}Valid"] = True
            origin[f"previous{title}Pulse"] = current_pulse
            origin[f"previous{title}AxisInstanceId"] = current_ids
            origin[f"previous{title}Valid"] = current_valid
        origin["updatedAt"] = int(cast(Any, origin["previousUpdatedAt"]))
        origin["previousUpdatedAt"] = current_updated_at
        origin["valid"] = bool(origin["leftValid"] and origin["rightValid"])
        origin["previousValid"] = any(self._previous_origin_side_valid(origin, side) for side in ("left", "right"))
        home_reference = self._normalized_home_reference(config)
        work_origin_offset = self._normalized_work_origin_offset(config)
        for side in sides:
            self._set_work_origin_offset_side(
                work_origin_offset,
                home_reference,
                side,
                cast(list[float], origin[f"{side}Pulse"]),
                int(cast(Any, origin["updatedAt"])),
                origin[f"{side}AxisInstanceId"],
            )
        config["motion"]["origin"] = origin
        config["motion"]["homeReference"] = home_reference
        config["motion"]["workOriginOffset"] = work_origin_offset
        reanchor_motion_soft_limits_to_current_origin(config, None if len(sides) == 2 else sides[0])
        for side in sides:
            self._validate_work_origin_target(config, side, self._home_enabled_axes(side, config))
        return sides

    def previous_motion_origin_restore_status(self, config: dict[str, Any]) -> dict[str, object]:
        origin = self._normalized_motion_origin(config)
        if not bool(origin["previousValid"]) or not any(
                self._previous_origin_side_valid(origin, side) for side in ("left", "right")):
            return {
                "available": False,
                "restorable": False,
                "message": "previous motion work origin is not available",
            }
        preview = deepcopy(config)
        try:
            self._swap_in_previous_motion_origin(preview, self._normalized_motion_origin(preview))
        except RuntimeError as exc:
            return {
                "available": True,
                "restorable": False,
                "message": str(exc),
            }
        return {
            "available": True,
            "restorable": True,
            "message": "previous motion work origin is restorable",
        }

    @motion_operation()
    async def capture_motion_origin(self, side: str | None = None) -> dict[str, object]:
        if side is not None:
            self._validate_side(side)
        safety_token = self.safety.capture()
        self.safety.check(safety_token)
        self._ensure_origin_mutation_allowed()
        config = await self._get_config_async()
        instance_id = await self._current_reference_instance_id(config)
        requested_at = now_ms()
        deadline = time.monotonic() + 2.0
        while True:
            self.safety.check(safety_token)
            state = await self.hal.motion_state()
            self.require_stationary_motion(state)
            if state["timestamp_ms"] >= requested_at:
                break
            if time.monotonic() >= deadline:
                raise RuntimeError("fresh controller feedback required before capturing work origin")
            await asyncio.sleep(0.02)
        pulses = self._motion_state_pulses(state)
        origin = self._normalized_motion_origin(config)
        drift = self._motion_origin_capture_drift(config, origin, pulses, side)
        if bool(drift["requiresConfirmation"]):
            # 大漂移不再二次确认：直接覆盖并告警，旧原点保留为“上一个”，可一键恢复。
            label = side or "both"
            self.logs.warning("[HAL]", f"{label} motion work origin overwritten despite large drift; previous origin kept for restore")
        # 每侧独立保存上一个原点：单侧已有原点也能一键撤回；未参与本次记录的侧恢复时保持不变。
        captured_sides = ("left", "right") if side is None else (side,)
        restorable = {active_side: active_side in captured_sides and bool(origin[f"{active_side}Valid"])
                      for active_side in ("left", "right")}
        if any(restorable.values()):
            for active_side, available in restorable.items():
                title = active_side.title()
                origin[f"previous{title}Valid"] = available
                if available:
                    origin[f"previous{title}Pulse"] = list(cast(list[float], origin[f"{active_side}Pulse"]))
                    origin[f"previous{title}AxisInstanceId"] = list(origin[f"{active_side}AxisInstanceId"])
            origin["previousValid"] = True
            origin["previousUpdatedAt"] = int(cast(Any, origin["updatedAt"]))
        home_reference = self._normalized_home_reference(config)
        work_origin_offset = self._normalized_work_origin_offset(config)
        captured_at = now_ms()
        if side in {None, "left"}:
            left_pulse = pulses[:6]
            origin["leftPulse"] = left_pulse
            origin["leftValid"] = True
            origin["leftAxisInstanceId"] = [instance_id] * 6
            self._set_work_origin_offset_side(work_origin_offset, home_reference, "left", left_pulse, captured_at, origin["leftAxisInstanceId"])
        if side in {None, "right"}:
            right_pulse = pulses[6:12]
            origin["rightPulse"] = right_pulse
            origin["rightValid"] = True
            origin["rightAxisInstanceId"] = [instance_id] * 6
            self._set_work_origin_offset_side(work_origin_offset, home_reference, "right", right_pulse, captured_at, origin["rightAxisInstanceId"])
        origin["valid"] = bool(origin["leftValid"] and origin["rightValid"])
        origin["updatedAt"] = captured_at
        config["motion"]["origin"] = origin
        config["motion"]["homeReference"] = home_reference
        config["motion"]["workOriginOffset"] = work_origin_offset
        reanchor_motion_soft_limits_to_current_origin(config, side)
        for active_side in ("left", "right") if side is None else (side,):
            self._validate_work_origin_target(config, active_side, self._home_enabled_axes(active_side, config))
        self.safety.check(safety_token)
        if await self._current_reference_instance_id(config) != instance_id:
            raise RuntimeError("controller instance changed while capturing work origin")
        saved = await self._save_config_async(config, emit_log=False, work_origin_update=True)
        label = side or "both"
        self.logs.info("[HAL]", f"{label} motion work origin recorded")
        await self._stop_native_teleop_after_origin_change()
        return {"origin": saved["motion"]["origin"], "config": saved, "originCaptureDrift": drift}

    @motion_operation()
    async def restore_previous_motion_origin(self) -> dict[str, object]:
        safety_token = self.safety.capture()
        self.safety.check(safety_token)
        self._ensure_origin_mutation_allowed()
        self.require_stationary_motion(await self.hal.motion_state())
        config = await self._get_config_async()
        sides = self._swap_in_previous_motion_origin(config, self._normalized_motion_origin(config))
        self.safety.check(safety_token)
        await require_current_work_origin(config, self.hal, sides)
        saved = await self._save_config_async(config, emit_log=False, work_origin_update=True)
        self.logs.info("[HAL]", "previous motion work origin restored")
        await self._stop_native_teleop_after_origin_change()
        return {"origin": saved["motion"]["origin"], "config": saved}

    @motion_operation()
    async def clear_motion_origin(self, side: str | None = None) -> dict[str, object]:
        if side is not None:
            self._validate_side(side)
        token = self.safety.capture()
        self._ensure_origin_mutation_allowed()
        self.require_stationary_motion(await self.hal.motion_state())
        config = await self._get_config_async()
        origin = self._normalized_motion_origin(config)
        if side in {None, "left"}:
            origin["leftPulse"] = [0.0] * 6
            origin["leftValid"] = False
            origin["leftAxisInstanceId"] = [""] * 6
        if side in {None, "right"}:
            origin["rightPulse"] = [0.0] * 6
            origin["rightValid"] = False
            origin["rightAxisInstanceId"] = [""] * 6
        origin["valid"] = bool(origin["leftValid"] and origin["rightValid"])
        origin["updatedAt"] = now_ms() if origin["leftValid"] or origin["rightValid"] else 0
        config["motion"]["origin"] = origin
        work_origin_offset = self._normalized_work_origin_offset(config)
        if side in {None, "left"}:
            work_origin_offset["leftPulseDelta"] = [0.0] * 6
            work_origin_offset["leftValid"] = False
            work_origin_offset["leftAxisReferenceKind"] = [""] * 6
        if side in {None, "right"}:
            work_origin_offset["rightPulseDelta"] = [0.0] * 6
            work_origin_offset["rightValid"] = False
            work_origin_offset["rightAxisReferenceKind"] = [""] * 6
        work_origin_offset["valid"] = bool(work_origin_offset["leftValid"] and work_origin_offset["rightValid"])
        work_origin_offset["updatedAt"] = origin["updatedAt"]
        config["motion"]["workOriginOffset"] = work_origin_offset
        self.safety.check(token)
        saved = await self._save_config_async(config, emit_log=False, work_origin_update=True)
        label = side or "both"
        self.logs.info("[HAL]", f"{label} motion work origin record cleared")
        return {"origin": saved["motion"]["origin"], "config": saved}

    async def acknowledge_safety(self, *, readiness_check: Callable[[], None] | None = None) -> dict[str, object]:
        # HAL 可自行触发力急停；确认入口也必须取消后端旧流程，并在确认失败时保持锁存。
        self.safety.interrupt(emergency=True)
        safety_token = self.safety.capture()
        if readiness_check is not None:
            readiness_check()
        result = await self.hal.command("motion.acknowledge_estop", {})
        if readiness_check is not None:
            readiness_check()
        self.safety.acknowledge(safety_token)
        pgea_service = getattr(self.gripper_router, "pgea_service", None)
        if pgea_service is not None:
            try:
                pgea_service.set_estop_latched(False)
            except Exception as exc:
                self.logs.error("[SAFETY]", f"PGEA estop release failed: {exc}")
        if self.pico_teleop is not None:
            try:
                self.pico_teleop.set_estop_latched(False)
            except Exception as exc:
                self.logs.error("[SAFETY]", f"PICO teleop estop release failed: {exc}")
        self.telemetry.acknowledge_safety()
        self.logs.info("[SAFETY]", "safety state acknowledged; servos remain disabled")
        return {
            "accepted": True,
            "servoRestored": False,
            "restoredMotionEnable": [],
            "hal": result,
        }

    async def tare_force(
        self, side: str | None = None, *, unloaded_confirmed: bool = False,
        readiness_check: Callable[[], None] | None = None,
    ) -> dict[str, object]:
        token = self.safety.capture()
        config = await self._get_config_async()
        force = config.get("force", {}) if isinstance(config.get("force"), dict) else {}
        source = str(force.get("source", "hkvl_serial")).lower()
        is_hkvl = source == "hkvl_serial"
        if is_hkvl and side is not None:
            raise RuntimeError("HKVL startup self-check requires both sensors; use the all-sensors Tare entry")
        if is_hkvl and unloaded_confirmed is not True:
            raise RuntimeError("confirm both force sensors are unloaded before HKVL startup self-check")

        def check_ready() -> None:
            # 一个 episode 只能对应一次力校准，暂停或待保存的会话也不能换零点。
            if self._origin_mutation_locked():
                raise RuntimeError("finish the recording session before changing force calibration")
            if not is_hkvl:
                self.safety.check(token)
                return
            # 自检不会运动，可在锁存中执行，但仍需当前控制租约、互斥资源和停止代际。
            check = readiness_check or self.safety.readiness_check
            if check is not None:
                check()
            if token != self.safety.capture():
                raise RuntimeError("force self-check cancelled by a newer stop")

        hal_result: dict[str, object] | None = None
        with self.safety.operation():
            check_ready()
            real_hardware = self._real_hardware_mode(config)
            if real_hardware and is_hkvl:
                if self._gripper_unconfirmed_since_ms:
                    if not await self.wait_for_grippers_stopped(now_ms(), time.monotonic() + 0.5):
                        raise RuntimeError("夹爪仍在运动或缺少新的停止反馈，请停止夹爪并检查反馈后再去皮")
                    check_ready()
                payload: dict[str, object] = {"side": "all", "unloadedConfirmed": True}
                payload["samples"] = hkvl_tare_sample_count(force.get("tareSamples", 0))
                try:
                    hal_result = await self.hal.command("force.tare", payload)
                except Exception as exc:
                    self.logs.error("[FORCE]", f"HKVL startup self-check failed: {exc}")
                    raise
            elif self.hardware is not None and real_hardware:
                result = await asyncio.to_thread(self.hardware.force.tare, config, side)
                if not result.ok:
                    self.logs.error("[FORCE]", result.message)
                    raise RuntimeError(result.message)
            check_ready()
            if not is_hkvl:
                self.telemetry.tare_force()
        label = "both sides" if side is None else ("left" if side == "left" else "right")
        self.logs.info("[FORCE]", f"{label} {source} tare requested")
        return {"side": side or "all", "source": source, "hal": hal_result}

    async def validate_policy_axis_action(self, action: dict[str, Any]) -> None:
        """策略方向已是硬件方向；复用位置边界，不重复操作者方向转换。"""
        request = ManualAxisMoveRequest(**{key: action[key] for key in ("side", "axis", "direction", "step", "speedMode")})
        config = await self._get_config_async()
        self._validate_manual_axis_safety(config, request)
        await self._validate_manual_axis_soft_limit(config, request, request.direction)

    async def validate_record_origin(self, sides: set[str]) -> None:
        token = self.safety.capture()
        self.safety.check(token)
        config = await self._get_config_async()
        await require_current_work_origin(config, self.hal, sides)
        origin = self._normalized_motion_origin(config)
        targets = {}
        for side in sides:
            self._validate_side(side)
            if not origin[f"{side}Valid"]:
                raise RuntimeError(f"{side} work origin is not captured")
            targets[side] = origin[f"{side}Pulse"]
        await self._confirm_work_origin(targets, now_ms() - 500, token)

    @motion_operation("request")
    async def manual_axis_move(self, request: ManualAxisMoveRequest) -> dict[str, object]:
        safety_token = self.safety.capture(request.side)
        self.safety.check(safety_token)
        config = await self._get_config_async()
        self.safety.check(safety_token)
        # 所有手动 jog 都先过后端安全边界，再决定发往真机还是本地模拟。
        self._validate_manual_axis_safety(config, request)
        effective_direction = self._manual_axis_effective_direction(request.side, request.axis, request.direction)
        op_id = self.logs.new_op_id("manual")
        safe_delta = effective_direction * abs(float(request.step))
        if self._real_hardware_mode(config):
            # 轴使能由 HAL 执行侧判定（未使能直接拒绝），后端只保留参数与软限位校验。
            soft_limit_diag = await self._validate_manual_axis_soft_limit(config, request, effective_direction)
            profile = self._axis_profile(config, request)
            chunk_steps = self._manual_axis_chunk_steps(request)
            hal_result: dict[str, object] = {}
            for index, chunk_step in enumerate(chunk_steps):
                chunk_request = request.model_copy(update={"step": chunk_step})
                if index > 0:
                    # Coarse rotation jogs are split into HAL-safe chunks. Recheck
                    # the remaining move after each chunk because the operator or
                    # hardware limit state may have changed while the axis moved.
                    current_config = await self._get_config_async()
                    remaining_step = sum(chunk_steps[index:])
                    remaining_request = request.model_copy(update={"step": remaining_step})
                    await self._validate_manual_axis_soft_limit(
                        current_config,
                        remaining_request,
                        effective_direction,
                    )
                self.safety.check(safety_token)
                hal_result = await self.hal.command(
                    "motion.manual_axis_move",
                    {
                        "side": request.side,
                        "axis": request.axis,
                        "direction": effective_direction,
                        "requestedDirection": request.direction,
                        "step": chunk_request.step,
                        "speedMode": request.speedMode,
                        "maxVelocityUiPerSec": profile["maxVelocity"],
                        "startVelocityUiPerSec": profile["startVelocity"],
                        "accTimeSec": profile["accTime"],
                        "decTimeSec": profile["decTime"],
                    },
                )
                if len(chunk_steps) > 1:
                    await self._wait_manual_axis_idle(request.side, request.axis, profile, chunk_step)
                self.safety.check(safety_token)
            self.logs.event(
                "[HAL]",
                "INFO",
                "manual_move",
                component="MOTION",
                op_id=op_id,
                **{
                    **self._manual_axis_log_fields(
                        config,
                        request,
                        effective_direction,
                        safe_delta,
                        backend="hal",
                        dmc_ret=hal_response_message(hal_result) or "accepted",
                        soft_limit=soft_limit_diag,
                    ),
                    "chunkCount": len(chunk_steps),
                    "chunkSteps": chunk_steps,
                },
            )
            return {"hal": hal_result, "chunkCount": len(chunk_steps), "chunkSteps": chunk_steps}
        applied = self.telemetry.apply_axis_move(request.side, request.axis, effective_direction, request.step, config)
        self.logs.event(
            "[HAL]",
            "INFO",
            "manual_move",
            component="MOTION",
            op_id=op_id,
            **self._manual_axis_log_fields(
                config,
                request,
                effective_direction,
                applied,
                backend="test",
                dmc_ret="not_called",
            ),
        )
        return {"applied": applied}

    async def gripper_command(self, request: GripperCommandRequest) -> dict[str, object]:
        safety_token = self.safety.capture(request.side)
        config = await self._get_config_async()
        if request.command not in {"stop", "disable", "clear_error"}:
            self.safety.check(safety_token)
        is_pgea = bool(
            self.gripper_router is not None
            and hasattr(self.gripper_router, "is_pgea")
            and self.gripper_router.is_pgea(config)
        )
        if self.hardware is not None and (self._real_hardware_mode(config) or is_pgea):
            is_motion = (
                request.command in {"open", "close", "home", "target", "initialize"}
                or (request.command == "enable" and not is_pgea)
            )
            if not is_motion:
                return await self._dispatch_real_gripper_command(config, request)
            with self.safety.operation(request.side):
                self._gripper_motion_inflight += 1
                self.note_gripper_motion(request.side)
                try:
                    return await self._dispatch_real_gripper_command(config, request)
                finally:
                    self._gripper_motion_inflight -= 1
        self._validate_gripper_command_enabled(config, request)
        target = self._gripper_command_target(config, request)
        if target is None:
            target = self.telemetry.apply_gripper(request.side, request.command, request.targetMm, config)
        else:
            self.telemetry.apply_gripper(request.side, "target", target, config)
        await self._save_gripper_command_state_async(config, request, target)
        self._log_gripper_command(
            config,
            request,
            backend="test",
            target=target,
            run_ret="not_called",
            ipc_ok=False,
        )
        side_label = "left gripper" if request.side == "left" else "right gripper"
        self.logs.info("[GRIPPER]", f"{side_label} {request.command} -> {target:.1f} mm local fallback")
        return {"targetMm": target}

    async def _dispatch_real_gripper_command(
        self,
        config: dict[str, Any],
        request: GripperCommandRequest,
    ) -> dict[str, object]:
        if self.gripper_router is None:
            raise RuntimeError("gripper router is not available")
        is_pgea = bool(hasattr(self.gripper_router, "is_pgea") and self.gripper_router.is_pgea(config))
        gripper_backend = self.gripper_router.backend_name(config)
        target = self._gripper_command_target(config, request)
        if target is None and request.command == "enable" and not is_pgea:
            target_key = "targetLeftMm" if request.side == "left" else "targetRightMm"
            target = protected_gripper_target_mm(
                config,
                float(config.get("gripper", {}).get(target_key, 0.0)),
            )
        try:
            if is_pgea:
                result = await self.gripper_router.command(
                    config,
                    request.side,
                    request.command,
                    target,
                    force_pct=request.forcePct,
                    speed_pct=request.speedPct,
                    full_calibration=request.fullCalibration,
                )
            else:
                result = await self.gripper_router.command(config, request.side, request.command, target)
        except Exception as exc:
            self._log_gripper_command(
                config,
                request,
                backend=gripper_backend,
                target=target,
                run_ret=False,
                ipc_ok=False,
                error=str(exc),
            )
            raise
        if not result.ok:
            self._log_gripper_command(
                config,
                request,
                backend=gripper_backend,
                target=target,
                run_ret=result.ok,
                ipc_ok=True,
                error=result.message,
            )
            self.logs.error("[GRIPPER]", result.message)
            raise RuntimeError(result.message)
        if not is_pgea and request.command in {"open", "close", "home", "target"}:
            config.setdefault("gripper", {})[f"{request.side}Enabled"] = True
        if target is not None and not self._real_hardware_mode(config):
            self.telemetry.apply_gripper(request.side, "target", target, config)
        await self._save_gripper_command_state_async(config, request, target)
        self._log_gripper_command(
            config,
            request,
            backend=gripper_backend,
            target=target,
            run_ret=result.ok if target is not None else "not_called",
            ipc_ok=True,
        )
        side_label = "left gripper" if request.side == "left" else "right gripper"
        self.logs.info("[GRIPPER]", f"{side_label} {request.command}: {result.message}")
        response: dict[str, object] = {"message": result.message}
        response["nativeManaged"] = not is_pgea
        response["pgeaManaged"] = is_pgea
        hal_result = result.details.get("hal") if isinstance(result.details, dict) else None
        if isinstance(hal_result, dict):
            response["hal"] = hal_result
        if target is not None:
            response["targetMm"] = target
        return response

    def _manual_axis_log_fields(
        self,
        config: dict[str, Any],
        request: ManualAxisMoveRequest,
        effective_direction: int,
        safe_delta: float,
        *,
        backend: str,
        dmc_ret: object,
        busy: bool = False,
        clip: str = "none",
        soft_limit: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        axis_index = AXIS_ORDER.index(request.axis)
        side_offset = 0 if request.side == "left" else 6
        motion = config.get("motion", {}) if isinstance(config.get("motion"), dict) else {}
        kinematics = motion.get("kinematics", {}) if isinstance(motion.get("kinematics"), dict) else {}
        axis_map = kinematics.get(
            f"{request.side}PhysicalAxis",
            kinematics.get(f"{request.side}AxisMap", list(range(6))),
        )
        return {
            "axis": f"{request.side}.{request.axis}",
            "side": request.side,
            "axisName": request.axis,
            "card": motion.get(f"{request.side}CardNo", 1 if request.side == "left" else 0),
            "physicalAxis": (
                axis_map[axis_index] if isinstance(axis_map, list) and len(axis_map) > axis_index else axis_index
            ),
            "logicalAxis": side_offset + axis_index,
            "current": soft_limit["current"] if soft_limit is not None else "unknown",
            "requestedDelta": request.direction * request.step,
            "safeDelta": safe_delta,
            "target": soft_limit["target"] if soft_limit is not None else "unknown",
            "limit": (
                f"[{soft_limit['limitMin']:.3f},{soft_limit['limitMax']:.3f}]"
                if soft_limit is not None
                else "unknown"
            ),
            "clip": clip,
            "profileRet": "not_available",
            "sProfileRet": "not_available",
            "dmcRet": dmc_ret,
            "busy": busy,
            "pulsePerUnit": motion_pulse_per_unit(config)[side_offset + axis_index],
            "speedMode": request.speedMode,
            "backend": backend,
        }

    def _log_work_origin_moves(
        self,
        config: dict[str, Any],
        op_id: str,
        action: str,
        phase: str,
        side: str,
        pulses: list[float],
        enabled_axes: list[bool] | None = None,
        current_pulses: list[float] | None = None,
    ) -> None:
        motion = config.get("motion", {}) if isinstance(config.get("motion"), dict) else {}
        kinematics = motion.get("kinematics", {}) if isinstance(motion.get("kinematics"), dict) else {}
        axis_map = kinematics.get(f"{side}PhysicalAxis", kinematics.get(f"{side}AxisMap", list(range(6))))
        axes = enabled_axes if isinstance(enabled_axes, list) and len(enabled_axes) >= 6 else [True] * 6
        pulse_per_unit = motion_pulse_per_unit(config)
        side_offset = 0 if side == "left" else 6
        for axis_index, axis_name in enumerate(AXIS_LABELS):
            if not axes[axis_index]:
                continue
            current = (
                float(current_pulses[axis_index])
                if isinstance(current_pulses, list) and len(current_pulses) > axis_index
                else None
            )
            target = float(pulses[axis_index])
            delta_pulse = target - current if current is not None else None
            state_index = side_offset + axis_index
            self.logs.event(
                "[HAL]",
                "INFO",
                "work_origin_move",
                component="MOTION",
                op_id=op_id,
                action=action,
                phase=phase,
                axis=f"{side}.{axis_name}",
                side=side,
                card=motion.get(f"{side}CardNo", 1 if side == "left" else 0),
                physicalAxis=(
                    axis_map[axis_index] if isinstance(axis_map, list) and len(axis_map) > axis_index else axis_index
                ),
                current=current if current is not None else "unknown",
                requestedTarget=target,
                safeTarget=target,
                deltaPulse=delta_pulse if delta_pulse is not None else "unknown",
                deltaUi=(
                    pulse_to_ui(delta_pulse, state_index, pulse_per_unit[state_index])
                    if delta_pulse is not None
                    else "unknown"
                ),
                limit="origin",
                clip="none",
                dmcRet="pending" if phase == "planned" else "accepted",
                busyAxes="unknown",
                summary="planned" if phase == "planned" else "requested",
            )

    def _log_gripper_command(
        self,
        config: dict[str, Any],
        request: GripperCommandRequest,
        *,
        backend: str,
        target: float | None,
        run_ret: object,
        ipc_ok: bool,
        error: str = "",
    ) -> None:
        event = getattr(self.logs, "event", None)
        if not callable(event):
            return
        gripper = config.get("gripper", {}) if isinstance(config.get("gripper"), dict) else {}
        teleop = config.get("teleop", {}) if isinstance(config.get("teleop"), dict) else {}
        gripper_teleop = teleop.get("gripperTeleop", {}) if isinstance(teleop.get("gripperTeleop"), dict) else {}
        port_key = "leftPort" if request.side == "left" else "rightPort"
        slave_key = "leftSlaveId" if request.side == "left" else "rightSlaveId"
        event(
            "[GRIPPER]",
            "ERROR" if error else "INFO",
            "gripper_command",
            component="GRIPPER",
            side=request.side,
            backend=backend,
            port=gripper.get(port_key, ""),
            slave=gripper.get(slave_key, ""),
            command=request.command,
            pos=target if target is not None else "",
            minTargetMm=icf_target_min_gap_mm(config),
            minTargetEnabled=icf_target_protection_enabled(config),
            speed=gripper_teleop.get("gripSpeed", gripper.get("speed", "")),
            torque=effective_grip_torque(config)["rfcRaw"],
            runRet=run_ret,
            ipcOk=ipc_ok,
            error=error,
        )

    def _gripper_command_target(self, config: dict[str, Any], request: GripperCommandRequest) -> float | None:
        stroke = float(config["gripper"].get("strokeMm", 10.0))
        if request.command == "open":
            return stroke
        if request.command == "close":
            return protected_gripper_target_mm(config, 0.0)
        if request.command == "home":
            if native_teleop_enabled(config):
                return protected_gripper_target_mm(config, 0.0)
            return 0.0
        if request.command == "target":
            return protected_gripper_target_mm(config, float(request.targetMm if request.targetMm is not None else 0.0))
        return None

    def _gripper_dispatch_command(
        self,
        config: dict[str, Any],
        request: GripperCommandRequest,
        target: float | None,
    ) -> tuple[str, float | None]:
        if target is None:
            return request.command, request.targetMm
        if request.command == "target":
            return "target", target
        if request.command == "close" and icf_target_protection_enabled(config):
            return "target", target
        return request.command, request.targetMm

    async def _save_gripper_command_state_async(
        self,
        config: dict[str, Any],
        request: GripperCommandRequest,
        target: float | None,
    ) -> None:
        await asyncio.to_thread(self._save_gripper_command_state, config, request, target)

    def _save_gripper_command_state(
        self,
        config: dict[str, Any],
        request: GripperCommandRequest,
        target: float | None,
    ) -> None:
        # 夹爪的启停和目标位置属于操作状态，写回配置后前端刷新仍能复现。
        side_key = "Left" if request.side == "left" else "Right"
        if target is not None:
            config["gripper"][f"target{side_key}Mm"] = target
        if request.command == "enable":
            config["gripper"][f"{request.side}Enabled"] = True
        elif request.command == "disable":
            config["gripper"][f"{request.side}Enabled"] = False
        self.settings.save_config(config, emit_log=False)

    def _validate_gripper_command_enabled(self, config: dict[str, Any], request: GripperCommandRequest) -> None:
        if request.command in {"enable", "disable", "stop", "clear_error"}:
            return
        enabled_key = f"{request.side}Enabled"
        if not bool(config.get("gripper", {}).get(enabled_key, False)):
            raise RuntimeError(f"{request.side} gripper is disabled; enable it before motion commands")

    def _validate_manual_axis_safety(self, config: dict[str, Any], request: ManualAxisMoveRequest) -> None:
        if not math.isfinite(request.step) or request.step < 0:
            raise RuntimeError("manual step must be finite and non-negative")
        limit = self._manual_axis_step_ui_limit(config, request.side, request.axis, request.speedMode)
        if not math.isfinite(limit) or limit <= 0:
            raise RuntimeError("manual step limit must be finite and positive")
        if abs(float(request.step)) > limit:
            unit = "um" if request.axis in {"X", "Y", "Z"} else "degree"
            raise RuntimeError(
                f"manual {request.axis} step must be <= {limit:.3f} {unit} "
                f"(HAL single-step / {MANUAL_AXIS_STEP_LIMIT_PULSE:.0f} pulse cap)"
            )
        velocity = self._axis_profile(config, request)["maxVelocity"]
        if not math.isfinite(velocity) or velocity <= 0:
            raise RuntimeError("manual axis velocity must be positive")

    def _manual_axis_step_pulse(self, config: dict[str, Any], request: ManualAxisMoveRequest) -> float:
        return abs(float(request.step)) * self._manual_axis_pulse_per_ui_unit(config, request.side, request.axis)

    def _manual_axis_step_ui_limit(
        self,
        config: dict[str, Any],
        side: str,
        axis: str,
        speed_mode: str | None = None,
    ) -> float:
        pulse_per_ui_unit = self._manual_axis_pulse_per_ui_unit(config, side, axis)
        if pulse_per_ui_unit <= 0:
            return 0.0
        pulse_limit = MANUAL_AXIS_STEP_LIMIT_PULSE / pulse_per_ui_unit
        return min(pulse_limit, self._manual_axis_request_step_limit(axis, speed_mode))

    def _manual_axis_request_step_limit(self, axis: str, speed_mode: str | None = None) -> float:
        if axis in {"X", "Y", "Z"}:
            return MANUAL_TRANSLATION_STEP_LIMIT_UM
        if speed_mode == "coarse":
            return MANUAL_COARSE_ROTATION_STEP_LIMIT_DEG
        return MANUAL_ROTATION_STEP_LIMIT_DEG

    def _manual_axis_hal_step_limit(self, axis: str) -> float:
        return MANUAL_TRANSLATION_STEP_LIMIT_UM if axis in {"X", "Y", "Z"} else MANUAL_ROTATION_STEP_LIMIT_DEG

    def _manual_axis_chunk_steps(self, request: ManualAxisMoveRequest) -> list[float]:
        total_step = abs(float(request.step))
        hal_step_limit = self._manual_axis_hal_step_limit(request.axis)
        if request.axis in {"X", "Y", "Z"} or request.speedMode != "coarse" or total_step <= hal_step_limit:
            return [total_step]
        # UI coarse rotation can be larger than the HAL single-step rotation
        # cap, so preserve the requested direction and send bounded chunks.
        chunks: list[float] = []
        remaining = total_step
        epsilon = 1e-9
        while remaining > hal_step_limit + epsilon:
            chunks.append(hal_step_limit)
            remaining -= hal_step_limit
        if remaining > epsilon:
            chunks.append(round(remaining, 9))
        return chunks

    def _manual_axis_pulse_per_ui_unit(self, config: dict[str, Any], side: str, axis: str) -> float:
        axis_index = AXIS_ORDER.index(axis)
        state_index = (0 if side == "left" else 6) + axis_index
        pulse_per_unit = abs(motion_pulse_per_unit(config)[state_index])
        if axis_index < 3:
            return pulse_per_unit / 1000.0
        return pulse_per_unit

    async def _refresh_motion_enabled(self, side: str) -> None:
        deadline = time.monotonic() + 2.0
        while True:
            try:
                state = await self.hal.motion_state()
                break
            except RuntimeError as exc:
                # 使能变更后的命令状态可能先于控制卡采样发布；只等待反馈，不重发指令。
                if str(exc) not in {
                    "DDS topic has invalid source timestamp: AppStation.Hal.MotionState",
                    "DDS motion controller sample timestamp is stale or unavailable",
                } or time.monotonic() >= deadline:
                    raise
                await asyncio.sleep(0.02)
        raw_enabled = state.get("enabled")
        if isinstance(raw_enabled, list) and len(raw_enabled) == 12:
            values = raw_enabled[:6] if side == "left" else raw_enabled[6:12]
            self.telemetry.set_motion_axis_enabled(side, self._normalize_motion_axis_enabled(side, values))
            return
        if isinstance(raw_enabled, dict):
            value = raw_enabled.get(side)
            if isinstance(value, bool):
                self.telemetry.set_motion_enabled(side, value)

    async def _validate_manual_axis_soft_limit(
        self,
        config: dict[str, Any],
        request: ManualAxisMoveRequest,
        effective_direction: int,
    ) -> dict[str, float]:
        state = await self.hal.motion_state()
        pulses = self._motion_state_pulses(state)
        axis_index = AXIS_ORDER.index(request.axis)
        if axis_index >= 3:
            try:
                limits = effective_limits_ui(config, request.side)
            except WorkOriginMissing as exc:
                raise RuntimeError(str(exc)) from exc
        else:
            limits = manual_axis_limits_ui(config, request.side)
        current = side_positions_ui(config, request.side, pulses)[axis_index]
        target = current + request.step * effective_direction
        limit = limits[axis_index]
        if not all(math.isfinite(value) for value in (current, target, limit.min, limit.max)) or limit.min > limit.max:
            raise RuntimeError("motion position and soft limits must be finite and ordered")
        if not target_allowed_with_recovery(current, target, limit):
            raise RuntimeError(
                f"{request.side} {request.axis} target exceeds soft limit: "
                f"{target:.3f} not allowed from {current:.3f} with [{limit.min:.3f}, {limit.max:.3f}]"
            )
        return {
            "current": current,
            "target": target,
            "limitMin": limit.min,
            "limitMax": limit.max,
        }

    async def _wait_manual_axis_idle(
        self,
        side: str,
        axis: str,
        profile: dict[str, float],
        chunk_step: float,
    ) -> None:
        axis_index = AXIS_ORDER.index(axis)
        state_index = (0 if side == "left" else 6) + axis_index
        max_velocity = max(float(profile.get("maxVelocity", 0.0)), 0.001)
        timeout_sec = max(
            MANUAL_AXIS_CHUNK_WAIT_MIN_TIMEOUT_SEC,
            abs(float(chunk_step)) / max_velocity
            + float(profile.get("accTime", 0.0))
            + float(profile.get("decTime", 0.0))
            + MANUAL_AXIS_CHUNK_WAIT_TIMEOUT_MARGIN_SEC,
        )
        deadline = time.monotonic() + timeout_sec
        while True:
            state = await self.hal.motion_state()
            if bool(state.get("estop_active", False)):
                raise RuntimeError(f"manual {side} {axis} chunk aborted: emergency stop active")
            moving = state.get("moving")
            if not isinstance(moving, list) or len(moving) != 12:
                raise RuntimeError("HAL motion state does not include 12 moving values")
            if not bool(moving[state_index]):
                return
            if time.monotonic() >= deadline:
                raise RuntimeError(f"manual {side} {axis} chunk wait timed out")
            await asyncio.sleep(MANUAL_AXIS_CHUNK_WAIT_POLL_SEC)

    def _validate_work_origin_target(
        self,
        config: dict[str, Any],
        side: str,
        enabled_axes: list[bool] | None = None,
    ) -> None:
        origin = side_origin_ui(config, side)
        if origin is None:
            raise RuntimeError(f"{side} motion work origin is not captured")
        try:
            limits = effective_limits_ui(config, side)
        except WorkOriginMissing as exc:
            raise RuntimeError(str(exc)) from exc
        axes = (
            enabled_axes
            if isinstance(enabled_axes, list) and len(enabled_axes) >= 6
            else self._home_enabled_axes(side, config)
        )
        for axis_index, axis_name in enumerate(AXIS_ORDER):
            if not axes[axis_index]:
                continue
            limit = limits[axis_index]
            target = origin[axis_index]
            if not all(math.isfinite(value) for value in (target, limit.min, limit.max)) or limit.min > limit.max or target < limit.min or target > limit.max:
                raise RuntimeError(
                    f"{side} {axis_name} work origin exceeds soft limit: "
                    f"{target:.3f} not in [{limit.min:.3f}, {limit.max:.3f}]"
                )

    def _validate_motion_axes_enabled_for_work_origin(
        self,
        state: dict[str, Any],
        side: str,
        enabled_axes: list[bool],
    ) -> None:
        raw_enabled = state.get("enabled")
        disabled_axes: list[str] = []
        if isinstance(raw_enabled, list) and len(raw_enabled) == 12:
            offset = 0 if side == "left" else 6
            disabled_axes = [
                axis_name
                for axis_index, axis_name in enumerate(AXIS_ORDER)
                if enabled_axes[axis_index] and not bool(raw_enabled[offset + axis_index])
            ]
        else:
            raise RuntimeError("HAL motion state does not include enabled feedback")
        if disabled_axes:
            raise RuntimeError(
                f"{side} motion axes are disabled; enable required axes before returning to work origin: "
                f"{', '.join(disabled_axes)}"
            )

    def _normalize_motion_axis_enabled(self, side: str, values: list[Any]) -> list[bool | None]:
        return normalize_motion_axis_enabled(side, values)

    def _axis_enabled_feedback_unreadable(self, side: str, axis: str) -> bool:
        return axis_enabled_feedback_unreadable(side, axis)

    def _axis_profile(self, config: dict[str, Any], request: ManualAxisMoveRequest) -> dict[str, float]:
        motion = config["motion"]
        profile_key = f"{request.side}Profile"
        profile = motion[profile_key]
        group = "translation" if request.axis in {"X", "Y", "Z"} else "rotation"
        group_profile = profile.get(group, {})
        for key in ("maxSpeed", "startSpeed", "accTimeSec", "decTimeSec"):
            if key in group_profile and not math.isfinite(float(group_profile[key])):
                raise RuntimeError(f"motion profile {key} must be finite")
        # Hardware-side guardrails: leishine + Yamaha stages handle these without
        # complaint, but anything beyond is almost certainly a config typo.
        max_velocity_cap = 20000.0 if group == "translation" else 30.0  # um/s, deg/s
        max_velocity = min(float(group_profile.get("maxSpeed", 1000.0)), max_velocity_cap)
        # speedMode scales the configured max velocity so the UI buttons can
        # still pick "fine" without re-editing settings every time.
        speed_scale = {"coarse": 2.0, "medium": 0.5, "fine": 0.2}.get(request.speedMode, 0.5)
        max_velocity = min(max_velocity_cap, max(0.001, max_velocity * speed_scale))
        start_velocity = min(float(group_profile.get("startSpeed", 0.0)), max_velocity)
        if start_velocity <= 0:
            start_velocity = max(0.0, max_velocity * 0.2)
        acc_time = float(group_profile.get("accTimeSec", 0.05))
        dec_time = float(group_profile.get("decTimeSec", 0.05))
        # Clamp to the LeiShine driver's accepted range. 0.001 is the SDK's
        # minimum non-zero ramp; values above 5s are almost certainly typos.
        acc_time = min(max(acc_time, 0.001), 5.0)
        dec_time = min(max(dec_time, 0.001), 5.0)
        return {
            "maxVelocity": max_velocity,
            "startVelocity": start_velocity,
            "accTime": acc_time,
            "decTime": dec_time,
        }

    def _manual_axis_effective_direction(self, side: str, axis: str, direction: int) -> int:
        axis_index = AXIS_ORDER.index(axis)
        sign = MANUAL_AXIS_DIRECTION_SIGN[side][axis_index]
        return 1 if direction * sign >= 0 else -1

    def _real_hardware_mode(self, config: dict[str, Any]) -> bool:
        mode = os.environ.get("APPSTATION_HAL_MODE") or config["hal"].get("mode", "real")
        return str(mode).lower() == "real"

    def _motion_origin_capture_drift(
        self,
        config: dict[str, Any],
        origin: dict[str, object],
        pulses: list[float],
        side: str | None,
    ) -> dict[str, object]:
        sides = ("left", "right") if side is None else (side,)
        pulse_per_unit = motion_pulse_per_unit(config)
        side_details: list[dict[str, object]] = []
        for active_side in sides:
            baseline = self._motion_origin_baseline(origin, active_side)
            if baseline is None:
                continue
            baseline_source, baseline_pulses = baseline
            offset = 0 if active_side == "left" else 6
            new_pulses = pulses[offset : offset + 6]
            exceeded_axes: list[dict[str, object]] = []
            for axis_index, axis in enumerate(AXIS_ORDER):
                logical_axis = offset + axis_index
                delta_pulse = float(new_pulses[axis_index]) - float(baseline_pulses[axis_index])
                delta_ui = pulse_to_ui(delta_pulse, logical_axis, pulse_per_unit[logical_axis])
                threshold = (
                    ORIGIN_DRIFT_TRANSLATION_CONFIRM_UM
                    if axis_index < 3
                    else ORIGIN_DRIFT_ROTATION_CONFIRM_DEG
                )
                if abs(delta_ui) <= threshold:
                    continue
                exceeded_axes.append(
                    {
                        "axis": axis,
                        "deltaPulse": delta_pulse,
                        "deltaUi": delta_ui,
                        "absDeltaUi": abs(delta_ui),
                        "unit": "um" if axis_index < 3 else "deg",
                        "threshold": threshold,
                    }
                )
            if exceeded_axes:
                side_details.append(
                    {
                        "side": active_side,
                        "baseline": baseline_source,
                        "axes": exceeded_axes,
                    }
                )
        return {
            "requiresConfirmation": bool(side_details),
            "thresholds": {
                "translationUm": ORIGIN_DRIFT_TRANSLATION_CONFIRM_UM,
                "rotationDeg": ORIGIN_DRIFT_ROTATION_CONFIRM_DEG,
            },
            "sides": side_details,
        }

    def _motion_origin_baseline(
        self, origin: dict[str, object], side: str
    ) -> tuple[str, list[float]] | None:
        valid_key = "leftValid" if side == "left" else "rightValid"
        pulse_key = "leftPulse" if side == "left" else "rightPulse"
        previous_key = "previousLeftPulse" if side == "left" else "previousRightPulse"
        if bool(origin.get(valid_key)):
            return "current", list(cast(list[float], origin[pulse_key]))
        if bool(origin.get("previousValid")):
            return "previous", list(cast(list[float], origin[previous_key]))
        return None

    def _validate_side(self, side: str) -> None:
        if side not in {"left", "right"}:
            raise RuntimeError("side must be left or right")

    def _home_enabled_axes(self, side: str, config: dict[str, Any] | None = None) -> list[bool]:
        # 当前设备契约固定每侧六轴；不可按缺失/断使能反馈静默跳过轴。
        self._validate_side(side)
        return [True] * 6

    def _motion_state_pulses(self, state: dict[str, Any]) -> list[float]:
        raw_pulses = state.get("pulses")
        if not isinstance(raw_pulses, list) or len(raw_pulses) != 12:
            raise RuntimeError("HAL motion state does not include 12 pulse values")
        pulses = [float(value) for value in raw_pulses]
        if not all(math.isfinite(value) for value in pulses):
            raise RuntimeError("HAL motion pulses must be finite")
        return pulses

    def _normalized_motion_origin(self, config: dict[str, Any]) -> dict[str, object]:
        raw_origin = config.get("motion", {}).get("origin", {})
        origin = raw_origin if isinstance(raw_origin, dict) else {}
        left_pulse = self._six_pulses(origin.get("leftPulse"))
        right_pulse = self._six_pulses(origin.get("rightPulse"))
        previous_left_pulse = self._six_pulses(origin.get("previousLeftPulse"))
        previous_right_pulse = self._six_pulses(origin.get("previousRightPulse"))
        left_valid = bool(origin.get("leftValid", origin.get("valid", False)))
        right_valid = bool(origin.get("rightValid", origin.get("valid", False)))
        updated_at = origin.get("updatedAt", 0)
        try:
            updated_at = int(updated_at)
        except (TypeError, ValueError):
            updated_at = 0
        previous_updated_at = origin.get("previousUpdatedAt", 0)
        try:
            previous_updated_at = int(previous_updated_at)
        except (TypeError, ValueError):
            previous_updated_at = 0
        previous_valid = bool(origin.get("previousValid", False))
        return {
            "valid": bool(left_valid and right_valid),
            "leftValid": left_valid,
            "rightValid": right_valid,
            "leftPulse": left_pulse,
            "rightPulse": right_pulse,
            "updatedAt": updated_at,
            "previousValid": previous_valid,
            # 按侧标志只在记录过时保留；旧配置缺省时由 _previous_origin_side_valid 沿用整体 previousValid。
            **{key: bool(origin[key]) for key in ("previousLeftValid", "previousRightValid") if key in origin},
            "previousLeftPulse": previous_left_pulse,
            "previousRightPulse": previous_right_pulse,
            "previousUpdatedAt": previous_updated_at,
            **{key: axis_instance_ids(origin, key) for key in (
                "leftAxisInstanceId", "rightAxisInstanceId", "previousLeftAxisInstanceId", "previousRightAxisInstanceId")},
        }

    def _normalized_home_reference(self, config: dict[str, Any]) -> dict[str, object]:
        raw_reference = config.get("motion", {}).get("homeReference", {})
        reference = raw_reference if isinstance(raw_reference, dict) else {}
        left_pulse = self._six_pulses(reference.get("leftPulse"))
        right_pulse = self._six_pulses(reference.get("rightPulse"))
        def axis_confirmed(side: str) -> list[bool]:
            raw = reference.get(f"{side}AxisConfirmed")
            return [value is True for value in raw] if isinstance(raw, list) and len(raw) == 6 else [False] * 6
        left_confirmed = axis_confirmed("left")
        right_confirmed = axis_confirmed("right")
        def axis_instance_ids(side: str, confirmed: list[bool]) -> list[str]:
            raw = reference.get(f"{side}AxisInstanceId")
            return [
                str(raw[index]) if confirmed[index] and isinstance(raw, list) and len(raw) == 6 and raw[index] else ""
                for index in range(6)
            ]
        left_instance_ids = axis_instance_ids("left", left_confirmed)
        right_instance_ids = axis_instance_ids("right", right_confirmed)
        left_valid = bool(reference.get("leftValid", reference.get("valid", False)))
        right_valid = bool(reference.get("rightValid", reference.get("valid", False)))
        updated_at = reference.get("updatedAt", 0)
        try:
            updated_at = int(updated_at)
        except (TypeError, ValueError):
            updated_at = 0
        normalized = {
            "valid": bool(left_valid and right_valid),
            "leftValid": left_valid,
            "rightValid": right_valid,
            "leftPulse": left_pulse,
            "rightPulse": right_pulse,
            "leftAxisConfirmed": left_confirmed,
            "rightAxisConfirmed": right_confirmed,
            "leftAxisInstanceId": left_instance_ids,
            "rightAxisInstanceId": right_instance_ids,
            "updatedAt": updated_at,
        }
        for side, confirmed in (("left", left_confirmed), ("right", right_confirmed)):
            key = f"{side}AxisLimitReference"
            if key in reference:
                raw = reference[key]
                normalized[key] = [
                    index in ((0, 2) if side == "right" else (0, 1)) and confirmed[index] and value is True
                    for index, value in enumerate(raw)
                ] if isinstance(raw, list) and len(raw) == 6 else [False] * 6
        return normalized

    def _normalized_work_origin_offset(self, config: dict[str, Any]) -> dict[str, object]:
        raw_offset = config.get("motion", {}).get("workOriginOffset", {})
        offset = raw_offset if isinstance(raw_offset, dict) else {}
        left_delta = self._six_pulses(offset.get("leftPulseDelta"))
        right_delta = self._six_pulses(offset.get("rightPulseDelta"))
        left_valid = bool(offset.get("leftValid", offset.get("valid", False)))
        right_valid = bool(offset.get("rightValid", offset.get("valid", False)))
        updated_at = offset.get("updatedAt", 0)
        try:
            updated_at = int(updated_at)
        except (TypeError, ValueError):
            updated_at = 0
        return {
            "valid": bool(left_valid and right_valid),
            "leftValid": left_valid,
            "rightValid": right_valid,
            "leftPulseDelta": left_delta,
            "rightPulseDelta": right_delta,
            "updatedAt": updated_at,
            "leftAxisReferenceKind": offset_reference_kinds(offset, "left"),
            "rightAxisReferenceKind": offset_reference_kinds(offset, "right"),
        }

    def _set_home_reference_side(
        self,
        home_reference: dict[str, object],
        side: str,
        pulses: list[float],
        updated_at: int,
        enabled_axes: list[bool],
        instance_id: str,
    ) -> None:
        offset = 0 if side == "left" else 6
        pulse_key = "leftPulse" if side == "left" else "rightPulse"
        valid_key = "leftValid" if side == "left" else "rightValid"
        home_reference[pulse_key] = list(pulses[offset : offset + 6])
        confirmed = cast(list[bool], home_reference[f"{side}AxisConfirmed"])
        instance_ids = cast(list[str], home_reference[f"{side}AxisInstanceId"])
        for index, selected in enumerate(enabled_axes):
            if selected:
                confirmed[index] = True
                instance_ids[index] = instance_id
        home_reference[valid_key] = True
        home_reference["valid"] = bool(home_reference["leftValid"] and home_reference["rightValid"])
        home_reference["updatedAt"] = updated_at

    def _set_work_origin_offset_side(
        self,
        work_origin_offset: dict[str, object],
        home_reference: dict[str, object],
        side: str,
        work_origin_pulse: list[float],
        updated_at: int,
        origin_instance_ids: list[str],
    ) -> None:
        pulse_key = "leftPulse" if side == "left" else "rightPulse"
        delta_key = "leftPulseDelta" if side == "left" else "rightPulseDelta"
        valid_key = "leftValid" if side == "left" else "rightValid"
        reference_valid = bool(home_reference.get(valid_key, home_reference.get("valid", False)))
        reference_pulse = cast(list[float], home_reference[pulse_key])
        work_origin_offset[delta_key] = [
            float(work_origin_pulse[index]) - float(reference_pulse[index])
            for index in range(6)
        ] if reference_valid else [0.0] * 6
        work_origin_offset[valid_key] = reference_valid
        work_origin_offset["valid"] = bool(work_origin_offset["leftValid"] and work_origin_offset["rightValid"])
        work_origin_offset["updatedAt"] = updated_at
        ref_ids = axis_instance_ids(home_reference, f"{side}AxisInstanceId")
        confirmed = home_reference[f"{side}AxisConfirmed"]
        limit_axes = home_reference.get(f"{side}AxisLimitReference", [False] * 6)
        work_origin_offset[f"{side}AxisReferenceKind"] = [
            ("positive_limit" if limit_axes[i] else "origin")
            if origin_instance_ids[i] and origin_instance_ids[i] == ref_ids[i] and confirmed[i]
            else "" for i in range(6)
        ]

    def _six_pulses(self, value: object) -> list[float]:
        if not isinstance(value, list):
            return [0.0] * 6
        pulses = [float(item) for item in value[:6]]
        if not all(math.isfinite(item) for item in pulses):
            raise RuntimeError("motion origin pulses must be finite")
        return pulses + [0.0] * max(0, 6 - len(pulses))
