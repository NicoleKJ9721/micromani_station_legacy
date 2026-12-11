# 阅读导航 04｜后端业务与采集
# 职责：定义夹爪后端协议及原生适配器；转换配置、HAL 状态与夹爪命令载荷。
# 先看：GripperBackend → native_teleop_enabled → gripper_serial_ports → native_gripper_payload。
# 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。

from __future__ import annotations

import asyncio
import os
from typing import Any, Protocol, runtime_checkable

from backend.core.gripper_force import effective_grip_torque
from backend.core.gripper_protection import icf_target_min_gap_mm, icf_target_protection_enabled
from backend.drivers.gripper_rs485 import GripperResult

GRIPPER_WORKER_TRANSPORTS = ("dll", "modbus", "pgea_serial")
GRIPPER_SAMPLE_HZ_RANGE = (1.0, 200.0)


def gripper_driver_kind(config: dict[str, Any]) -> str:
    """区分当前夹爪驱动类型：默认 PGEA-2-10-O-S（Python RS485），显式配置 Jodell 时回落 HAL-native。"""
    gripper = config.get("gripper", {}) if isinstance(config.get("gripper"), dict) else {}
    driver = str(gripper.get("driver", "")).strip().lower()
    if driver in {"jodell", "hal_native", "native"}:
        return "jodell"
    if driver in {"pgea", "pgea_python"}:
        return "pgea"
    model = str(gripper.get("model", "")).strip().lower()
    if model.startswith(("jodell", "epg")):
        return "jodell"
    return "pgea"


def hal_gripper_sampling_fields(config: dict[str, Any]) -> dict[str, object]:
    """夹爪访问方式与反馈读取间隔；显式 modbus/dll 保留，PGEA 默认走 pgea_serial。"""
    gripper = config.get("gripper", {}) if isinstance(config.get("gripper"), dict) else {}
    raw_transport = str(gripper.get("workerTransport", "")).strip().lower()
    if raw_transport in ("dll", "modbus"):
        transport = raw_transport
    elif gripper_driver_kind(config) == "pgea":
        transport = "pgea_serial"
    else:
        transport = "dll"
    try:
        sample_hz = float(gripper.get("sampleHz", 30))
    except (TypeError, ValueError):
        sample_hz = 30.0
    if not sample_hz > 0:
        sample_hz = 30.0
    sample_hz = min(max(sample_hz, GRIPPER_SAMPLE_HZ_RANGE[0]), GRIPPER_SAMPLE_HZ_RANGE[1])
    return {
        "gripperWorkerTransport": transport,
        "gripperSampleIntervalMs": round(1000.0 / sample_hz, 3),
    }


@runtime_checkable
class GripperBackend(Protocol):
    name: str

    def is_enabled(self, config: dict[str, Any]) -> bool:
        ...

    async def status(self, config: dict[str, Any]) -> dict[str, Any]:
        ...

    async def position(self, config: dict[str, Any], side: str) -> GripperResult:
        ...

    async def diagnose(self, config: dict[str, Any], side: str) -> GripperResult:
        ...

    async def command(
        self,
        config: dict[str, Any],
        side: str,
        command: str,
        target_mm: float | None,
    ) -> GripperResult:
        ...

    async def stop(self) -> None:
        ...


def native_teleop_enabled(config: dict[str, Any]) -> bool:
    return True


def gripper_serial_ports(config: dict[str, Any]) -> list[dict[str, Any]]:
    gripper = config.get("gripper", {}) if isinstance(config.get("gripper"), dict) else {}
    baudrate = int(gripper.get("baudrate", 115200))
    return [
        {
            "side": "left",
            "port": str(gripper.get("leftPort", "COM8")),
            "slaveId": int(gripper.get("leftSlaveId", 10)),
            "baudrate": baudrate,
        },
        {
            "side": "right",
            "port": str(gripper.get("rightPort", "COM9")),
            "slaveId": int(gripper.get("rightSlaveId", 9)),
            "baudrate": baudrate,
        },
    ]


def native_gripper_payload(config: dict[str, Any], side: str, target_mm: float) -> dict[str, object]:
    return {**native_gripper_config_payload(config), "side": side, "targetMm": target_mm}


def gripper_port_reserved(port: object) -> bool:
    reserved = os.environ.get("APPSTATION_JODELL_EXTERNAL_PORT", "").strip().upper()
    return bool(reserved and reserved == str(port).strip().upper())


def idle_gripper_feedback_payload(config: dict[str, Any]) -> dict[str, object]:
    payload = native_gripper_config_payload(config)
    for side in ("left", "right"):
        port = config.get("gripper", {}).get(f"{side}Port")
        payload[f"{side}GripperParticipating"] = bool(port and not gripper_port_reserved(port))
    return payload


def native_gripper_config_payload(config: dict[str, Any]) -> dict[str, object]:
    gripper = config.get("gripper", {}) if isinstance(config.get("gripper"), dict) else {}
    teleop = config.get("teleop", {}) if isinstance(config.get("teleop"), dict) else {}
    gripper_teleop = teleop.get("gripperTeleop", {}) if isinstance(teleop.get("gripperTeleop"), dict) else {}
    worker_timeout = gripper.get("workerCommandTimeoutMs")
    if worker_timeout is None:
        worker_timeout = float(gripper.get("workerCommandTimeoutSec", 2.0)) * 1000.0
    sampling = hal_gripper_sampling_fields(config)
    hal_transport = sampling["gripperWorkerTransport"]
    if hal_transport not in ("dll", "modbus"):
        hal_transport = "dll"
    return {
        "leftPort": str(gripper.get("leftPort", "COM8")),
        "rightPort": str(gripper.get("rightPort", "COM9")),
        "leftSlaveId": int(gripper.get("leftSlaveId", 10)),
        "rightSlaveId": int(gripper.get("rightSlaveId", 9)),
        "baudrate": int(gripper.get("baudrate", 115200)),
        "strokeMm": float(gripper.get("strokeMm", 26)),
        "jodellDllPath": str(gripper.get("jodellDllPath", "")),
        "gripperProcessWorkersEnabled": bool(gripper.get("processWorkersEnabled", True)),
        "jodellWorkerExePath": str(gripper.get("jodellWorkerExePath", "")),
        "gripperWorkerCommandTimeoutMs": float(worker_timeout),
        "gripperWorkerTransport": hal_transport,
        "gripperSampleIntervalMs": sampling["gripperSampleIntervalMs"],
        "gripSpeed": int(gripper_teleop.get("gripSpeed", 255)),
        "gripTorque": int(effective_grip_torque(config)["rfcRaw"]),
        "icfTargetProtectionEnabled": icf_target_protection_enabled(config),
        "icfTargetMinGapMm": icf_target_min_gap_mm(config),
    }


def hal_response_message(result: dict[str, object]) -> str:
    response = result.get("response")
    if isinstance(response, dict):
        message = response.get("message")
        if message is not None:
            return str(message)
    message = result.get("message")
    return str(message) if message is not None else ""


def native_status_to_gripper_status(config: dict[str, Any], mapper_status: dict[str, Any]) -> dict[str, Any]:
    targets = config.get("gripper", {}) if isinstance(config.get("gripper"), dict) else {}
    native_status = mapper_status.get("nativeStatus", {})
    sources = mapper_status.get("sources", [])
    requested_running = bool(
        isinstance(sources, list)
        and any(source in {"teleop-connect", "manual-gripper", "recording"} for source in sources)
    )
    raw_targets = native_status.get("gripperTargets") if isinstance(native_status, dict) else None
    raw_grippers = native_status.get("grippers") if isinstance(native_status, dict) else None
    left_mm = targets.get("targetLeftMm", 0.0)
    right_mm = targets.get("targetRightMm", 0.0)
    if isinstance(raw_targets, list) and len(raw_targets) >= 2:
        left_mm, right_mm = raw_targets[0], raw_targets[1]
    positions = {"left": left_mm, "right": right_mm}
    sides: dict[str, dict[str, Any]] = {}
    overall_ok = True
    messages: list[str] = []
    ports = gripper_serial_ports(config)
    for side in ("left", "right"):
        detail = raw_grippers.get(side, {}) if isinstance(raw_grippers, dict) else {}
        if not isinstance(detail, dict):
            detail = {}
        port_detail = next((item for item in ports if item.get("side") == side), {})
        command_ts = int(float(detail.get("lastCommandTs", 0) or 0))
        message = str(detail.get("message", "") or "")
        commanded = command_ts > 0 or bool(message)
        side_ok = bool(detail.get("ok")) if commanded else None
        if side_ok is False:
            overall_ok = False
            if message:
                messages.append(f"{side}: {message}")
        position_mm = positions[side]
        raw_position = detail.get("positionMm")
        if raw_position is not None:
            try:
                position_mm = float(raw_position)
            except (TypeError, ValueError):
                position_mm = positions[side]
        positions[side] = position_mm
        sample = detail.get("sample")
        published_ms = native_status.get("dds_stamp_monotonic_ms") if isinstance(native_status, dict) else None
        if isinstance(sample, dict) and isinstance(published_ms, int):
            # HAL 可持续发布最后一次读数；按同一单调时钟检查实际采样时间。
            stamp_us = sample.get("monotonicUs")
            stale_ms = targets.get("sampleStaleMs", 500)
            if not isinstance(stale_ms, (int, float)) or not stale_ms > 0:
                stale_ms = 500
            if not isinstance(stamp_us, int) or not 0 <= published_ms - stamp_us // 1000 <= stale_ms:
                sample = None
        sides[side] = {
            "ok": side_ok,
            "message": message,
            "serial": port_detail if isinstance(port_detail, dict) else {},
            "positionMm": position_mm,
            "targetMm": detail.get("targetMm", positions[side]),
            "lastCommandTs": command_ts,
            # HAL 结构化读数（gCU/gOBJ/gGTO/故障/有效标志）与采样统计，供界面显示夹爪力感知；旧 HAL 没有时为 None。
            "sample": sample if isinstance(sample, dict) else None,
            "sampleStats": detail.get("sampleStats") if isinstance(detail.get("sampleStats"), dict) else None,
        }
    command = native_status.get("gripperCommand") if isinstance(native_status, dict) else None
    return {
        "ok": overall_ok,
        "message": "; ".join(messages) if messages else "managed by HAL-native teleop",
        # HAL 实际生效的夹持力原码、worker 传输方式和读取间隔。
        "command": {
            key: command.get(key) for key in ("torque", "speed", "transport", "sampleIntervalMs")
        } if isinstance(command, dict) else None,
        "nativeManaged": True,
        "running": (
            requested_running and bool(native_status.get("running", False))
            if isinstance(native_status, dict)
            else False
        ),
        "requestedRunning": requested_running,
        "positionMm": positions,
        "sides": sides,
        "ports": ports,
        "nativeStatus": native_status if isinstance(native_status, dict) else {},
    }


class NativeGripperAdapter:
    name = "hal_native"

    def __init__(self, hal: Any, teleop_mapper: Any) -> None:
        self._hal = hal
        self._teleop_mapper = teleop_mapper

    def is_enabled(self, config: dict[str, Any]) -> bool:
        return native_teleop_enabled(config)

    async def status(self, config: dict[str, Any]) -> dict[str, Any]:
        mapper_status = await asyncio.to_thread(self._teleop_mapper.status, config)
        # 独立夹爪采样期间遥操作会话可以为空，实时反馈以 HAL 发布的主题为准。
        read_latest = getattr(self._hal, "latest_native_teleop_status", None)
        if callable(read_latest):
            mapper_status = {**mapper_status, "nativeStatus": await read_latest() or {}}
        return native_status_to_gripper_status(config, mapper_status)

    async def position(self, config: dict[str, Any], side: str) -> GripperResult:
        status = await self.status(config)
        positions = status.get("positionMm", {})
        position_mm = positions.get(side, 0.0) if isinstance(positions, dict) else 0.0
        return GripperResult(
            True,
            str(status.get("message", "managed by HAL-native teleop")),
            float(position_mm),
            dict(status),
        )

    async def diagnose(self, config: dict[str, Any], side: str) -> GripperResult:
        return await self.position(config, side)

    async def command(
        self,
        config: dict[str, Any],
        side: str,
        command: str,
        target_mm: float | None,
    ) -> GripperResult:
        if target_mm is None:
            return GripperResult(
                True,
                "HAL-native gripper state updated; no position command required",
                details={"nativeManaged": True},
            )
        hal_result = await self._hal.command(
            "teleop.native.gripper_command",
            native_gripper_payload(config, side, target_mm),
        )
        message = hal_response_message(hal_result) or "HAL-native gripper command accepted"
        return GripperResult(
            True,
            message,
            target_mm,
            {"nativeManaged": True, "hal": hal_result},
        )

    async def stop(self) -> None:
        return None


class PgeaGripperAdapter:
    """将 GripperBackend 契约适配到 Python 侧 PGEA-2-10-O-S 后台串口服务。"""

    name = "pgea_python"

    def __init__(self, service: Any) -> None:
        self.service = service

    def is_enabled(self, config: dict[str, Any]) -> bool:
        return gripper_driver_kind(config) == "pgea"

    async def status(self, config: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(self.service.status, config)

    async def position(self, config: dict[str, Any], side: str) -> GripperResult:
        status = await self.status(config)
        detail = status.get("sides", {}).get(side, {}) if isinstance(status.get("sides"), dict) else {}
        pos = detail.get("positionMm", -1.0)
        ok = bool(detail.get("positionOk", False))
        message = str(detail.get("message") or status.get("message") or "PGEA-2-10-O-S")
        return GripperResult(ok, message, float(pos) if isinstance(pos, (int, float)) else None, dict(status))

    async def diagnose(self, config: dict[str, Any], side: str) -> GripperResult:
        ok, message, pos, details = await asyncio.to_thread(self.service.diagnose, config, side)
        return GripperResult(ok, message, pos, details)

    async def command(
        self,
        config: dict[str, Any],
        side: str,
        command: str,
        target_mm: float | None,
        *,
        force_pct: int | None = None,
        speed_pct: int | None = None,
        full_calibration: bool = False,
        allow_during_teleop: bool = False,
    ) -> GripperResult:
        ok, message, pos, details = await asyncio.to_thread(
            self.service.manual_command,
            config,
            side,
            command,
            target_mm,
            force_pct=force_pct,
            speed_pct=speed_pct,
            full_calibration=full_calibration,
            allow_during_teleop=allow_during_teleop,
        )
        return GripperResult(ok, message, pos, {"pgeaManaged": True, "nativeManaged": False, **details})

    async def stop(self) -> None:
        await asyncio.to_thread(self.service.stop)
