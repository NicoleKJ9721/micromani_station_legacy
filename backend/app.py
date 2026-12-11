# 阅读导航 03｜后端契约与配置
# 职责：FastAPI 应用工厂、HTTP 路由与 WebSocket 入口；连接业务服务并管理资源生命周期。
# 先看：create_app → make_hal_client → websocket_endpoint。
# 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import math
import os
import subprocess
import time
import traceback
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated, Any, Literal, cast

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.websockets import WebSocketState

from backend.app_factory import create_services
from backend.core.camera_rectification import lens_geometry
from backend.core.camera_roles import (
    CAMERA_KEYS,
    MICROSCOPE_FPS,
    MICROSCOPE_ROI_KEY,
    RECORDED_CAMERA_KEYS,
    STANDARD_CAMERA_KEYS,
    active_camera_keys,
    microscope_capture_fps,
    microscope_roi_enabled,
    recorded_camera_keys,
)
from backend.core.participation import participation, hardware_sides, source_sides
from backend.core.config import SettingsService
from backend.core.work_origin import require_current_work_origin
from backend.core.data_contract import (
    data_contract_metadata,
    dataset_side_to_hardware_side,
    hardware_to_dataset_motion,
    validate_data_contract,
)
from backend.core.force_config import (
    hal_force_config_payload, invalidate_changed_force_mappings, replay_tracking_limit_values, without_force_settings,
)
from backend.core.logging import LOG_SCHEMA_VERSION, LogService, PollingErrorLog, now_ms, stable_config_hash
from backend.core.loop_watchdog import LoopStallWatchdog
from backend.core.queued_log_handlers import install_queued_handlers, stop_queued_handlers
from backend.core.motion_safety import MotionSafetyToken
from backend.core.operator_view import hardware_side_for_operator_side
from backend.core.schemas import (
    ApiEnvelope,
    AppConfig,
    GripperCommandRequest,
    ManualAxisMoveRequest,
    HardwareHomeRequest,
    WorkOriginReturnRequest,
    SettingsCommandRequest,
    SnapshotCreateRequest,
    SnapshotScope,
)
from backend.core.units import motion_pulse_per_unit, pulses_to_ui_state
from backend.hal_client.client import HalClient, HalHealth, TestHalClient
from backend.hal_client.dds_client import DdsHalClient
from backend.hal_client.dds_types import DEFAULT_DDS_DOMAIN_ID
from backend.services.command_service import (
    OriginContinuityConfirmationRequired,
    normalize_motion_axis_enabled,
    sample_after,
)
from backend.services.dataset_recorder import DatasetSaveError, RecordingBlocksOriginReturn
from backend.services.dataset_replay import DatasetReplayService
from backend.services.control_watchdog import ControlLeaseUnavailable, ControlWatchdog
from backend.services.gripper_backend import idle_gripper_feedback_payload, native_teleop_enabled
from backend.services.pico_network import PicoNetworkDetectionError, detect_pico_network
from backend.services.pico_teleop import teleop_source_kind
from backend.services.policy_bridge import build_policy_action_plan, lerobot_motion_from_ui, lerobot_state_from_ui
from backend.services.policy_gripper_observation import PolicyGripperObservation, PolicyGripperFeedbackUnavailable
from backend.services.teleop_mapping import SideName


def envelope(data: dict[str, Any] | None = None) -> ApiEnvelope:
    # 统一 API 响应外壳，便于前端按 ok/data/ts 的固定结构处理结果。
    return ApiEnvelope(ok=True, data=data or {}, ts=now_ms())


AXIS_NAMES = ("X", "Y", "Z", "Roll", "Pitch", "Yaw")
BACKEND_STARTED_AT = time.time()
TELEOP_GRAVITY_SCALE_DEFAULTS = {"left": 0.45, "right": 1.0}
REQUIRED_HAL_CAPABILITIES = ("force_calibration_state_v1",)


def hal_capability_status(health: Any) -> dict[str, Any]:
    """仅诊断自检能力；缺失字段或版本号不能被当作已经实现该能力。"""
    reported = getattr(health, "capabilities", None)
    capabilities = [item for item in reported if isinstance(item, str)] if isinstance(reported, list) else []
    missing = [item for item in REQUIRED_HAL_CAPABILITIES if item not in capabilities]
    return {
        "compatible": not missing,
        "required": list(REQUIRED_HAL_CAPABILITIES),
        "reported": capabilities,
        "missing": missing,
        "message": (
            "HAL capability check passed"
            if not missing
            else "HAL 未报告力校准状态能力；请核实对应实现与配套构建，版本号不能代替能力声明"
        ),
    }


def teleop_gravity_scale(teleop: dict[str, Any], side: str) -> float:
    fallback = TELEOP_GRAVITY_SCALE_DEFAULTS[side]
    try:
        scale = float(teleop.get(f"{side}GravityScale", fallback))
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(scale):
        return fallback
    return max(0.0, min(1.0, scale))


def _file_sha256(path: Path) -> str | None:
    if not path.exists():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _binary_pair_deployment_status(build_dir: Path, stem: str) -> dict[str, Any]:
    deployed = build_dir / f"{stem}.exe"
    next_binary = build_dir / f"{stem}.next.exe"
    deployed_hash = _file_sha256(deployed)
    next_hash = _file_sha256(next_binary)
    pending_next = next_hash is not None and deployed_hash != next_hash
    return {
        "deployedPath": str(deployed),
        "nextPath": str(next_binary),
        "deployedExists": deployed.exists(),
        "nextExists": next_binary.exists(),
        "deployedSha256": deployed_hash,
        "nextSha256": next_hash,
        "pendingNext": pending_next,
    }


def hal_deployment_status(repo_root: Path | None = None) -> dict[str, Any]:
    repo = repo_root or Path(__file__).resolve().parent.parent
    build_dir = repo / "hal" / "build"
    components = {
        "HalServer": _binary_pair_deployment_status(build_dir, "HalServer"),
        "JodellGripperWorker": _binary_pair_deployment_status(build_dir, "JodellGripperWorker"),
    }
    pending = [
        f"{name}.next.exe differs from {name}.exe"
        for name, status in components.items()
        if status["pendingNext"]
    ]
    return {
        "buildDir": str(build_dir),
        "restartRequired": bool(pending),
        "components": components,
        "message": "; ".join(pending) if pending else "HAL build artifacts are deployed",
    }


def backend_deployment_status(
    repo_root: Path | None = None,
    *,
    started_at: float | None = None,
) -> dict[str, Any]:
    repo = repo_root or Path(__file__).resolve().parent.parent
    backend_dir = repo / "backend"
    process_started_at = BACKEND_STARTED_AT if started_at is None else float(started_at)
    latest_path: Path | None = None
    latest_mtime = 0.0
    excluded_parts = {".venv", "__pycache__", "runtime", "tests"}
    if backend_dir.exists():
        # 遍历时剪掉排除目录；先 rglob 再过滤会扫完 .venv/runtime 上万个文件（约 1 s 纯 Python，抢 GIL）。
        for dirpath, dirnames, filenames in os.walk(backend_dir):
            dirnames[:] = [name for name in dirnames if name not in excluded_parts]
            for filename in filenames:
                if not filename.endswith(".py"):
                    continue
                source_path = Path(dirpath) / filename
                try:
                    mtime = source_path.stat().st_mtime
                except OSError:
                    continue
                if mtime > latest_mtime:
                    latest_mtime = mtime
                    latest_path = source_path
    native_status = _backend_native_deployment_status(backend_dir)
    source_restart_required = latest_mtime > process_started_at + 1.0
    fastdds_status = native_status.get("fastddsBinding", {})
    restart_required = source_restart_required or bool(
        isinstance(fastdds_status, dict)
        and (fastdds_status.get("rebuildRequired", False) or fastdds_status.get("pendingNext", False))
    )
    messages: list[str] = []
    if source_restart_required:
        messages.append(f"Backend source changed after process start; restart backend ({latest_path})")
    if isinstance(fastdds_status, dict) and bool(fastdds_status.get("rebuildRequired", False)):
        messages.append(str(fastdds_status.get("message", "Fast-DDS binding requires rebuild")))
    elif isinstance(fastdds_status, dict) and bool(fastdds_status.get("pendingNext", False)):
        messages.append(str(fastdds_status.get("message", "Fast-DDS binding requires deployment")))
    return {
        "backendDir": str(backend_dir),
        "startedAt": process_started_at,
        "latestMtime": latest_mtime if latest_path is not None else None,
        "latestPath": str(latest_path) if latest_path is not None else None,
        "native": native_status,
        "restartRequired": restart_required,
        "message": "; ".join(messages) if messages else "Backend source is current for this process",
    }


def _backend_native_deployment_status(backend_dir: Path) -> dict[str, Any]:
    native_dir = backend_dir / "native"
    source = native_dir / "appstation_fastdds_transport.cpp"
    dll = native_dir / "build" / "appstation_fastdds_transport.dll"
    next_dll = native_dir / "build" / "appstation_fastdds_transport.next.dll"
    source_mtime = source.stat().st_mtime if source.exists() else None
    dll_mtime = dll.stat().st_mtime if dll.exists() else None
    next_dll_mtime = next_dll.stat().st_mtime if next_dll.exists() else None
    dll_hash = _file_sha256(dll)
    next_dll_hash = _file_sha256(next_dll)
    pending_next = next_dll_hash is not None and dll_hash != next_dll_hash
    latest_build_mtime = max(dll_mtime or 0.0, next_dll_mtime or 0.0)
    rebuild_required = source.exists() and (source_mtime or 0.0) > latest_build_mtime + 1.0
    if rebuild_required:
        message = "Fast-DDS binding source changed after DLL build; rebuild backend native transport and restart backend"
    elif pending_next:
        message = "Fast-DDS binding next DLL differs from deployed DLL; restart backend after deploying next DLL"
    else:
        message = "Fast-DDS binding DLL is current"
    return {
        "fastddsBinding": {
            "sourcePath": str(source),
            "dllPath": str(dll),
            "nextDllPath": str(next_dll),
            "sourceExists": source.exists(),
            "dllExists": dll.exists(),
            "nextDllExists": next_dll.exists(),
            "sourceMtime": source_mtime,
            "dllMtime": dll_mtime,
            "nextDllMtime": next_dll_mtime,
            "dllSha256": dll_hash,
            "nextDllSha256": next_dll_hash,
            "pendingNext": pending_next,
            "rebuildRequired": rebuild_required,
            "message": message,
        }
    }


def emit_session_start_log(logs: LogService, settings: SettingsService, config: dict[str, Any]) -> None:
    hal_config = config.get("hal", {}) if isinstance(config.get("hal"), dict) else {}
    logs.event(
        "[BACKEND]",
        "INFO",
        "session_start",
        component="BACKEND",
        exe="python",
        cwd=str(Path.cwd()),
        appDir=str(Path(__file__).resolve().parents[1]),
        configPath=str(settings.config_path),
        configHash=stable_config_hash(config),
        logSchemaVersion=LOG_SCHEMA_VERSION,
        opencvVersion="python-package",
        e2eBackendDetected=bool(hal_config.get("baseUrl")),
        backendUrl=str(hal_config.get("baseUrl", "")),
    )


def emit_axis_config_snapshot_logs(logs: LogService, settings: SettingsService, config: dict[str, Any]) -> None:
    motion = config.get("motion", {}) if isinstance(config.get("motion"), dict) else {}
    teleop = config.get("teleop", {}) if isinstance(config.get("teleop"), dict) else {}
    kinematics = motion.get("kinematics", {}) if isinstance(motion.get("kinematics"), dict) else {}
    origin = motion.get("origin", {}) if isinstance(motion.get("origin"), dict) else {}
    pulses = motion_pulse_per_unit(config)
    config_hash = stable_config_hash(config)
    swap_channels = bool(teleop.get("swapTeleopChannels", False))
    for side, offset in (("left", 0), ("right", 6)):
        source_side = ("right" if side == "left" else "left") if swap_channels else side
        profile = motion.get(f"{side}Profile", {})
        limits = motion.get(f"{side}SoftLimits", {})
        card = motion.get(f"{side}CardNo", 1 if side == "left" else 0)
        axis_map = kinematics.get(f"{side}PhysicalAxis", kinematics.get(f"{side}AxisMap", list(range(6))))
        source_impulse = teleop.get(f"{source_side}ImpulseCoeff", [0] * 6)
        target_impulse = teleop.get(f"{side}ImpulseCoeff", [0] * 6)
        direction = teleop.get(f"{side}DirectionSign", [1] * 6)
        origin_pulse = origin.get(f"{side}Pulse", [0] * 6)
        for index, axis_name in enumerate(AXIS_NAMES):
            group = "translation" if index < 3 else "rotation"
            group_profile = profile.get(group, {}) if isinstance(profile, dict) else {}
            axis_limits = limits.get(axis_name.lower(), {}) if isinstance(limits, dict) else {}
            logs.event(
                "[HAL]",
                "INFO",
                "axis_config_snapshot",
                component="MOTION",
                side=side,
                axisName=axis_name,
                logicalAxis=offset + index,
                card=card,
                physicalAxis=axis_map[index] if isinstance(axis_map, list) and len(axis_map) > index else index,
                pulsePerUnit=pulses[offset + index],
                sourceSide=source_side,
                impulseCoeff=(
                    source_impulse[index] if isinstance(source_impulse, list) and len(source_impulse) > index else 0
                ),
                targetImpulseCoeff=(
                    target_impulse[index] if isinstance(target_impulse, list) and len(target_impulse) > index else 0
                ),
                directionSign=direction[index] if isinstance(direction, list) and len(direction) > index else 1,
                softLimitMin=axis_limits.get("min", ""),
                softLimitMax=axis_limits.get("max", ""),
                originPulse=origin_pulse[index] if isinstance(origin_pulse, list) and len(origin_pulse) > index else 0,
                enabled=True,
                profileStartSpeed=group_profile.get("startSpeed", ""),
                profileMaxSpeed=group_profile.get("maxSpeed", ""),
                acc=group_profile.get("accTimeSec", ""),
                dec=group_profile.get("decTimeSec", ""),
                configPath=str(settings.config_path),
                configHash=config_hash,
            )


def emit_omega_device_logs(logs: LogService, config: dict[str, Any], hands: list[dict[str, Any]]) -> None:
    teleop = config.get("teleop", {}) if isinstance(config.get("teleop"), dict) else {}
    for hand in hands:
        side = str(hand.get("side", ""))
        if side not in {"left", "right"}:
            continue
        logs.event(
            "[HAL]",
            "DEBUG",
            "omega_device",
            component="TELEOP",
            rate_key=f"omega_device:{side}",
            rate_ms=1000,
            side=side,
            requestedId=teleop.get(f"{side}OpenId", ""),
            openRet=bool(hand.get("connected", False)),
            deviceId=hand.get("deviceId", ""),
            serial=hand.get("serial", ""),
            physicalConnected=bool(hand.get("connected", False)),
            logicalConnected=bool(teleop.get(f"{side}Connected", False)),
            leftHanded=hand.get("leftHanded"),
            gravityRet="unknown",
            expertModeRet="unknown",
            disconnectReason="" if bool(hand.get("connected", False)) else str(hand.get("message", "")),
        )


def mask_omega_state_for_logical_connection(state: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    # 物理设备可能仍然在线；这里按前端的逻辑连接开关隐藏未启用的手柄状态。
    masked = dict(state)
    hands = state.get("hands")
    if not isinstance(hands, list):
        return masked

    teleop_config = config.get("teleop", {})
    next_hands: list[dict[str, Any]] = []
    for item in hands:
        if not isinstance(item, dict):
            continue
        hand = dict(item)
        side = hand.get("side")
        logical_connected = bool(teleop_config.get(f"{side}Connected", False)) if side in {"left", "right"} else True
        if not logical_connected:
            hand.update(
                {
                    "connected": False,
                    "calibrated": False,
                    "pose": [0.0] * 6,
                    "clutchPressed": False,
                    "gripperPressed": False,
                    "gripperGapMm": None,
                    "lastReadOk": False,
                    "message": "logical teleop hand disconnected",
                }
            )
        next_hands.append(hand)
    masked["hands"] = next_hands
    return masked


def origin_side_pulses(origin: dict[str, Any], side: str) -> list[float] | None:
    key = "leftPulse" if side == "left" else "rightPulse"
    raw = origin.get(key)
    if not isinstance(raw, list) or len(raw) < 6:
        return None
    try:
        return [float(value) for value in raw[:6]]
    except (TypeError, ValueError):
        return None


def relative_motion_positions(
    config: dict[str, Any],
    positions: list[float],
    pulses: list[float] | None,
) -> list[float]:
    origin = config.get("motion", {}).get("origin", {})
    if not isinstance(origin, dict) or pulses is None or len(pulses) != 12:
        return positions
    next_positions = (list(positions) + [0.0] * 12)[:12]
    relative_pulses = list(pulses)
    left_origin = origin_side_pulses(origin, "left")
    right_origin = origin_side_pulses(origin, "right")
    left_valid = bool(origin.get("leftValid", origin.get("valid", False)))
    right_valid = bool(origin.get("rightValid", origin.get("valid", False)))
    if left_valid and left_origin is not None:
        relative_pulses[:6] = [float(pulses[index]) - left_origin[index] for index in range(6)]
    if right_valid and right_origin is not None:
        relative_pulses[6:12] = [float(pulses[index + 6]) - right_origin[index] for index in range(6)]
    if not left_valid and not right_valid:
        return next_positions
    relative_positions = pulses_to_ui_state(relative_pulses, config)
    if left_valid and left_origin is not None:
        next_positions[:6] = relative_positions[:6]
    if right_valid and right_origin is not None:
        next_positions[6:12] = relative_positions[6:12]
    return next_positions


def runtime_dir_from_env() -> Path:
    # 测试和本地运行可以通过环境变量隔离 runtime 数据目录。
    raw = os.environ.get("APPSTATION_RUNTIME_DIR")
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parent / "runtime"


# 阅读起点：在工厂调用时创建运行服务；仅导入本模块不会打开硬件或创建服务实例。
def create_app(runtime_dir: Path | None = None) -> FastAPI:
    app = FastAPI(title="AppStation Backend", version="0.1.0")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
        allow_origin_regex=r"https?://(127\.0\.0\.1|localhost|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}):\d+",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # 服务实例集中挂到 app.state，FastAPI 路由和 WebSocket 循环共享同一套运行时状态。
    active_runtime_dir = runtime_dir or runtime_dir_from_env()
    svc = create_services(active_runtime_dir, make_hal_client_fn=make_hal_client)
    startup_config = svc.startup_config
    logs = svc.logs
    settings = svc.settings
    hardware = svc.hardware
    telemetry = svc.telemetry
    hal = svc.hal
    teleop_mapper = svc.teleop_mapper
    pico_teleop = svc.pico_teleop
    gripper_router = svc.gripper_router
    commands = svc.commands
    recorder = svc.recorder
    stability = svc.stability
    policy = svc.policy
    replay = DatasetReplayService(svc)
    commands.set_origin_mutation_lock_checker(lambda: recorder.origin_mutation_locked() or replay.active)
    emit_session_start_log(logs, settings, startup_config)
    emit_axis_config_snapshot_logs(logs, settings, startup_config)

    app.state.services = svc
    app.state.logs = logs
    app.state.settings = settings
    app.state.telemetry = telemetry
    app.state.commands = commands
    app.state.hal = hal
    app.state.hardware = hardware
    app.state.gripper_router = gripper_router
    app.state.teleop_mapper = teleop_mapper
    app.state.pico_teleop = pico_teleop
    app.state.recorder = recorder
    app.state.stability = stability
    app.state.policy = policy
    app.state.replay = replay
    app.state.ws_clients = set()
    app.state.shutdown_task = None
    app.state.teleop_background_tasks = set()
    stability.set_ws_client_count_provider(lambda: len(app.state.ws_clients))

    async def handle_pico_episode_event(action_name: str) -> None:
        try:
            rec_status = await asyncio.to_thread(recorder.status)
            if not rec_status.get("active"):
                return
            if action_name == "save_success" and rec_status.get("recording"):
                await recorder.save_episode()
            elif action_name == "start" and not rec_status.get("recording") and rec_status.get("resetPending"):
                await recorder.skip_reset()
        except Exception as exc:  # noqa: BLE001
            logs.warning("[LEROBOT]", f"PICO-4 右手 A 键录制切换未执行: {exc}")

    async def handle_pico_return_home() -> None:
        try:
            cfg = await asyncio.to_thread(settings.get_config)
            if not bool(cfg.get("teleop", {}).get("pico", {}).get("allowBButtonReturnHome", False)):
                logs.info("[HAL]", "PICO-4 右手 B 键已触发回原点事件（默认安全禁用，可在设置中开启）")
                return
            recorder.require_work_origin_return_allowed()
            await commands.return_to_work_origin(WorkOriginReturnRequest(side="both"))
        except Exception as exc:  # noqa: BLE001
            logs.warning("[HAL]", f"PICO-4 右手 B 键回原点被安全门控拦截: {exc}")

    pico_teleop.set_callbacks(
        on_episode_event=handle_pico_episode_event,
        on_return_home=handle_pico_return_home,
    )

    def invalidate_control_session() -> None:
        policy.invalidate_pending_actions()
        commands.safety.interrupt(emergency=True)

    def control_motion_active() -> bool:
        # 回放、遥操作、策略执行、在途夹爪命令或任一运动操作进行中断开浏览器才急停；空闲断开只保持 HAL 租约。
        return (replay.active or commands.safety.operation_active() or commands.gripper_motion_inflight()
                or teleop_mapper.control_active() or pico_teleop.control_active() or policy.dispatch_active())

    async def control_axes_stationary() -> bool:
        # 只认检查开始后的新采样：读卡缓存可能早于刚下发的点动。新采样明确在动立即判运动，
        # 仅读取失败或尚无新样本时在 0.5 s 内重试；尚未确认停止的夹爪同样要新样本确认已停。
        requested_at = now_ms()
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            try:
                state = await hal.motion_state()
            except (RuntimeError, TimeoutError):
                state = None
            if isinstance(state, dict) and sample_after(state.get("timestamp_ms"), requested_at, now_ms()):
                moving = state.get("moving")
                if not (isinstance(moving, list) and len(moving) == 12 and all(value is False for value in moving)):
                    return False
                return time.monotonic() < deadline and await commands.wait_for_grippers_stopped(requested_at, deadline)
            await asyncio.sleep(0.02)
        return False

    control_watchdog = ControlWatchdog(
        hal, logs, invalidate_control_session, commands.emergency_stop,
        disconnect_grace_s=float(os.environ.get("APPSTATION_CONTROL_DISCONNECT_GRACE_SEC", "0")),
        motion_active=control_motion_active,
        axes_stationary=control_axes_stationary,
    )
    app.state.control_watchdog = control_watchdog
    commands.safety.readiness_check = control_watchdog.require_ready
    from backend.services.control_watchdog import request_control_session

    def log_api_error(request: Request, status_code: int, detail: Any) -> None:
        # 界面指令被拒或出错时，原因原先只回给前端弹窗，日志里看不到；这里统一记一条，响应内容不变。
        # GET 轮询（状态、位置、取图）不记，避免周期性失败刷屏；WebSocket 没有 method，也不记。
        method = request.scope.get("method", "")
        if method in ("", "GET"):
            return
        log = logs.error if status_code >= 500 else logs.warning
        log("[BACKEND]", f"api error {method} {request.url.path} -> {status_code}: {detail}")

    @app.exception_handler(ControlLeaseUnavailable)
    async def control_lease_error(request: Request, exc: ControlLeaseUnavailable):
        detail = {"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}
        log_api_error(request, 409, detail)
        return JSONResponse(status_code=409, content={"detail": detail})

    @app.exception_handler(StarletteHTTPException)
    async def logged_http_error(request: Request, exc: StarletteHTTPException):
        log_api_error(request, exc.status_code, exc.detail)
        return await http_exception_handler(request, exc)

    @app.exception_handler(RequestValidationError)
    async def logged_validation_error(request: Request, exc: RequestValidationError):
        log_api_error(request, 422, exc.errors())
        return await request_validation_exception_handler(request, exc)

    @app.exception_handler(Exception)
    async def logged_unhandled_error(request: Request, exc: Exception):
        log_api_error(request, 500, "".join(traceback.format_exception(exc)))
        return PlainTextResponse("Internal Server Error", status_code=500)

    @app.middleware("http")
    async def bind_control_session(request: Request, call_next):
        token = request_control_session.set(request.headers.get("X-Control-Session", ""))
        try:
            return await call_next(request)
        finally:
            request_control_session.reset(token)
    if isinstance(hal, DdsHalClient):
        hal.on_control_transport_fault = control_watchdog.trip

    def set_teleop_logical_connection(side: str, connected: bool) -> dict[str, Any]:
        # 逻辑连接状态写入配置，让页面刷新后仍能保留操作员显式选择。
        config = settings.get_config()
        config["teleop"][f"{side}Connected"] = connected
        return settings.save_config(config, emit_log=False)

    async def get_config_async() -> dict[str, Any]:
        return await asyncio.to_thread(settings.get_config)

    async def native_teleop_enabled_async() -> bool:
        return native_teleop_enabled(await get_config_async())

    def gripper_result_payload(result: Any) -> dict[str, Any]:
        payload = dict(result.__dict__)
        details = payload.get("details")
        if isinstance(details, dict) and bool(details.get("nativeManaged", False)):
            payload["nativeManaged"] = True
        return payload

    def teleop_target_side_for_source(side: SideName, config: dict[str, Any]) -> SideName:
        return side

    def teleop_hardware_side_for_operator_source(side: SideName, config: dict[str, Any]) -> SideName:
        teleop = config.get("teleop", {}) if isinstance(config.get("teleop"), dict) else {}
        if bool(teleop.get("swapTeleopChannels", False)):
            return hardware_side_for_operator_side(side)
        return side

    def validate_teleop_connect_ready(side: SideName, config: dict[str, Any]) -> None:
        if not native_teleop_enabled(config):
            return
        teleop = config.get("teleop", {}) if isinstance(config.get("teleop"), dict) else {}
        if not bool(teleop.get("homeBeforeStart", True)):
            return
        hardware_side = teleop_hardware_side_for_operator_source(side, config)
        origin = config.get("motion", {}).get("origin", {}) if isinstance(config.get("motion"), dict) else {}
        valid_key = "leftValid" if hardware_side == "left" else "rightValid"
        if isinstance(origin, dict) and bool(origin.get(valid_key, False)):
            return
        raise HTTPException(
            status_code=409,
            detail={
                "code": "WORK_ORIGIN_MISSING",
                "message": f"{hardware_side} motion work origin is not captured",
            },
        )

    async def require_teleop_hand_live(side: SideName) -> dict[str, Any]:
        try:
            health = await hal.health()
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail={
                "code": "OMEGA_HAND_NOT_READY", "message": f"HAL health unavailable: {exc}",
            }) from exc
        if health.mode != "real":
            return {"side": side, "connected": True, "lastReadOk": True}
        if not health.connected or not health.omega7_ok:
            raise HTTPException(
                status_code=409,
                detail={"code": "OMEGA_HAND_NOT_READY", "message": health.message or "Omega.7 HAL is not ready"},
            )
        try:
            state = await hal.omega_state()
        except RuntimeError as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "OMEGA_HAND_NOT_READY", "message": f"Omega.7 state unavailable: {exc}"},
            ) from exc
        hands = state.get("hands")
        hand = (
            next((item for item in hands if isinstance(item, dict) and item.get("side") == side), None)
            if isinstance(hands, list)
            else None
        )
        if not isinstance(hand, dict) or not bool(hand.get("connected")) or not bool(hand.get("lastReadOk")):
            message = str(hand.get("message", "")) if isinstance(hand, dict) else "hand not reported by HAL"
            raise HTTPException(
                status_code=409,
                detail={"code": "OMEGA_HAND_NOT_READY", "message": f"{side} Omega.7 is not live/readable: {message}"},
            )
        return hand

    async def require_teleop_motion_already_enabled(side: SideName, config: dict[str, Any]) -> None:
        try:
            health = await hal.health()
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail={
                "code": "MOTION_STATE_UNAVAILABLE", "message": f"HAL health unavailable: {exc}",
            }) from exc
        if health.mode != "real":
            return
        try:
            state = await hal.motion_state()
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail={
                "code": "MOTION_STATE_UNAVAILABLE", "message": f"motion state unavailable: {exc}",
            }) from exc
        hardware_side = teleop_hardware_side_for_operator_source(side, config)
        if bool(state.get("estop_active")):
            raise HTTPException(
                status_code=409,
                detail={"code": "SAFETY_STOP_ACTIVE", "message": "acknowledge safety before teleop connect"},
            )
        stamp = state.get("timestamp_ms")
        if (
            not isinstance(stamp, (int, float))
            or not math.isfinite(stamp)
            or not -100 <= now_ms() - stamp <= 500
        ):
            raise HTTPException(
                status_code=409,
                detail={"code": "MOTION_STATE_STALE", "message": "fresh controller motion sample is required before teleop connect"},
            )
        enabled = state.get("enabled")
        offset = 0 if hardware_side == "left" else 6
        if not isinstance(enabled, list) or len(enabled) != 12 or not all(value is True for value in enabled[offset:offset + 6]):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "MOTION_SIDE_NOT_ENABLED",
                    "message": f"{hardware_side} motion side must be explicitly servo-enabled before teleop connect",
                },
            )

    def schedule_teleop_background(coro: Any, label: str) -> None:
        task = asyncio.create_task(coro, name=label)
        app.state.teleop_background_tasks.add(task)

        def _cleanup(done: asyncio.Task[Any]) -> None:
            app.state.teleop_background_tasks.discard(done)
            if done.cancelled():
                return
            try:
                done.result()
            except Exception as exc:  # noqa: BLE001
                logs.error("[HAL]", f"{label} failed: {exc}")

        task.add_done_callback(_cleanup)

    async def sync_teleop_logical_connection(
        side: SideName,
        connected: bool,
        config: dict[str, Any] | None = None,
        safety_token: MotionSafetyToken | None = None,
    ) -> None:
        safety_token = safety_token if safety_token is not None else commands.safety.capture()
        config = config if config is not None else await get_config_async()
        teleop_config = config.get("teleop", {}) if isinstance(config.get("teleop"), dict) else {}
        hardware_side = teleop_hardware_side_for_operator_source(side, config)
        if connected:
            commands.safety.check(safety_token)
            if isinstance(teleop_config, dict):
                try:
                    await hal.command(
                        "omega7.gravity_compensation",
                        {
                            "leftEnabled": bool(teleop_config.get("leftGravityCompensation", True)),
                            "rightEnabled": bool(teleop_config.get("rightGravityCompensation", True)),
                            "leftScale": teleop_gravity_scale(teleop_config, "left"),
                            "rightScale": teleop_gravity_scale(teleop_config, "right"),
                        },
                    )
                except RuntimeError as exc:
                    logs.warning("[HAL]", f"Omega.7 force output apply failed: {exc}")
            commands.safety.check(safety_token)
            await teleop_mapper.start("teleop-connect", pre_home=False, home_side=hardware_side)
            logs.info("[HAL]", f"{side} Omega.7 logical connect background sync completed")
            return

        try:
            await commands.stop_motion_side(hardware_side)
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            logs.error("[HAL]", f"teleop disconnect stop mapped {hardware_side} failed: {exc}")
        if not bool(teleop_config.get("leftConnected", False)) and not bool(teleop_config.get("rightConnected", False)):
            await teleop_mapper.stop("teleop-connect")
            await restore_idle_gripper_sampling(config)
            logs.info("[HAL]", f"{side} Omega.7 logical disconnect background stop completed")
            return
        if native_teleop_enabled(config):
            # 本次断连已停止该侧；仅允许未被另一侧停止或全局急停打断的剩余来源恢复。
            commands.safety.check(safety_token, ignore_side=hardware_side)
            await teleop_mapper.start("teleop-connect", pre_home=False)
        logs.info("[HAL]", f"{side} Omega.7 logical disconnect background refresh completed")

    async def omega7_serial_status(config: dict[str, Any], hal_health: Any | None = None) -> dict[str, Any]:
        health_state = hal_health or await hal.health()
        teleop = config.get("teleop", {}) if isinstance(config.get("teleop"), dict) else {}
        requested_ids = {
            "left": int(teleop.get("leftOpenId", 0)),
            "right": int(teleop.get("rightOpenId", 1)),
        }
        if not health_state.connected:
            return {
                "ok": False,
                "message": "HAL unavailable; Omega.7 cannot be identified",
                "hands": [],
                "requestedIds": requested_ids,
            }
        if not health_state.omega7_ok:
            return {
                "ok": False,
                "message": health_state.message or "HAL reports omega7_ok=false",
                "hands": [],
                "requestedIds": requested_ids,
            }
        try:
            omega_state = await hal.omega_state()
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            return {
                "ok": False,
                "message": f"Omega.7 state read failed: {exc}",
                "hands": [],
                "requestedIds": requested_ids,
            }
        raw_hands = omega_state.get("hands")
        hands: list[dict[str, Any]] = []
        if isinstance(raw_hands, list):
            for side in ("left", "right"):
                hand = next(
                    (
                        item
                        for item in raw_hands
                        if isinstance(item, dict) and item.get("side") == side
                    ),
                    None,
                )
                hands.append(
                    {
                        "side": side,
                        "requestedId": requested_ids[side],
                        "connected": bool(hand.get("connected", False)) if isinstance(hand, dict) else False,
                        "lastReadOk": bool(hand.get("lastReadOk", False)) if isinstance(hand, dict) else False,
                        "deviceId": hand.get("deviceId", "") if isinstance(hand, dict) else "",
                        "serial": hand.get("serial", "") if isinstance(hand, dict) else "",
                        "leftHanded": hand.get("leftHanded") if isinstance(hand, dict) else None,
                        "message": str(hand.get("message", "")) if isinstance(hand, dict) else "not reported by HAL",
                    }
                )
        ok = len(hands) == 2 and all(bool(hand["connected"]) and bool(hand["lastReadOk"]) for hand in hands)
        return {
            "ok": ok,
            "message": "Omega.7 devices recognized by HAL" if ok else "Omega.7 device identity incomplete",
            "hands": hands,
            "requestedIds": requested_ids,
        }

    async def require_hardware_recognized(
        source: str,
        *,
        require_camera: bool,
        require_gripper: bool = True,
        selected: dict | None = None,
    ) -> None:
        config = await get_config_async()
        hal_health = await hal.health()
        if hal_health.mode != "real":
            return
        failures: list[str] = []
        if not hal_health.connected:
            failures.append(hal_health.message or "HAL unavailable")
        elif not hal_health.ltdmc_ok:
            failures.append("HAL motion controller ltdmc_ok=false")

        if teleop_source_kind(config) == "omega7":
            omega_status = await omega7_serial_status(config, hal_health)
            if selected:
                hands = omega_status.get("hands", [])
                for side in source_sides(config, selected):
                    hand = next((h for h in hands if h.get("side") == side), {})
                    if not hand.get("connected") or not hand.get("lastReadOk"):
                        failures.append(f"参与采集的 {side} 主手不可用")
            elif not bool(omega_status.get("ok", False)):
                failures.append(str(omega_status.get("message") or "Omega.7 devices not recognized"))

        # 录制不依赖 PICO；ADB 外部脚本不能拖住启动请求并触发控制请求超时。
        hardware_status = await asyncio.to_thread(hardware.status, include_gripper=False, include_pico=False)
        camera_status = hardware_status.get("camera", {})
        if require_camera and (
            not isinstance(camera_status, dict) or not bool(camera_status.get("ok", False))
        ):
            failures.append(
                str(camera_status.get("message") if isinstance(camera_status, dict) else "cameras not ready")
            )
        if require_gripper:
            gripper_status = await gripper_router.status(config)
            if selected:
                sides = gripper_status.get("sides", {})
                if any(sides.get(side, {}).get("ok") is False for side in hardware_sides(selected, "grippers")):
                    failures.append("参与采集的夹爪状态异常")
            elif not isinstance(gripper_status, dict) or not bool(gripper_status.get("ok", False)):
                failures.append(
                    str(
                        gripper_status.get("message")
                        if isinstance(gripper_status, dict)
                        else "gripper serial not ready"
                    )
                )
        if failures:
            message = "; ".join(item for item in failures if item)
            logs.error("[BACKEND]", f"{source} precheck failed: {message}")
            raise HTTPException(
                status_code=503,
                detail={"code": "HARDWARE_PRECHECK_FAILED", "message": message},
            )

    async def stop_aux_native_teleop_sources(reason: str) -> None:
        if not await native_teleop_enabled_async():
            return
        for source in ("teleop-connect", "manual-gripper"):
            try:
                await teleop_mapper.stop(source, restart_remaining=False)
            except RuntimeError as exc:
                logs.error("[HAL]", f"{reason} native teleop source release failed source={source}: {exc}")
                raise

    async def release_runtime_handles(reason: str) -> dict[str, Any]:
        commands.safety.interrupt()
        policy.invalidate_pending_actions()
        released_grippers: list[str] = []
        gripper_errors: dict[str, str] = {}
        teleop_errors: dict[str, str] = {}
        for side in ("left", "right"):
            try:
                await commands.gripper_command(GripperCommandRequest(side=side, command="disable"))
                released_grippers.append(side)
            except RuntimeError as exc:
                gripper_errors[side] = str(exc)
                logs.error("[GRIPPER]", f"{side} gripper close-release failed: {exc}")
            await asyncio.to_thread(set_teleop_logical_connection, side, False)
        config = await get_config_async()
        config["gripper"]["leftEnabled"] = False
        config["gripper"]["rightEnabled"] = False
        await asyncio.to_thread(settings.save_config, config, emit_log=False)
        for source in ("teleop-connect", "recording", "manual-gripper"):
            try:
                await teleop_mapper.stop(source, restart_remaining=False)
            except RuntimeError as exc:
                teleop_errors[source] = str(exc)
                logs.error("[HAL]", f"teleop close-release failed source={source}: {exc}")
        try:
            await pico_teleop.stop(force=True)
        except Exception as exc:  # noqa: BLE001
            teleop_errors["pico"] = str(exc)
            logs.error("[HAL]", f"PICO teleop close-release failed: {exc}")
        logs.warning("[BACKEND]", f"runtime handles released: {reason}")
        return {
            "releasedGrippers": released_grippers,
            "gripperErrors": gripper_errors,
            "teleopErrors": teleop_errors,
            "teleopConnected": {"left": False, "right": False},
        }

    async def delayed_runtime_shutdown(reason: str) -> None:
        # 浏览器关闭后延迟停栈，给快速刷新或 WebSocket 重连留出缓冲时间。
        delay_sec = float(os.environ.get("APPSTATION_CLOSE_SHUTDOWN_DELAY_SEC", "5"))
        await asyncio.sleep(delay_sec)
        active_clients = len(app.state.ws_clients)
        if active_clients > 0:
            logs.info("[BACKEND]", f"runtime shutdown skipped; active WebSocket clients={active_clients}")
            return
        repo = Path(__file__).resolve().parent.parent
        stop_script = repo / "scripts" / "stop-stack.ps1"
        if not stop_script.exists():
            logs.error("[BACKEND]", f"runtime shutdown failed; missing {stop_script}")
            return
        logs.warning("[BACKEND]", f"runtime shutdown requested: {reason}")
        subprocess.Popen(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(stop_script),
            ],
            cwd=repo,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    @app.on_event("startup")
    async def move_server_logging_off_loop() -> None:
        # uvicorn 已在创建应用前配置好处理器；启动时接管，关闭步骤排在最后并还原。
        installed = install_queued_handlers()

        async def restore() -> None:
            stop_queued_handlers(installed)

        app.router.on_shutdown.append(restore)

    @app.on_event("startup")
    async def start_loop_stall_watchdog() -> None:
        # 只读诊断：事件循环卡顿超过 0.25 s 时把各线程调用栈写入 logs/loop_stalls.log；设为 0 关闭。
        if os.environ.get("APPSTATION_LOOP_WATCHDOG", "1") == "0":
            return
        watchdog = LoopStallWatchdog(active_runtime_dir / "logs" / "loop_stalls.log")
        watchdog.start(asyncio.get_running_loop())
        app.state.loop_stall_watchdog = watchdog
        # 启动时才登记，排在全部关闭步骤之后，不改变原有关闭顺序。
        app.router.on_shutdown.append(watchdog.stop)

    @app.on_event("startup")
    async def prepare_recording_runtime() -> None:
        # Uvicorn 在全部 startup 完成后才接受控制 WS，避免操作中首次加载 Torch/LeRobot。
        await recorder.prepare_native_runtime(await get_config_async())

    async def restore_idle_gripper_sampling(config: dict[str, Any], *, check_status: bool = False) -> None:
        if gripper_router.is_pgea(config):
            # PGEA-2-10-O-S 由 Python 后台串口线程管理，不向 HAL 下发 Jodell worker 采样命令。
            if _real_hardware_mode(config) and gripper_router.pgea_service is not None:
                try:
                    await asyncio.to_thread(gripper_router.pgea_service.ensure_started, config)
                except Exception as exc:  # noqa: BLE001
                    logs.warning("[GRIPPER]", f"PGEA startup sampling unavailable: {exc}")
            return
        gripper = config.get("gripper", {})
        if not (_real_hardware_mode(config) and native_teleop_enabled(config)
                and gripper.get("workerTransport") in ("dll", "modbus") and gripper.get("processWorkersEnabled", True)):
            return
        payload = idle_gripper_feedback_payload(config)
        try:
            if check_status:
                # 上次保存的主手连接可跨后端重启；以 HAL 当前三种工作状态决定是否恢复只读采样。
                status = (await hal.command("teleop.native.status", {})).get("response", {})
                busy_flags = ("running", "gripperCommandWorkerRunning", "gripperFeedbackSampling")
                if not isinstance(status, dict) or any(status.get(key) is not False for key in busy_flags):
                    return
            # HAL 在遥操作或回放运行时会拒绝切换为只读模式。
            await hal.command("gripper.feedback.configure", payload)
        except RuntimeError as exc:
            logs.warning("[GRIPPER]", f"idle feedback sampling unavailable: {exc}")

    @app.on_event("startup")
    async def reconcile_startup_hal_state() -> None:
        config = await get_config_async()
        teleop = config.get("teleop", {}) if isinstance(config.get("teleop"), dict) else {}
        if not native_teleop_enabled(config):
            return
        saved_connection = bool(teleop.get("leftConnected") or teleop.get("rightConnected"))
        if not saved_connection:
            try:
                await hal.command("teleop.native.stop", {})
                await teleop_mapper.stop("teleop-connect")
                logs.info("[HAL]", "startup cleared stale HAL-native teleop controller")
            except RuntimeError as exc:
                logs.warning("[HAL]", f"startup stale HAL-native teleop cleanup skipped: {exc}")
                return
        await restore_idle_gripper_sampling(config, check_status=saved_connection)

    @app.on_event("shutdown")
    async def shutdown_runtime_services() -> None:
        try:
            await replay.stop(emergency=True)
        except Exception as exc:
            logs.error("[HAL]", f"shutdown replay stop unconfirmed: {exc}")
        await control_watchdog.close()
        try:
            record_status = await asyncio.to_thread(recorder.status)
            if record_status.get("active") or record_status.get("recording"):
                await recorder.finish_session()
        except Exception as exc:  # noqa: BLE001
            logs.error("[LEROBOT]", f"shutdown record session finish failed: {exc}")

        tasks = set(app.state.teleop_background_tasks)
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logs.error("[HAL]", f"shutdown background task cleanup failed: {exc}")
        app.state.teleop_background_tasks.clear()
        # 单个模块释放失败不能跳过其余资源，尤其是 PICO 线程、PGEA 串口线程与遥测线程池。
        try:
            await pico_teleop.shutdown()
        except Exception as exc:
            logs.error("[HAL]", f"shutdown PICO teleop cleanup failed: {exc}")
        try:
            await gripper_router.stop()
        except Exception as exc:
            logs.error("[GRIPPER]", f"shutdown gripper cleanup failed: {exc}")
        for label, cleanup in (("camera", hardware.cameras.close_all), ("telemetry", telemetry.shutdown)):
            try:
                await asyncio.to_thread(cleanup)
            except Exception as exc:
                logs.error("[BACKEND]", f"shutdown {label} cleanup failed: {exc}")
        if isinstance(hal, DdsHalClient):
            try:
                await hal.aclose()
            except Exception as exc:
                logs.error("[HAL]", f"shutdown DDS transport cleanup failed: {exc}")

    # 查询后端、HAL 与硬件健康状态。
    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        hal_health = await hal.health()
        health_config = await get_config_async()
        hardware_status = await asyncio.to_thread(hardware.status, include_gripper=False)
        hardware_status["gripper"] = await gripper_router.status(health_config)
        hardware_status["omega7"] = await omega7_serial_status(health_config, hal_health)
        hardware_status["picoTeleop"] = pico_teleop.status(health_config)
        runtime_status = {
            "backendDeployment": await asyncio.to_thread(backend_deployment_status),
            "halDeployment": await asyncio.to_thread(hal_deployment_status),
        }
        return {
            "ok": True,
            "backend": "running",
            "mode": hal_health.mode,
            "hal": {**hal_health.__dict__, "capabilityCheck": hal_capability_status(hal_health)},
            "hardware": hardware_status,
            "runtime": runtime_status,
            "ts": now_ms(),
        }

    # 查询当前硬件连接与设备状态。
    @app.get("/api/hardware/status")
    async def hardware_status() -> dict[str, Any]:
        config = await get_config_async()
        status = await asyncio.to_thread(hardware.status, include_gripper=False)
        status["gripper"] = await gripper_router.status(config)
        status["omega7"] = await omega7_serial_status(config)
        status["picoTeleop"] = pico_teleop.status(config)
        status["runtime"] = {
            "backendDeployment": await asyncio.to_thread(backend_deployment_status),
            "halDeployment": await asyncio.to_thread(hal_deployment_status),
        }
        return status

    # 获取当前应用配置。
    @app.get("/api/settings")
    async def get_settings() -> dict[str, Any]:
        return await get_config_async()

    settings_write_lock = asyncio.Lock()

    async def single_settings_writer():
        # 读取基线、下发 HAL 和保存必须是同一次设置操作，以免使用过期的矩阵标定。
        if settings_write_lock.locked():
            raise HTTPException(status_code=409, detail={"message": "已有配置正在应用，请稍后重试"})
        async with settings_write_lock:
            yield

    @contextlib.asynccontextmanager
    async def configuration_change(current, candidate, *, force_apply=False, confirm_side=None):
        if replay.active and replay_tracking_limit_values(current.get("safety")) != replay_tracking_limit_values(candidate.get("safety")):
            raise HTTPException(status_code=409, detail={"message": "请先结束回放，再修改跟踪偏差停机阈值"})
        invalidate_changed_force_mappings(current, candidate, confirm_side=confirm_side)
        if any(current.get("cameras", {}).get(key) != candidate.get("cameras", {}).get(key)
               for key in (
                   "microscopeEnabled",
                   "microscopeIdentity",
                   "microscopeCaptureFps",
                   "microscopeSaveSize",
                   "microscopeRoiEnabled",
                   "microscopeRoiSize",
                   "microscopeRoiCenter",
               )) and recorder.camera_configuration_busy():
            raise HTTPException(status_code=409, detail={"message": "请先结束录制会话再修改显微相机"})
        if current.get("cameras") != candidate.get("cameras"):
            profiles = candidate.get("cameras", {}).get("lensIntrinsics", {})
            if not isinstance(profiles, dict) or profiles.keys() - set(STANDARD_CAMERA_KEYS):
                raise ValueError("镜头内参只支持 global、wrist_left、wrist_right")
            try:
                for camera in profiles:
                    lens_geometry(candidate, camera)
            except RuntimeError as exc:
                raise ValueError(str(exc)) from exc
            if profiles != current.get("cameras", {}).get("lensIntrinsics", {}) and recorder.camera_configuration_busy():
                raise HTTPException(status_code=409, detail={"message": "请先结束录制会话，再修改镜头去畸变参数"})
        # 力阈值存放在 safety：按实际下发 HAL 的力配置判断，单改阈值也要经过租约、互斥和录制检查。
        force_only = without_force_settings(current) == without_force_settings(candidate)
        force_payload_changed = hal_force_config_payload(current) != hal_force_config_payload(candidate)
        recovering_force = commands.safety.latched and force_only
        protected = force_apply or force_payload_changed or any(
            current.get(key) != candidate.get(key) for key in ("motion", "force", "teleop", "gripper", "auto", "hal"))
        if not protected and not recovering_force:
            yield (lambda: None), None
            return
        token = commands.safety.capture()

        def check_configuration() -> None:
            if not recovering_force:
                commands.safety.check(token)
                return
            # 只为停机后的力传感器修复开放入口，租约与停止代际仍须持续有效。
            control_watchdog.require_ack_ready()
            commands.safety.check_force_recovery_generation(token)
            commands._ensure_origin_mutation_allowed()
            automatic = policy.auto_status(current)
            if automatic["running"] or automatic["queueDepth"]:
                raise RuntimeError("force configuration recovery requires automatic execution and queued actions stopped")
            teleop = teleop_mapper.status(current)
            if any(teleop[key] for key in ("armed", "running", "transitioning", "sources")) or pico_teleop.control_active():
                raise RuntimeError("force configuration recovery requires all teleop sources stopped")

        check_configuration()
        with commands.safety.operation():
            commands._ensure_origin_mutation_allowed()
            state = await hal.motion_state()
            commands.require_stationary_motion(state)
            # 伺服是否须断开由 HAL 按改动类型判定：阈值热更新只要求静止，采集重配置要求断使能。
            check_configuration()
            # 落盘线程只核验代际；租约、活动状态和资源互斥保留在请求上下文。
            before_commit = (lambda: commands.safety.check_force_recovery_generation(token)) if recovering_force else None
            yield check_configuration, before_commit
            check_configuration()

    # 保存新的应用配置。
    @app.put("/api/settings", dependencies=[Depends(single_settings_writer)])
    async def put_settings(config: AppConfig, confirmMappingSide: Literal["left", "right"] | None = None) -> dict[str, Any]:
        try:
            current = await get_config_async()
            candidate = config.model_dump(mode="json")
            async with configuration_change(current, candidate, confirm_side=confirmMappingSide) as (check_configuration, before_commit):
                if before_commit is not None or hal_force_config_payload(current) != hal_force_config_payload(candidate):
                    await hal.command("force.configure", hal_force_config_payload(candidate))
                check_configuration()
                save_options = {"before_commit": before_commit} if before_commit is not None else {}
                if confirmMappingSide is not None:
                    save_options["confirm_mapping_side"] = confirmMappingSide
                saved = await asyncio.to_thread(settings.save_config, candidate, **save_options)
                pico_teleop.reconfigure_from_config(saved)
                return saved
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "VALIDATION_ERROR", "message": str(exc)},
            ) from exc
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "HAL_REJECTED", "message": str(exc)},
            ) from exc

    # 应用传入配置或重新应用当前配置。
    @app.post("/api/settings/apply", dependencies=[Depends(single_settings_writer)])
    async def apply_settings(config: AppConfig | None = None) -> ApiEnvelope:
        try:
            current = await get_config_async()
            candidate = (
                config.model_dump(mode="json")
                if config is not None
                else current
            )
            async with configuration_change(current, candidate, force_apply=config is None) as (check_configuration, before_commit):
                current_force_payload = hal_force_config_payload(current)
                candidate_force_payload = hal_force_config_payload(candidate)
                if before_commit is not None or config is None or current_force_payload != candidate_force_payload:
                    await hal.command("force.configure", candidate_force_payload)
                check_configuration()
                save_options = {"before_commit": before_commit} if before_commit is not None else {}
                active = await asyncio.to_thread(
                    settings.apply_config,
                    candidate,
                    **save_options,
                )
                pico_teleop.reconfigure_from_config(active)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "VALIDATION_ERROR", "message": str(exc)}) from exc
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail={"code": "HAL_REJECTED", "message": str(exc)}) from exc
        return envelope({"config": active})

    # 列出配置快照。
    @app.get("/api/settings/snapshots")
    async def list_snapshots(scope: Annotated[SnapshotScope | None, Query()] = None) -> list[dict[str, Any]]:
        return await asyncio.to_thread(settings.list_snapshots, scope)

    # 创建配置快照。
    @app.post("/api/settings/snapshots")
    async def create_snapshot(request: SnapshotCreateRequest) -> ApiEnvelope:
        snapshot = await asyncio.to_thread(settings.create_snapshot, request)
        snapshots = await asyncio.to_thread(settings.list_snapshots, request.scope)
        return envelope({"snapshot": snapshot, "snapshots": snapshots})

    # 应用指定配置快照。
    @app.post("/api/settings/snapshots/{snapshot_id}/apply", dependencies=[Depends(single_settings_writer)])
    async def apply_snapshot(snapshot_id: str) -> ApiEnvelope:
        try:
            current = await get_config_async()
            candidate = await asyncio.to_thread(settings.preview_snapshot, snapshot_id)
            async with configuration_change(current, candidate) as (check_configuration, before_commit):
                if before_commit is not None or hal_force_config_payload(current) != hal_force_config_payload(candidate):
                    await hal.command("force.configure", hal_force_config_payload(candidate))
                check_configuration()
                save_options = {"before_commit": before_commit} if before_commit is not None else {}
                config = await asyncio.to_thread(settings.apply_snapshot, snapshot_id, **save_options)
                pico_teleop.reconfigure_from_config(config)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "snapshot not found"}) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "VALIDATION_ERROR", "message": str(exc)},
            ) from exc
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "HAL_REJECTED", "message": str(exc)},
            ) from exc
        snapshots = await asyncio.to_thread(settings.list_snapshots)
        return envelope({"config": config, "snapshots": snapshots})

    # 删除指定配置快照。
    @app.delete("/api/settings/snapshots/{snapshot_id}")
    async def delete_snapshot(snapshot_id: str) -> ApiEnvelope:
        try:
            await asyncio.to_thread(settings.delete_snapshot, snapshot_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "snapshot not found"}) from exc
        snapshots = await asyncio.to_thread(settings.list_snapshots)
        return envelope({"snapshots": snapshots})

    # 记录设置页通用命令日志。
    @app.post("/api/settings/log_command")
    async def settings_log_command(request: SettingsCommandRequest) -> ApiEnvelope:
        data = await commands.generic_command(request)
        return envelope(data)

    # 安排运行时延迟关闭并释放资源。
    @app.post("/api/runtime/shutdown")
    async def runtime_shutdown(payload: dict[str, Any] | None = None) -> ApiEnvelope:
        if not payload or payload.get("controlSessionId") != control_watchdog.last_browser_session or not control_watchdog.last_browser_session:
            return envelope({"scheduled": False, "reason": "only the control owner may release runtime handles"})
        reason = str((payload or {}).get("reason", "browser-close"))
        release = await release_runtime_handles(reason)
        existing_task = app.state.shutdown_task
        if existing_task is not None and not existing_task.done():
            existing_task.cancel()
        app.state.shutdown_task = asyncio.create_task(delayed_runtime_shutdown(reason))
        return envelope({"scheduled": True, "activeClients": len(app.state.ws_clients), "release": release})

    # 释放运行时持有的硬件句柄。
    @app.post("/api/runtime/release_handles")
    async def runtime_release_handles(payload: dict[str, Any] | None = None) -> ApiEnvelope:
        if not payload or payload.get("controlSessionId") != control_watchdog.last_browser_session or not control_watchdog.last_browser_session:
            return envelope({"released": False, "reason": "only the control owner may release runtime handles"})
        reason = str((payload or {}).get("reason", "browser-close"))
        return envelope(await release_runtime_handles(reason))

    # 重新连接 HAL 服务。
    @app.post("/api/hal/reconnect")
    async def reconnect_hal() -> ApiEnvelope:
        return envelope(await commands.reconnect_hal())

    # 启动稳定性监测任务。
    @app.post("/api/stability/start")
    async def stability_start(payload: dict[str, Any] | None = None) -> ApiEnvelope:
        try:
            return envelope(await stability.start(payload))
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail={"code": "STABILITY_RUNNING", "message": str(exc)}) from exc

    # 查询稳定性监测状态。
    @app.get("/api/stability/status")
    async def stability_status() -> ApiEnvelope:
        return envelope(stability.status())

    # 停止稳定性监测任务。
    @app.post("/api/stability/stop")
    async def stability_stop() -> ApiEnvelope:
        return envelope(await stability.stop())

    # 列出可用策略模型。
    @app.get("/api/models")
    async def list_models() -> ApiEnvelope:
        return envelope(policy.list_models())

    # 导入策略模型。
    @app.post("/api/models/import")
    async def import_model(payload: dict[str, Any]) -> ApiEnvelope:
        return envelope(await policy.import_model(payload))

    # 启动指定策略模型。
    @app.post("/api/models/{model_id}/start")
    async def start_model(model_id: str) -> ApiEnvelope:
        try:
            return envelope(await policy.start_model(model_id))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "MODEL_NOT_FOUND", "message": model_id}) from exc

    # 停止指定策略模型。
    @app.post("/api/models/{model_id}/stop")
    async def stop_model(model_id: str) -> ApiEnvelope:
        return envelope(await policy.stop_model(model_id))

    # 查询自动策略运行状态。
    @app.get("/api/auto/status")
    async def auto_status() -> ApiEnvelope:
        return envelope(await asyncio.to_thread(policy.auto_status))

    # 启动自动策略执行。
    @app.post("/api/auto/start")
    async def auto_start(payload: dict[str, Any] | None = None) -> ApiEnvelope:
        if pico_teleop.control_active() or teleop_mapper.control_active() or replay.active:
            raise HTTPException(
                status_code=409,
                detail={"code": "AUTO_CONFLICT", "message": "请先停止遥操作和数据集回放后再启动自动策略执行"},
            )
        try:
            return envelope(await policy.auto_start(payload))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "MODEL_NOT_FOUND", "message": str(exc)}) from exc

    # 停止自动策略执行。
    @app.post("/api/auto/stop")
    async def auto_stop() -> ApiEnvelope:
        return envelope(await policy.auto_stop())

    # 向自动策略队列提交动作。
    @app.post("/api/auto/action")
    async def auto_action(payload: dict[str, Any]) -> ApiEnvelope:
        try:
            return envelope(await policy.queue_action(payload))
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail={"code": "ACTION_REJECTED", "message": str(exc)}) from exc

    # 派发自动策略队列中的下一步动作。
    @app.post("/api/auto/dispatch_next")
    async def auto_dispatch_next() -> ApiEnvelope:
        if pico_teleop.control_active() or teleop_mapper.control_active() or replay.active:
            raise HTTPException(
                status_code=409,
                detail={"code": "AUTO_CONFLICT", "message": "请先停止遥操作和数据集回放后再派发策略动作"},
            )
        try:
            return envelope(await policy.dispatch_next())
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail={"code": "HAL_DISPATCH_FAILED", "message": str(exc)}) from exc

    # 列出微调任务。
    @app.get("/api/fine_tune/jobs")
    async def list_fine_tune_jobs() -> ApiEnvelope:
        return envelope(policy.list_fine_tune_jobs())

    # 启动微调任务。
    @app.post("/api/fine_tune/jobs")
    async def start_fine_tune_job(payload: dict[str, Any]) -> ApiEnvelope:
        return envelope(await policy.start_fine_tune(payload))

    # 取消指定微调任务。
    @app.post("/api/fine_tune/jobs/{job_id}/cancel")
    async def cancel_fine_tune_job(job_id: str) -> ApiEnvelope:
        try:
            return envelope(await policy.cancel_fine_tune(job_id))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "JOB_NOT_FOUND", "message": job_id}) from exc

    # 触发运动急停。
    @app.post("/api/motion/emergency_stop")
    async def emergency_stop() -> ApiEnvelope:
        policy.invalidate_pending_actions()
        auto_stop_task = asyncio.create_task(policy.auto_stop())

        def log_auto_stop_error(task: asyncio.Task[dict[str, Any]]) -> None:
            if task.cancelled():
                return
            try:
                task.result()
            except Exception as exc:
                logs.error("[POLICY]", f"auto stop cleanup after emergency stop failed: {exc}")

        auto_stop_task.add_done_callback(log_auto_stop_error)
        # 不先让出事件循环给清理；DDS 急停先发布，清理失败不改变急停应答。
        result = await commands.emergency_stop()
        control_watchdog.confirm_stop()
        return envelope(result)

    # 所有运动轴执行回零。
    @app.post("/api/motion/home_all")
    async def home_all() -> ApiEnvelope:
        try:
            recorder.require_work_origin_return_allowed()
            result = await commands.home_all()
            recorder.mark_reset_origin_all_returned()
            return envelope(result)
        except RecordingBlocksOriginReturn as exc:
            raise HTTPException(status_code=409, detail={"code": "RECORDING_ACTIVE", "message": str(exc)}) from exc
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            logs.error("[HAL]", f"home_all failed: {exc}")
            raise HTTPException(status_code=503, detail={"code": "MOTION_UNAVAILABLE", "message": str(exc)}) from exc

    # 查询运动工作原点状态。
    @app.get("/api/motion/origin")
    async def motion_origin_status() -> ApiEnvelope:
        return envelope(await asyncio.to_thread(commands.motion_origin_status))

    # 双侧记录当前工作原点。
    @app.post("/api/motion/origin/capture")
    async def capture_motion_origin_all() -> ApiEnvelope:
        try:
            return envelope(await commands.capture_motion_origin())
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            logs.error("[HAL]", f"capture_motion_origin failed: {exc}")
            raise HTTPException(status_code=503, detail={"code": "MOTION_UNAVAILABLE", "message": str(exc)}) from exc

    # 清除双侧运动工作原点记录。
    @app.post("/api/motion/origin/clear")
    async def clear_motion_origin_all() -> ApiEnvelope:
        try:
            return envelope(await commands.clear_motion_origin())
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            logs.error("[HAL]", f"clear_motion_origin failed: {exc}")
            raise HTTPException(status_code=503, detail={"code": "MOTION_UNAVAILABLE", "message": str(exc)}) from exc

    # 恢复上一次运动工作原点记录。
    @app.post("/api/motion/origin/restore_previous")
    async def restore_previous_motion_origin() -> ApiEnvelope:
        try:
            return envelope(await commands.restore_previous_motion_origin())
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            logs.error("[HAL]", f"restore_previous_motion_origin failed: {exc}")
            raise HTTPException(status_code=503, detail={"code": "MOTION_UNAVAILABLE", "message": str(exc)}) from exc

    # 指定侧记录当前工作原点。
    @app.post("/api/motion/{side}/origin/capture")
    async def capture_motion_origin_side(side: str) -> ApiEnvelope:
        if side not in {"left", "right"}:
            raise HTTPException(status_code=400, detail={"code": "BAD_SIDE", "message": "side must be left or right"})
        try:
            return envelope(await commands.capture_motion_origin(side))
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            logs.error("[HAL]", f"capture_motion_origin failed: {exc}")
            raise HTTPException(status_code=503, detail={"code": "MOTION_UNAVAILABLE", "message": str(exc)}) from exc

    # 清除指定侧运动工作原点记录。
    @app.post("/api/motion/{side}/origin/clear")
    async def clear_motion_origin_side(side: str) -> ApiEnvelope:
        if side not in {"left", "right"}:
            raise HTTPException(status_code=400, detail={"code": "BAD_SIDE", "message": "side must be left or right"})
        try:
            return envelope(await commands.clear_motion_origin(side))
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            logs.error("[HAL]", f"clear_motion_origin failed: {exc}")
            raise HTTPException(status_code=503, detail={"code": "MOTION_UNAVAILABLE", "message": str(exc)}) from exc

    # 使能指定侧全部运动轴。
    @app.post("/api/motion/{side}/enable_all")
    async def enable_motion_side(side: str) -> ApiEnvelope:
        if side not in {"left", "right"}:
            raise HTTPException(status_code=400, detail={"code": "BAD_SIDE", "message": "side must be left or right"})
        try:
            return envelope(await commands.enable_motion_side(side))
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            logs.error("[HAL]", f"enable_motion_side failed: {exc}")
            raise HTTPException(status_code=503, detail={"code": "MOTION_UNAVAILABLE", "message": str(exc)}) from exc

    # 禁用指定侧全部运动轴。
    @app.post("/api/motion/{side}/disable_all")
    async def disable_motion_side(side: str) -> ApiEnvelope:
        if side not in {"left", "right"}:
            raise HTTPException(status_code=400, detail={"code": "BAD_SIDE", "message": "side must be left or right"})
        try:
            return envelope(await commands.disable_motion_side(side))
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            logs.error("[HAL]", f"disable_motion_side failed: {exc}")
            raise HTTPException(status_code=503, detail={"code": "MOTION_UNAVAILABLE", "message": str(exc)}) from exc

    # 停止指定侧运动。
    @app.post("/api/motion/{side}/stop")
    async def stop_motion_side(side: str) -> ApiEnvelope:
        if side not in {"left", "right"}:
            raise HTTPException(status_code=400, detail={"code": "BAD_SIDE", "message": "side must be left or right"})
        try:
            return envelope(await commands.stop_motion_side(side))
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            logs.error("[HAL]", f"stop_motion_side failed: {exc}")
            raise HTTPException(status_code=503, detail={"code": "MOTION_UNAVAILABLE", "message": str(exc)}) from exc

    # 日常返回已标定硬件零点；不启动机械寻零或改写标定。
    @app.post("/api/motion/{side}/return_home_reference")
    async def return_hardware_reference_side(side: str, request: HardwareHomeRequest) -> ApiEnvelope:
        if side not in {"left", "right"}:
            raise HTTPException(status_code=400, detail={"code": "BAD_SIDE", "message": "side must be left or right"})
        try:
            return envelope(await commands.return_hardware_reference_side(side, request.axes))
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            logs.error("[HAL]", f"return_hardware_reference_side failed: {exc}")
            raise HTTPException(status_code=503, detail={"code": "MOTION_UNAVAILABLE", "message": str(exc)}) from exc

    # 维护用机械寻零：可能沿固定方向绕圈；日常按钮不能调用此入口。
    @app.post("/api/motion/{side}/home")
    async def home_motion_side(side: str, request: HardwareHomeRequest) -> ApiEnvelope:
        if side not in {"left", "right"}:
            raise HTTPException(status_code=400, detail={"code": "BAD_SIDE", "message": "side must be left or right"})
        try:
            return envelope(await commands.home_motion_side(side, request.axes, reference_mode="origin"))
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            logs.error("[HAL]", f"home_motion_side failed: {exc}")
            raise HTTPException(status_code=503, detail={"code": "MOTION_UNAVAILABLE", "message": str(exc)}) from exc

    # 指定侧返回已记录工作原点。
    @app.post("/api/motion/{side}/positive_limit_reference")
    async def positive_limit_reference_side(side: str, request: HardwareHomeRequest) -> ApiEnvelope:
        if side not in {"left", "right"}:
            raise HTTPException(status_code=400, detail={"code": "BAD_SIDE", "message": "side must be left or right"})
        try:
            return envelope(await commands.home_motion_side(
                side, request.axes, reference_mode="positive_limit"
            ))
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            logs.error("[HAL]", f"positive_limit_reference_side failed: {exc}")
            raise HTTPException(status_code=503, detail={"code": "MOTION_UNAVAILABLE", "message": str(exc)}) from exc

    @app.post("/api/motion/{side}/return_origin")
    async def return_motion_origin_side(side: str, request: WorkOriginReturnRequest | None = None) -> ApiEnvelope:
        if side not in {"left", "right"}:
            raise HTTPException(status_code=400, detail={"code": "BAD_SIDE", "message": "side must be left or right"})
        try:
            recorder.require_work_origin_return_allowed()
            if request:
                result = await commands.return_motion_origin_side(side, request.axes, confirm_unchanged_counts=request.confirmUnchangedCounts)
            else:
                result = await commands.return_motion_origin_side(side)
            if request is None or len(request.axes) == 6:
                recorder.mark_reset_origin_returned(side)
            return envelope(result)
        except OriginContinuityConfirmationRequired as exc:
            raise HTTPException(status_code=409, detail={"code": "CONFIRM_ORIGIN_CONTINUITY", "message": str(exc),
                                                        "confirmation": exc.confirmation}) from exc
        except RecordingBlocksOriginReturn as exc:
            raise HTTPException(status_code=409, detail={"code": "RECORDING_ACTIVE", "message": str(exc)}) from exc
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            logs.error("[HAL]", f"return_motion_origin_side failed: {exc}")
            raise HTTPException(status_code=503, detail={"code": "MOTION_UNAVAILABLE", "message": str(exc)}) from exc

    # 执行手动单轴运动。
    @app.post("/api/motion/manual_axis_move")
    async def manual_axis_move(request: ManualAxisMoveRequest) -> ApiEnvelope:
        try:
            return envelope(await commands.manual_axis_move(request))
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            logs.error("[HAL]", f"manual_axis_move failed: {exc}")
            raise HTTPException(status_code=503, detail={"code": "MOTION_UNAVAILABLE", "message": str(exc)}) from exc

    async def _current_motion_positions(config: dict[str, Any]) -> tuple[list[float], list[float] | None]:
        """HAL 运动卡当前状态：相对工作原点的位置（硬件 UI 顺序）与数据集侧别顺序的脉冲。只读运动卡，不涉及夹爪。"""
        joint_positions = list(telemetry.motion_positions)
        pulses: list[float] | None = None
        if _real_hardware_mode(config):
            motion_state = await hal.motion_state()
            raw_positions = motion_state.get("positions")
            raw_pulses = motion_state.get("pulses")
            if isinstance(raw_positions, list) and len(raw_positions) == 12:
                joint_positions = [float(value) for value in raw_positions]
            if isinstance(raw_pulses, list) and len(raw_pulses) == 12:
                pulses = [float(value) for value in raw_pulses]
                joint_positions = relative_motion_positions(config, joint_positions, pulses)
                pulses = hardware_to_dataset_motion(pulses)
            telemetry.motion_positions = list(joint_positions)
        return joint_positions, pulses

    # 当前机械臂位置（数据集侧别顺序 12 维：operator_left 6 + operator_right 6）。只读运动卡，不触碰夹爪反馈采样配置，
    # 供摆放助手等只需位置的工具在录制期间轮询（/api/policy/observation 会按 controlledSides 重配夹爪反馈）。
    @app.get("/api/motion/positions")
    async def motion_positions() -> ApiEnvelope:
        config = await get_config_async()
        try:
            joint_positions, _ = await _current_motion_positions(config)
        except RuntimeError as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": "MOTION_POSITIONS_UNAVAILABLE", "message": str(exc)},
            ) from exc
        return envelope({"motion": lerobot_motion_from_ui(joint_positions)})

    @app.get("/api/policy/observation")
    async def policy_observation(controlledSides: Annotated[list[str] | None, Query()] = None) -> ApiEnvelope:
        config = await get_config_async()
        sides = controlledSides if controlledSides is not None else ["left", "right"]
        if not sides or any(side not in {"left", "right"} for side in sides):
            raise HTTPException(status_code=400, detail={"code": "BAD_POLICY_SIDES", "message": "controlledSides must include left or right"})
        try:
            joint_positions, pulses = await _current_motion_positions(config)
        except RuntimeError as exc:
            logs.error("[POLICY]", f"policy observation failed: {exc}")
            raise HTTPException(
                status_code=503,
                detail={"code": "POLICY_OBSERVATION_UNAVAILABLE", "message": str(exc)},
            ) from exc
        grippers, gripper_feedback = await _policy_gripper_state(config, sides, ensure_sampling=True)
        force_left = list(getattr(telemetry, "force_left", [0.0] * 6))[:6]
        force_right = list(getattr(telemetry, "force_right", [0.0] * 6))[:6]
        if len(force_left) < 6:
            force_left.extend([0.0] * (6 - len(force_left)))
        if len(force_right) < 6:
            force_right.extend([0.0] * (6 - len(force_right)))
        return envelope(
            {
                "state": lerobot_state_from_ui(joint_positions, grippers),
                "pulses": pulses if pulses is not None else [0.0] * 12,
                "force_left": [float(value) for value in force_right],
                "force_right": [float(value) for value in force_left],
                "dataContract": data_contract_metadata(),
                "gripperFeedback": gripper_feedback,
            }
        )

    @app.post("/api/policy/action")
    async def policy_action(payload: Annotated[dict[str, Any], Body()]) -> ApiEnvelope:
        t_entry = time.perf_counter()
        safety_token = commands.safety.capture()
        action = payload.get("action")
        if not isinstance(action, list) or len(action) != 14:
            raise HTTPException(
                status_code=400,
                detail={"code": "BAD_POLICY_ACTION", "message": "action must be a 14-element list"},
            )
        try:
            validate_data_contract(payload.get("dataContract"))
        except ValueError as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "POLICY_DATA_CONTRACT_MISMATCH", "message": str(exc)},
            ) from exc
        dry_run = bool(payload.get("dryRun", True))
        config = await get_config_async()
        raw_controlled_sides = payload.get("controlledSides")
        controlled_sides = (
            [side for side in raw_controlled_sides if side in {"left", "right"}]
            if isinstance(raw_controlled_sides, list)
            else ["left", "right"]
        )
        if not controlled_sides:
            raise HTTPException(status_code=400, detail={"code": "BAD_POLICY_SIDES", "message": "controlledSides must include left or right"})
        grippers, _feedback = await _policy_gripper_state(config, controlled_sides, ensure_sampling=False)
        current_state = lerobot_state_from_ui(list(telemetry.motion_positions), grippers)
        try:
            plan = build_policy_action_plan(
                current_state,
                [float(value) for value in action],
                config,
                max_translation_um=float(payload.get("maxTranslationUm", 500.0)),
                max_rotation_deg=float(payload.get("maxRotationDeg", 0.2)),
                max_gripper_mm=float(payload.get("maxGripperMm", 1.0)),
            )
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail={"code": "POLICY_ACTION_BLOCKED", "message": str(exc)}) from exc
        if dry_run:
            return envelope({"dryRun": True, "sent": False, "plan": plan, "dataContract": data_contract_metadata()})
        if pico_teleop.control_active() or teleop_mapper.control_active() or replay.active:
            raise HTTPException(
                status_code=409,
                detail={"code": "POLICY_ACTION_BLOCKED", "message": "请先停止遥操作和数据集回放后再执行策略动作"},
            )
        results: dict[str, Any] = {"motion": {}, "grippers": {}}
        dispatch_started = False
        t_mark = time.perf_counter()
        timing_ms: dict[str, float] = {"plan": (t_mark - t_entry) * 1e3}  # 诊断：策略请求各阶段耗时
        # gripperAsync=True：夹爪目标交给后台串行下发（只保留最新目标），机械臂命令不再等串口往返。
        gripper_async = payload.get("gripperAsync") is True
        failed = _take_policy_gripper_failures(request_control_session.get()) if gripper_async else {}
        if failed:
            raise HTTPException(
                status_code=503,
                detail={"code": "POLICY_GRIPPER_FAILED", "message": f"background gripper target failed: {failed}"},
            )
        try:
            with commands.safety.operation():
                instance_id = await require_current_work_origin(
                    config, hal, [dataset_side_to_hardware_side(side) for side in controlled_sides])
                for side in controlled_sides:
                    commands.safety.check(safety_token)
                    motion_plan = plan["motion"][side]
                    hardware_side = dataset_side_to_hardware_side(side)
                    dispatch_started = True
                    if not await _policy_side_already_enabled(hardware_side, motion_plan):
                        await commands.enable_motion_side(hardware_side)
                    timing_ms["enableCheck"] = (time.perf_counter() - t_mark) * 1e3
                    t_mark = time.perf_counter()
                    commands.safety.check(safety_token)
                    results["motion"][side] = await hal.command(
                        "motion.teleop_target_update",
                        {**_policy_motion_payload(hardware_side, motion_plan, config), "expectedInstanceId": instance_id},
                    )
                    timing_ms["motion"] = (time.perf_counter() - t_mark) * 1e3
                    t_mark = time.perf_counter()
                for side, target_key in (("left", "leftMm"), ("right", "rightMm")):
                    if side not in controlled_sides:
                        continue
                    hardware_side = dataset_side_to_hardware_side(side)
                    if not bool(config.get("gripper", {}).get(f"{hardware_side}Enabled", False)):
                        continue
                    gripper_side = cast(SideName, hardware_side)
                    request = GripperCommandRequest(
                        side=gripper_side,
                        command="target",
                        targetMm=plan["grippers"][target_key],
                    )
                    commands.safety.check(safety_token)
                    if gripper_async:
                        results["grippers"][side] = _queue_policy_gripper_target(hardware_side, request)
                    else:
                        results["grippers"][side] = await commands.gripper_command(request)
                    timing_ms["gripper"] = (time.perf_counter() - t_mark) * 1e3
                    t_mark = time.perf_counter()
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except OSError as exc:
            logs.error("[POLICY]", f"policy action I/O failed: {traceback.format_exc()}")
            stop_accepted = False
            if dispatch_started:
                try:
                    await commands.emergency_stop()
                    stop_accepted = True
                except Exception:
                    logs.error("[POLICY]", f"policy failure stop failed: {traceback.format_exc()}")
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "POLICY_ACTION_UNAVAILABLE", "message": str(exc),
                    "executionMayHaveStarted": dispatch_started,
                    "retrySafe": False, "stopRequestAccepted": stop_accepted,
                },
            ) from exc
        except RuntimeError as exc:
            logs.error("[POLICY]", f"policy action send failed: {exc}")
            raise HTTPException(
                status_code=503,
                detail={"code": "POLICY_ACTION_UNAVAILABLE", "message": str(exc)},
            ) from exc
        return envelope({
            "dryRun": False,
            "sent": True,
            "plan": plan,
            "results": results,
            "timingMs": timing_ms,
            "dataContract": data_contract_metadata(),
        })

    def _real_hardware_mode(config: dict[str, Any]) -> bool:
        mode = os.environ.get("APPSTATION_HAL_MODE") or config.get("hal", {}).get("mode", "real")
        return str(mode).lower() == "real"

    # 按 (硬件侧, 控制会话) 分开：后台任务继承创建时的会话，上一轮会话的残留目标/失败不影响新一轮。
    policy_gripper_latest: dict[tuple[str, str | None], GripperCommandRequest] = {}
    policy_gripper_senders: dict[tuple[str, str | None], asyncio.Task[None]] = {}
    policy_gripper_failures: dict[tuple[str, str | None], str] = {}

    def _take_policy_gripper_failures(session: str | None) -> dict[str, str]:
        mine = {key[0]: msg for key, msg in policy_gripper_failures.items() if key[1] == session}
        policy_gripper_failures.clear()  # 其他会话的失败已随该会话结束，不再阻断新会话
        return mine

    def _queue_policy_gripper_target(side: str, request: GripperCommandRequest) -> dict[str, Any]:
        """策略流夹爪目标后台串行下发：每侧只保留最新目标，不排队、不阻塞机械臂命令。"""
        key = (side, request_control_session.get())
        replaced = key in policy_gripper_latest
        policy_gripper_latest[key] = request
        sender = policy_gripper_senders.get(key)
        if sender is None or sender.done():
            policy_gripper_senders[key] = asyncio.create_task(_drain_policy_gripper(key))
        return {"queued": True, "targetMm": request.targetMm, "replacedPending": replaced}

    async def _drain_policy_gripper(key: tuple[str, str | None]) -> None:
        try:
            while (request := policy_gripper_latest.pop(key, None)) is not None:
                try:
                    await commands.gripper_command(request)
                except OSError as exc:
                    # 与同步路径一致：串口/配置 I/O 失败视为执行状态不明，急停。
                    policy_gripper_latest.pop(key, None)
                    policy_gripper_failures[key] = f"{type(exc).__name__}: {exc}"
                    logs.error("[POLICY]", f"background gripper target I/O failed: {traceback.format_exc()}")
                    try:
                        await commands.emergency_stop()
                    except Exception:
                        logs.error("[POLICY]", f"background gripper failure stop failed: {traceback.format_exc()}")
                    return
                except Exception as exc:
                    policy_gripper_latest.pop(key, None)
                    policy_gripper_failures[key] = str(exc)
                    logs.error("[POLICY]", f"background gripper target failed: {exc}")
                    return
        finally:
            if policy_gripper_senders.get(key) is asyncio.current_task():
                policy_gripper_senders.pop(key, None)

    policy_gripper_observation = PolicyGripperObservation(hal, gripper_router=gripper_router)

    async def _policy_gripper_state(config: dict[str, Any], sides: list[str], *, ensure_sampling: bool):
        if _real_hardware_mode(config):
            try:
                return await policy_gripper_observation.read(config, sides, ensure_sampling=ensure_sampling)
            except PolicyGripperFeedbackUnavailable as exc:
                raise HTTPException(status_code=503, detail={
                    "code": "POLICY_GRIPPER_FEEDBACK_UNAVAILABLE", "message": str(exc),
                    "gripperFeedback": exc.feedback,
                }) from exc
        # 模拟环境显式标注来源；真实硬件不得进入此目标回退。
        gripper = config.get("gripper", {}) if isinstance(config.get("gripper"), dict) else {}
        cached = list(telemetry.gripper_positions)
        left = cached[0] if len(cached) > 0 and cached[0] >= 0 else float(gripper.get("targetLeftMm", 0.0))
        right = cached[1] if len(cached) > 1 and cached[1] >= 0 else float(gripper.get("targetRightMm", 0.0))
        return [float(left), float(right)], {
            side: {"source": "simulation", "participating": side in sides, "valid": True}
            for side in ("left", "right")
        }

    async def _policy_side_already_enabled(hardware_side: str, motion_plan: dict[str, Any]) -> bool:
        """连续策略流保持 HAL 外部控制；重复使能会被当成切换控制来源而冲突。"""
        state = await hal.motion_state()
        raw = state.get("enabled")
        if not (isinstance(raw, list) and len(raw) == 12):
            return False  # 读不到使能反馈时按原逻辑使能
        values = raw[:6] if hardware_side == "left" else raw[6:12]
        wanted = list(motion_plan.get("enabledAxes") or [True] * 6)
        return all(bool(value) for value, want in zip(values, wanted) if want)

    def _policy_motion_payload(side: str, motion_plan: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
        teleop = config.get("teleop", {}) if isinstance(config.get("teleop"), dict) else {}
        deltas = motion_plan["deltas"]
        return {
            "side": side,
            "deltas": deltas,
            "translationStepLimitPulse": float(teleop.get("translationStepLimitPulse", 4000.0)),
            "rotationStepLimitPulse": float(teleop.get("rotationStepLimitPulse", 1250.0)),
            "translationPulseDeadband": float(teleop.get("translationPulseDeadband", 0.0)),
            "rotationPulseDeadband": float(teleop.get("rotationPulseDeadband", 0.0)),
            "enabledAxes": list(motion_plan["enabledAxes"]),
            "syncZeroDeltaTarget": True,
            "softLimitMin": list(motion_plan["softLimitMin"]),
            "softLimitMax": list(motion_plan["softLimitMax"]),
            "translationVelocityUiPerSec": float(teleop.get("translationMaxVelocityUmS", 4000.0)),
            "rotationVelocityUiPerSec": float(teleop.get("rotationMaxVelocityDegS", 6.0)),
            "translationStartVelocityUiPerSec": float(teleop.get("translationStartVelocityUmS", 300.0)),
            "rotationStartVelocityUiPerSec": float(teleop.get("rotationStartVelocityDegS", 0.5)),
            "accTimeSec": float(teleop.get("motionProfileAccSec", 0.05)),
            "decTimeSec": float(teleop.get("motionProfileDecSec", 0.05)),
        }

    # 确认并解除运动安全告警。
    @app.post("/api/motion/safety/acknowledge")
    async def acknowledge_safety() -> ApiEnvelope:
        policy.invalidate_pending_actions()
        try:
            with commands.safety.operation():
                result = await commands.acknowledge_safety(readiness_check=control_watchdog.require_ack_ready)
                # 急停会停掉夹爪轮询。人工确认成功后，只恢复空闲端口的状态读取。
                await restore_idle_gripper_sampling(await get_config_async(), check_status=True)
                return envelope(result)
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_REQUIRED", "message": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail={"code": "HAL_REJECTED", "message": str(exc)}) from exc

    # 对所有力传感器执行去皮。
    @app.post("/api/sensors/tare")
    async def tare_sensors(payload: dict[str, Any] | None = None) -> ApiEnvelope:
        def tare_readiness() -> None:
            control_watchdog.require_ack_ready()
            # HAL 去皮不再先急停，需由后端拒绝仍可能产生运动的遥操作、回放和自动执行。
            if replay.active or teleop_mapper.control_active() or pico_teleop.control_active() or policy.dispatch_active():
                raise RuntimeError("stop teleoperation, dataset replay and automatic execution before force self-check")

        try:
            return envelope(await commands.tare_force(
                unloaded_confirmed=(payload or {}).get("unloadedConfirmed") is True,
                readiness_check=tare_readiness,
            ))
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail={"code": "FORCE_UNAVAILABLE", "message": str(exc)}) from exc

    # 对指定侧力传感器执行去皮。
    @app.post("/api/force/{side}/tare")
    async def tare_force(side: str) -> ApiEnvelope:
        if side not in {"left", "right"}:
            raise HTTPException(status_code=400, detail={"code": "BAD_SIDE", "message": "side must be left or right"})
        try:
            return envelope(await commands.tare_force(side))
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail={"code": "FORCE_UNAVAILABLE", "message": str(exc)}) from exc

    # 向指定侧夹爪发送控制命令。
    @app.post("/api/gripper/{side}/command")
    async def gripper_command_path(side: str, request: GripperCommandRequest) -> ApiEnvelope:
        if side != request.side:
            raise HTTPException(
                status_code=400,
                detail={"code": "BAD_SIDE", "message": "path side and body side differ"},
            )
        try:
            result = envelope(await commands.gripper_command(request))
            return result
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail={"code": "GRIPPER_UNAVAILABLE", "message": str(exc)}) from exc

    # 查询指定侧夹爪当前位置。
    @app.get("/api/gripper/{side}/position")
    async def gripper_position(side: str) -> ApiEnvelope:
        if side not in {"left", "right"}:
            raise HTTPException(status_code=400, detail={"code": "BAD_SIDE", "message": "side must be left or right"})
        config = await get_config_async()
        result = await gripper_router.position(config, side)
        if not result.ok:
            raise HTTPException(status_code=503, detail={"code": "GRIPPER_UNAVAILABLE", "message": result.message})
        return envelope(gripper_result_payload(result))

    # 诊断指定侧夹爪通信与状态。
    @app.post("/api/gripper/{side}/diagnose")
    async def gripper_diagnose(side: str) -> ApiEnvelope:
        if side not in {"left", "right"}:
            raise HTTPException(status_code=400, detail={"code": "BAD_SIDE", "message": "side must be left or right"})
        config = await get_config_async()
        result = await gripper_router.diagnose(config, side)
        if result.ok:
            logs.info("[GRIPPER]", result.message)
        else:
            logs.warning("[GRIPPER]", result.message)
        return envelope(gripper_result_payload(result))

    # 启动夹爪遥操作。

    # 停止夹爪遥操作。

    # 查询夹爪遥操作状态。

    # 切换遥操作离合状态。
    @app.post("/api/teleop/clutch_toggle")
    async def clutch_toggle() -> ApiEnvelope:
        logs.info("[HAL]", "teleop clutch toggle requested")
        return envelope({"clutchActive": True})

    # 设置遥操作速度倍率（PICO-4 模式下同步切换比例档位）。
    @app.post("/api/teleop/speed")
    async def teleop_speed(payload: dict[str, Any]) -> ApiEnvelope:
        mode = str(payload.get("mode", "normal"))
        config = await get_config_async()
        if teleop_source_kind(config) == "pico":
            preset_alias = {"fast": "coarse", "coarse": "coarse", "normal": "normal", "medium": "normal", "fine": "fine", "ultra_fine": "ultra_fine", "direct_1to1": "direct_1to1"}
            preset = preset_alias.get(mode, mode)
            try:
                status = pico_teleop.set_gear(preset)
                config.setdefault("teleop", {}).setdefault("pico", {})["activePreset"] = status.get("active_preset", preset)
                await asyncio.to_thread(settings.save_config, config, emit_log=False)
                logs.info("[HAL]", f"PICO-4 档位已切换为 {status.get('preset_label', preset)}")
                return envelope({"mode": status.get("active_preset", preset), "picoTeleop": status})
            except ValueError as exc:
                raise HTTPException(status_code=400, detail={"code": "BAD_PICO_GEAR", "message": str(exc)}) from exc
        logs.info("[HAL]", f"teleop speed mode={mode}")
        return envelope({"mode": mode})

    # 查询轻量化 PICO-4 遥操作状态。
    @app.get("/api/teleop/pico/status")
    async def pico_teleop_status_route() -> ApiEnvelope:
        return envelope(pico_teleop.status())

    # 连接并启动 PICO-4 遥操作（优先 XRoboToolkit SDK，可选 UDP JSON / Mock）。
    @app.post("/api/teleop/pico/connect")
    async def pico_teleop_connect(payload: dict[str, Any] | None = None) -> ApiEnvelope:
        if replay.active or policy.dispatch_active() or teleop_mapper.control_active():
            raise HTTPException(
                status_code=409,
                detail={"code": "TELEOP_CONFLICT", "message": "请先停止数据集回放、策略执行或 Omega.7 遥操作后再连接 PICO-4"},
            )
        safety_token = commands.safety.capture()
        try:
            commands.safety.check(safety_token)
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail={"code": "SAFETY_BLOCKED", "message": str(exc)}) from exc

        config = await get_config_async()
        prev_left = bool(config.get("teleop", {}).get("leftConnected", False))
        prev_right = bool(config.get("teleop", {}).get("rightConnected", False))
        body = payload if isinstance(payload, dict) else {}
        if body:
            pico_cfg = config.setdefault("teleop", {}).setdefault("pico", {})
            if "source" in body:
                pico_cfg["source"] = str(body["source"])
            if "udpPort" in body:
                pico_cfg["udpPort"] = int(body["udpPort"])
            if "sdkModule" in body:
                pico_cfg["sdkModule"] = str(body["sdkModule"])
            config["teleop"]["leftConnected"] = bool(body.get("leftConnected", True))
            config["teleop"]["rightConnected"] = bool(body.get("rightConnected", True))
            await asyncio.to_thread(settings.save_config, config, emit_log=False)
        else:
            config["teleop"]["leftConnected"] = True
            config["teleop"]["rightConnected"] = True
            await asyncio.to_thread(settings.save_config, config, emit_log=False)
        try:
            status = await pico_teleop.start("teleop-connect")
            commands.safety.check(safety_token)
            return envelope(status)
        except ControlLeaseUnavailable as exc:
            await pico_teleop.stop("teleop-connect")
            rollback = await get_config_async()
            rollback["teleop"]["leftConnected"] = prev_left
            rollback["teleop"]["rightConnected"] = prev_right
            await asyncio.to_thread(settings.save_config, rollback, emit_log=False)
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            await pico_teleop.stop("teleop-connect")
            rollback = await get_config_async()
            rollback["teleop"]["leftConnected"] = prev_left
            rollback["teleop"]["rightConnected"] = prev_right
            await asyncio.to_thread(settings.save_config, rollback, emit_log=False)
            logs.error("[HAL]", f"PICO-4 连接失败: {exc}")
            raise HTTPException(status_code=503, detail={"code": "PICO_TELEOP_UNAVAILABLE", "message": str(exc)}) from exc

    # 断开并停止 PICO-4 遥操作。
    @app.post("/api/teleop/pico/disconnect")
    async def pico_teleop_disconnect() -> ApiEnvelope:
        config = await get_config_async()
        config["teleop"]["leftConnected"] = False
        config["teleop"]["rightConnected"] = False
        await asyncio.to_thread(settings.save_config, config, emit_log=False)
        status = await pico_teleop.stop("teleop-connect")
        return envelope(status)

    # 热更新 PICO-4 遥操作映射与除颤参数。
    @app.put("/api/teleop/pico/config")
    async def pico_teleop_update_config(payload: dict[str, Any]) -> ApiEnvelope:
        control_watchdog.require_ready()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail={"code": "BAD_PAYLOAD", "message": "payload must be an object"})
        config = await get_config_async()
        pico_cfg = config.setdefault("teleop", {}).setdefault("pico", {})
        for key, value in payload.items():
            if isinstance(value, dict) and isinstance(pico_cfg.get(key), dict):
                pico_cfg[key].update(value)
            else:
                pico_cfg[key] = value
        saved = await asyncio.to_thread(settings.save_config, config, emit_log=False)
        try:
            status = pico_teleop.reconfigure_from_config(saved)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "BAD_PICO_CONFIG", "message": str(exc)}) from exc
        return envelope({"pico": saved["teleop"]["pico"], "status": status})

    # 切换 PICO-4 比例缩放档位（1:1 / 1:6.7 / 1:20 / 1:100 / 1:500 或 cycle，同时兼容 gearIndex）。
    @app.post("/api/teleop/pico/gear")
    async def pico_teleop_gear(payload: dict[str, Any] | None = None) -> ApiEnvelope:
        control_watchdog.require_ready()
        body = payload if isinstance(payload, dict) else {}
        if "preset" in body and body["preset"] is not None:
            gear_arg: str | int | None = str(body["preset"])
        elif "gearIndex" in body and isinstance(body["gearIndex"], int) and not isinstance(body["gearIndex"], bool):
            gear_arg = int(body["gearIndex"])
        else:
            gear_arg = "cycle"
        try:
            status = pico_teleop.set_gear(gear_arg)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "BAD_PICO_GEAR", "message": str(exc)}) from exc
        config = await get_config_async()
        config.setdefault("teleop", {}).setdefault("pico", {})["activePreset"] = status.get("active_preset", "normal")
        await asyncio.to_thread(settings.save_config, config, emit_log=False)
        return envelope(status)

    # 切换 PICO-4 旋转锁定状态。
    @app.post("/api/teleop/pico/rotation_lock")
    async def pico_teleop_rotation_lock(payload: dict[str, Any]) -> ApiEnvelope:
        control_watchdog.require_ready()
        locked = bool(payload.get("locked", False)) if isinstance(payload, dict) else False
        status = pico_teleop.set_rotation_lock(locked)
        config = await get_config_async()
        config.setdefault("teleop", {}).setdefault("pico", {})["rotationLocked"] = locked
        await asyncio.to_thread(settings.save_config, config, emit_log=False)
        return envelope(status)

    # 切换 PICO-4 除颤滤波器方法与参数（同时兼容 method / filterType 字段）。
    @app.post("/api/teleop/pico/filter")
    async def pico_teleop_filter(payload: dict[str, Any]) -> ApiEnvelope:
        control_watchdog.require_ready()
        raw_method = payload.get("method") if isinstance(payload, dict) else None
        if not raw_method and isinstance(payload, dict):
            raw_method = payload.get("filterType")
        if not isinstance(payload, dict) or not raw_method:
            raise HTTPException(status_code=400, detail={"code": "BAD_PICO_FILTER", "message": "method is required"})
        method = str(raw_method)
        params = payload.get("params") if isinstance(payload.get("params"), dict) else None
        try:
            status = pico_teleop.set_filter(method, params)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "BAD_PICO_FILTER", "message": str(exc)}) from exc
        config = await get_config_async()
        filter_cfg = config.setdefault("teleop", {}).setdefault("pico", {}).setdefault("filter", {})
        filter_cfg["method"] = status.get("filter_method", method)
        if params:
            filter_cfg.setdefault(filter_cfg["method"], {}).update(params)
        await asyncio.to_thread(settings.save_config, config, emit_log=False)
        return envelope(status)

    # 建立指定侧 Omega.7 遥操作逻辑连接。
    @app.post("/api/teleop/{side}/connect")
    async def teleop_connect(side: str) -> ApiEnvelope:
        if side not in {"left", "right"}:
            raise HTTPException(status_code=400, detail={"code": "BAD_SIDE", "message": "side must be left or right"})
        side_name = cast(SideName, side)
        safety_token = commands.safety.capture()
        pending_config = await get_config_async()
        if teleop_source_kind(pending_config) == "pico":
            raise HTTPException(
                status_code=409,
                detail={"code": "TELEOP_SOURCE_MISMATCH", "message": "当前遥操作源为 PICO-4，请先在设置中切换为 Omega.7 或使用 PICO-4 连接入口"},
            )
        if pico_teleop.control_active() or replay.active or policy.dispatch_active():
            raise HTTPException(
                status_code=409,
                detail={"code": "TELEOP_CONFLICT", "message": "请先停止 PICO-4 遥操作、数据集回放或策略执行后再连接 Omega.7"},
            )
        commands.safety.check(safety_token)
        validate_teleop_connect_ready(side_name, pending_config)
        hand = await require_teleop_hand_live(side_name)
        await require_teleop_motion_already_enabled(side_name, pending_config)
        commands.safety.check(safety_token)

        # The logical flag is visible to the native payload, but the operation is transactional:
        # any start failure rolls it back before the API returns an error.
        config = await asyncio.to_thread(set_teleop_logical_connection, side_name, True)
        mapped_side = teleop_target_side_for_source(side_name, config)
        try:
            await sync_teleop_logical_connection(side_name, True, config, safety_token)
            commands.safety.check(safety_token)
        except Exception:
            rollback_saved = False
            try:
                await asyncio.to_thread(set_teleop_logical_connection, side_name, False)
                rollback_saved = True
            except Exception as cleanup_exc:
                logs.error("[HAL]", f"teleop connect rollback config failed: {cleanup_exc}")
            sources: list[str] = []
            if rollback_saved:
                try:
                    await teleop_mapper.stop("teleop-connect")
                    sources = teleop_mapper.status().get("sources", [])
                except Exception as cleanup_exc:
                    logs.error("[HAL]", f"teleop connect rollback mapper stop failed: {cleanup_exc}")
            if not rollback_saved or not sources:
                try:
                    await hal.command("teleop.native.stop", {})
                except Exception as cleanup_exc:
                    logs.error("[HAL]", f"teleop connect rollback native stop failed: {cleanup_exc}")
            try:
                await commands.stop_motion_side(teleop_hardware_side_for_operator_source(side_name, config))
            except Exception as cleanup_exc:
                logs.error("[HAL]", f"teleop connect rollback motion stop failed: {cleanup_exc}")
            raise
        logs.info("[HAL]", f"{side} Omega.7 logical connect completed")
        return envelope({
            "side": side,
            "connected": True,
            "mappedSide": mapped_side,
            "backgroundSync": False,
            "physicalConnected": bool(hand.get("connected", False)),
            "lastReadOk": bool(hand.get("lastReadOk", False)),
            "message": "teleop master validated; slave enable state was not changed",
        })

    @app.post("/api/teleop/{side}/disconnect")
    async def teleop_disconnect(side: str) -> ApiEnvelope:
        if side not in {"left", "right"}:
            raise HTTPException(status_code=400, detail={"code": "BAD_SIDE", "message": "side must be left or right"})
        side_name = cast(SideName, side)
        config = await asyncio.to_thread(set_teleop_logical_connection, side_name, False)
        mapped_side = teleop_target_side_for_source(side_name, config)
        await sync_teleop_logical_connection(side_name, False, config)
        logs.info("[HAL]", f"{side} Omega.7 logical disconnect completed")
        return envelope({
            "side": side,
            "connected": False,
            "stoppedSide": mapped_side,
            "backgroundSync": False,
        })

    @app.get("/api/teleop/state")
    async def teleop_state() -> ApiEnvelope:
        try:
            omega_state = await hal.omega_state()
            config = await get_config_async()
            return envelope(mask_omega_state_for_logical_connection(omega_state, config))
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail={"code": "OMEGA_UNAVAILABLE", "message": str(exc)}) from exc

    # 查询遥操作映射状态。
    @app.get("/api/teleop/mapping/status")
    async def teleop_mapping_status() -> ApiEnvelope:
        config = await get_config_async()
        return envelope(teleop_mapper.status(config))

    # 设置指定侧重力补偿状态。
    @app.post("/api/teleop/{side}/gravity_compensation")
    async def teleop_gravity_compensation(side: str, payload: dict[str, Any] | None = None) -> ApiEnvelope:
        if side not in {"left", "right"}:
            raise HTTPException(status_code=400, detail={"code": "BAD_SIDE", "message": "side must be left or right"})
        payload = payload or {}
        enabled = bool(payload.get("enabled", True))
        safety_token = commands.safety.capture()
        if enabled:
            try:
                commands.safety.check(safety_token)
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail={"code": "TELEOP_FORCE_BLOCKED", "message": str(exc)}) from exc
        config = await get_config_async()
        current_scale = teleop_gravity_scale(config["teleop"], side)
        if "scale" in payload:
            try:
                requested_scale = float(payload["scale"])
            except (TypeError, ValueError):
                requested_scale = current_scale
            scale = max(0.0, min(1.0, requested_scale)) if math.isfinite(requested_scale) else current_scale
        else:
            scale = current_scale
        config["teleop"][f"{side}GravityCompensation"] = enabled
        config["teleop"][f"{side}ForceFeedback"] = enabled
        config["teleop"][f"{side}GravityScale"] = scale
        saved = await asyncio.to_thread(settings.save_config, config, emit_log=False)
        saved_teleop = saved["teleop"]
        force_payload = {
            "leftEnabled": bool(saved_teleop.get("leftGravityCompensation", True)),
            "rightEnabled": bool(saved_teleop.get("rightGravityCompensation", True)),
            "leftScale": teleop_gravity_scale(saved_teleop, "left"),
            "rightScale": teleop_gravity_scale(saved_teleop, "right"),
        }
        try:
            commands.safety.check(safety_token)
        except RuntimeError as exc:
            if enabled:
                raise HTTPException(status_code=409, detail={"code": "TELEOP_FORCE_BLOCKED", "message": str(exc)}) from exc
            # 关闭仍可通过，但不能把配置中另一侧的旧启用值带回硬件。
            force_payload["leftEnabled"] = False
            force_payload["rightEnabled"] = False
        await hal.command(
            "omega7.gravity_compensation",
            force_payload,
        )
        logs.info("[HAL]", f"{side} Omega.7 gravity compensation={enabled} scale={scale:.2f}")
        return envelope({"side": side, "enabled": enabled, "scale": scale, "config": saved})

    # 对指定侧力反馈执行归零。
    @app.post("/api/teleop/{side}/zero_force_feedback")
    async def teleop_zero_force_feedback(side: str) -> ApiEnvelope:
        if side not in {"left", "right"}:
            raise HTTPException(status_code=400, detail={"code": "BAD_SIDE", "message": "side must be left or right"})
        config = await get_config_async()
        open_id = int(config["teleop"].get(f"{side}OpenId", 0 if side == "left" else 1))
        await hal.command("omega7.zero_force_feedback", {"openId": open_id})
        logs.info("[HAL]", f"{side} Omega.7 zero force feedback requested")
        return envelope({"side": side, "openId": open_id})

    # 探测指定相机可用性。
    @app.post("/api/cameras/{camera}/enumerate")
    async def camera_enumerate(camera: str) -> ApiEnvelope:
        config = await get_config_async()
        probe = await asyncio.to_thread(hardware.cameras.probe, config)
        logs.info("[CAMERA]", f"{camera} enumerate requested: {probe.message}")
        return envelope({"camera": camera, "ok": probe.ok, "message": probe.message})

    # 重新连接指定相机。
    @app.post("/api/cameras/{camera}/reconnect")
    async def camera_reconnect(camera: str) -> ApiEnvelope:
        config = await get_config_async()
        probe = await asyncio.to_thread(hardware.cameras.reconnect, config, camera)
        logs.info("[CAMERA]", f"{camera} reconnect requested: {probe.message}")
        return envelope({"camera": camera, "ok": probe.ok, "message": probe.message})

    # 应用指定相机调参配置。
    @app.post("/api/cameras/{camera}/tuning/apply")
    async def camera_tuning_apply(camera: str, config: AppConfig | None = None) -> ApiEnvelope:
        if camera not in CAMERA_KEYS:
            raise HTTPException(
                status_code=400,
                detail={"code": "BAD_CAMERA", "message": "camera must be global, wrist_left, wrist_right, or microscope"},
            )
        active = (
            await asyncio.to_thread(settings.save_config, config.model_dump(mode="json"), emit_log=False)
            if config is not None
            else await get_config_async()
        )
        if camera == "microscope" and camera not in active_camera_keys(active):
            raise HTTPException(status_code=409, detail={"code": "CAMERA_DISABLED", "message": "显微通道未启用"})
        try:
            result = await asyncio.to_thread(hardware.cameras.apply_tuning, active, camera)
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail={"code": "CAMERA_UNAVAILABLE", "message": str(exc)}) from exc
        logs.info("[CAMERA]", f"{camera} tuning applied: {result['profile']}")
        return envelope(result)

    # 获取指定相机 JPEG 快照（支持 microscope_roi 派生流与可选 ?w= 预览缩放）。
    @app.get("/api/cameras/{camera}/snapshot")
    async def camera_snapshot(
        camera: str,
        raw: bool = False,
        w: int | None = Query(default=None, ge=64, le=3840),
    ) -> Response:
        if camera not in RECORDED_CAMERA_KEYS:
            raise HTTPException(
                status_code=400,
                detail={"code": "BAD_CAMERA", "message": "unknown camera role"},
            )
        try:
            config = await get_config_async()
            if camera == "microscope" and camera not in active_camera_keys(config):
                raise HTTPException(status_code=409, detail={"code": "CAMERA_DISABLED", "message": "显微通道未启用"})
            if camera == MICROSCOPE_ROI_KEY and (
                "microscope" not in active_camera_keys(config) or not microscope_roi_enabled(config)
            ):
                raise HTTPException(status_code=409, detail={"code": "CAMERA_DISABLED", "message": "显微 ROI 通道未启用"})
            if w is not None:
                if raw:
                    jpeg = await asyncio.to_thread(hardware.cameras.snapshot, config, camera, raw=True, width=w)
                else:
                    jpeg = await asyncio.to_thread(hardware.cameras.snapshot, config, camera, width=w)
            elif raw:
                jpeg = await asyncio.to_thread(hardware.cameras.snapshot, config, camera, raw=True)
            else:
                jpeg = await asyncio.to_thread(hardware.cameras.snapshot, config, camera)
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail={"code": "CAMERA_UNAVAILABLE", "message": str(exc)}) from exc
        corrected = (
            not raw
            and camera in config["cameras"].get("lensIntrinsics", {})
            and camera not in ("microscope", MICROSCOPE_ROI_KEY)
        )
        return Response(content=jpeg, media_type="image/jpeg", headers={
            "Cache-Control": "no-store", "X-AppStation-Image-Space": "undistorted" if corrected else "raw",
        })

    # 获取指定相机 MJPEG 视频流（支持 microscope_roi、可选 ?w= 缩放及客户端断开立即回收）。
    @app.get("/api/cameras/{camera}/stream")
    async def camera_stream(
        camera: str,
        request: Request,
        w: int | None = Query(default=None, ge=64, le=3840),
    ) -> StreamingResponse:
        if camera not in RECORDED_CAMERA_KEYS:
            raise HTTPException(
                status_code=400,
                detail={"code": "BAD_CAMERA", "message": "unknown camera role"},
            )

        initial_config = await get_config_async()
        if camera == "microscope" and camera not in active_camera_keys(initial_config):
            raise HTTPException(status_code=409, detail={"code": "CAMERA_DISABLED", "message": "显微通道未启用"})
        if camera == MICROSCOPE_ROI_KEY and (
            "microscope" not in active_camera_keys(initial_config) or not microscope_roi_enabled(initial_config)
        ):
            raise HTTPException(status_code=409, detail={"code": "CAMERA_DISABLED", "message": "显微 ROI 通道未启用"})

        async def frames() -> AsyncIterator[bytes]:
            last_sequence = -1
            try:
                while True:
                    if await request.is_disconnected():
                        return
                    started = time.monotonic()
                    try:
                        config = await get_config_async()
                        if camera not in recorded_camera_keys(config):
                            return
                        target_fps = (
                            microscope_capture_fps(config)
                            if camera in ("microscope", MICROSCOPE_ROI_KEY)
                            else 30
                        )
                        period = 1.0 / max(1, target_fps)
                        if w is not None:
                            last_sequence, jpeg = await asyncio.to_thread(
                                hardware.cameras.wait_for_frame,
                                config,
                                camera,
                                last_sequence,
                                2.0,
                                width=w,
                            )
                        else:
                            last_sequence, jpeg = await asyncio.to_thread(
                                hardware.cameras.wait_for_frame,
                                config,
                                camera,
                                last_sequence,
                                2.0,
                            )
                        if await request.is_disconnected():
                            return
                        yield (
                            b"--frame\r\n"
                            b"Content-Type: image/jpeg\r\n"
                            + f"Content-Length: {len(jpeg)}\r\n".encode("ascii")
                            + b"Cache-Control: no-store\r\n\r\n"
                            + jpeg
                            + b"\r\n"
                        )
                    except RuntimeError:
                        await asyncio.sleep(0.25)
                        continue
                    await asyncio.sleep(max(0.0, period - (time.monotonic() - started)))
            except asyncio.CancelledError:
                return

        return StreamingResponse(
            frames(),
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/cameras/microscope/candidates")
    async def microscope_candidates() -> ApiEnvelope:
        config = await get_config_async()
        devices = await asyncio.to_thread(hardware.cameras.microscope_candidates, config)
        return envelope({"devices": devices})

    @app.post("/api/cameras/wrists/identify")
    async def identify_wrist_cameras() -> ApiEnvelope:
        record_status = await asyncio.to_thread(recorder.status)
        if recorder.camera_configuration_busy() or record_status.get("active") or record_status.get("recording"):
            raise HTTPException(status_code=409, detail={"message": "请先结束录制会话，再识别相机"})
        try:
            config = await get_config_async()
            devices = await asyncio.to_thread(hardware.cameras.identify_wrists, config)
            return envelope({"devices": devices})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"message": str(exc)}) from exc

    @app.post("/api/cameras/wrists/bind")
    async def bind_wrist_cameras(payload: dict[str, str]) -> ApiEnvelope:
        record_status = await asyncio.to_thread(recorder.status)
        if recorder.camera_configuration_busy() or record_status.get("active") or record_status.get("recording"):
            raise HTTPException(status_code=409, detail={"message": "请先结束录制会话，再更改相机绑定"})
        try:
            config = await get_config_async()
            cameras = await asyncio.to_thread(
                hardware.cameras.wrist_binding, config, payload.get("left", ""), payload.get("right", "")
            )
            config["cameras"] = cameras
            saved = await asyncio.to_thread(settings.save_config, config)
            probe = await asyncio.to_thread(hardware.cameras.reconnect, saved)
            return envelope({"cameras": saved["cameras"], "connected": probe.ok, "message": probe.message})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"message": str(exc)}) from exc

    # 枚举系统相机设备。
    @app.get("/api/cameras/enumerate")
    async def camera_enumerate_all() -> ApiEnvelope:
        config = await get_config_async()
        devices = await asyncio.to_thread(hardware.cameras.enumerate_devices, config)
        return envelope({"devices": devices})

    # 自动识别通往 PICO 网段的本机网口；可同时接收操作员刚修正的 PICO IP。
    @app.post("/api/pico/network/auto-configure")
    async def pico_network_auto_configure(
        payload: Annotated[dict[str, Any] | None, Body()] = None,
    ) -> ApiEnvelope:
        control_watchdog.require_ready()
        pico = (await get_config_async())["picoVision"]
        target_ip = str((payload or {}).get("picoIp", "")).strip() or pico["ip"]
        while True:
            try:
                network = await asyncio.to_thread(detect_pico_network, target_ip, preferred_gateway=pico.get("gateway", ""))
            except PicoNetworkDetectionError as exc:
                raise HTTPException(
                    status_code=503,
                    detail={"code": "PICO_NETWORK_DETECTION_FAILED", "message": str(exc)},
                ) from exc
            async with settings_write_lock:
                saved = await get_config_async()
                current = saved["picoVision"]
                if current["ip"] != pico["ip"] or current.get("gateway") != pico.get("gateway"):
                    # 探测期间有人改了网络目标，按新地址再探测一次。
                    if current["ip"] != pico["ip"]:
                        target_ip = current["ip"]
                    pico = current
                    continue
                gateway = str(network.get("gateway", "")).strip()
                fields = {"ip": target_ip, "ifIndex": int(network["ifIndex"])}
                if gateway:
                    fields["gateway"] = gateway
                changed = any(current.get(key) != value for key, value in fields.items())
                control_watchdog.require_ready()
                if changed:
                    current.update(fields)
                    saved = await asyncio.to_thread(settings.save_config, saved, source="pico-network-auto")
                break
        network["changed"] = changed
        (logs.info if changed else logs.debug)(
            "[CAMERA]",
            f"PICO network selected {network['interfaceAlias']} IF {network['ifIndex']} "
            f"{network['localIp']}/{network['prefixLength']} gateway={gateway or '-'}",
        )
        return envelope({"network": network, "config": saved})

    # 连接 PICO ADB 设备。
    @app.post("/api/pico/adb/connect")
    async def pico_adb_connect() -> ApiEnvelope:
        config = await get_config_async()
        result = await asyncio.to_thread(hardware.pico.connect, config)
        logs.info("[CAMERA]", result.message)
        return envelope(result.__dict__)

    # 启动 PICO 视觉服务。
    @app.post("/api/pico/vision/start")
    async def pico_vision_start() -> ApiEnvelope:
        config = await get_config_async()
        result = await asyncio.to_thread(hardware.pico.start_vision, config)
        logs.info("[CAMERA]", result.message)
        return envelope(result.__dict__)

    # 停止 PICO 视觉服务。
    @app.post("/api/pico/vision/stop")
    async def pico_vision_stop() -> ApiEnvelope:
        config = await get_config_async()
        result = await asyncio.to_thread(hardware.pico.stop_vision, config)
        logs.info("[CAMERA]", result.message)
        return envelope(result.__dict__)

    # 检查 PICO 设备状态。
    @app.post("/api/pico/status/check")
    async def pico_status_check() -> ApiEnvelope:
        config = await get_config_async()
        result = await asyncio.to_thread(hardware.pico.status, config)
        logs.info("[CAMERA]", result.message)
        return envelope(result.__dict__)

    # 创建数据录制会话。
    @app.post("/api/record/session/create")
    async def create_record_session(payload: dict[str, Any]) -> ApiEnvelope:
        dataset_name = payload.get("dataset_name", "dataset")
        task = payload.get("task", "")
        try:
            selected = participation(payload["participation"]) if payload.get("participation") is not None else None
            await require_hardware_recognized("record", require_camera=True, require_gripper=bool(selected["grippers"]) if selected else True, selected=selected)
            if await native_teleop_enabled_async():
                await stop_aux_native_teleop_sources("record session create")
            result = await recorder.start_session(str(dataset_name), str(task), selected) if selected else await recorder.start_session(str(dataset_name), str(task))
            return envelope(result)
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except (ValueError, RuntimeError) as exc:
            if "dataset numeric channel order is not compatible" in str(exc):
                raise HTTPException(status_code=409, detail={"code": "DATASET_CONTRACT_INCOMPATIBLE", "message": str(exc)}) from exc
            if "dataset directory already contains non-native files" in str(exc):
                raise HTTPException(status_code=409, detail={"code": "DATASET_DIRECTORY_CONFLICT", "message": str(exc)}) from exc
            if "Parquet magic bytes not found in footer" in str(exc):
                raise HTTPException(status_code=409, detail={"code": "DATASET_PARQUET_INVALID", "message": str(exc)}) from exc
            if "native LeRobot dataset is required" in str(exc):
                raise HTTPException(
                    status_code=503,
                    detail={"code": "NATIVE_DATASET_UNAVAILABLE", "message": str(exc)},
                ) from exc
            code = "RECORDING_BUSY" if str(exc) == "record session already active" else "RECORDING_START_FAILED"
            raise HTTPException(status_code=409, detail={"code": code, "message": str(exc)}) from exc

    # 保存当前录制片段。
    @app.post("/api/record/episode/save")
    async def save_episode() -> ApiEnvelope:
        try:
            await stop_aux_native_teleop_sources("record episode save")
            result = await recorder.save_episode()
            return envelope(result)
        except DatasetSaveError as exc:
            raise HTTPException(status_code=500, detail={"code": "RECORDING_SAVE_FAILED", "message": str(exc)}) from exc
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail={"code": "RECORDING_NOT_ACTIVE", "message": str(exc)}) from exc

    # 丢弃当前录制片段。
    @app.post("/api/record/episode/discard")
    async def discard_episode() -> ApiEnvelope:
        try:
            if await native_teleop_enabled_async():
                await stop_aux_native_teleop_sources("record episode discard")
            result = await recorder.discard_episode()
            return envelope(result)
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail={"code": "RECORDING_NOT_ACTIVE", "message": str(exc)}) from exc

    # 结束当前录制会话。
    @app.post("/api/record/session/finish")
    async def finish_session() -> ApiEnvelope:
        await stop_aux_native_teleop_sources("record session finish")
        result = await recorder.finish_session()
        return envelope(result)

    # 跳过录制重置步骤。
    @app.post("/api/record/reset/skip")
    async def skip_reset() -> ApiEnvelope:
        try:
            if await native_teleop_enabled_async():
                record_state = await asyncio.to_thread(recorder.status)
                if bool(record_state.get("resetPending")) and not bool(record_state.get("resetReady")):
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "RECORD_RESET_NOT_READY",
                            "message": "record reset work origin is not ready",
                        },
                    )
                await stop_aux_native_teleop_sources("record reset skip")
            result = await recorder.skip_reset()
            return envelope(result)
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            message = str(exc)
            code = (
                "RECORD_RESET_NOT_READY"
                if "reset is not ready" in message or "reset work origin" in message
                else "RECORDING_NOT_ACTIVE"
            )
            raise HTTPException(status_code=409, detail={"code": code, "message": str(exc)}) from exc

    # 查询录制状态。
    @app.get("/api/record/status")
    async def record_status() -> ApiEnvelope:
        return envelope(await asyncio.to_thread(recorder.status))

    # 列出数据集。
    @app.get("/api/replay/status")
    async def replay_status() -> ApiEnvelope:
        return envelope(replay.status())

    @app.post("/api/replay/stop")
    async def replay_stop() -> ApiEnvelope:
        return envelope(await replay.stop())

    @app.post("/api/datasets/{dataset_id}/episodes/{episode_id}/replay/inspect")
    async def replay_inspect(dataset_id: str, episode_id: str, payload: dict[str, Any] | None = None) -> ApiEnvelope:
        try:
            return envelope(await replay.inspect(dataset_id, episode_id, (payload or {}).get("participation"), float((payload or {}).get("speed", .25))))
        except (TypeError, ValueError, RuntimeError, FileNotFoundError) as exc:
            raise HTTPException(409, detail={"code": "REPLAY_REJECTED", "message": str(exc)}) from exc

    @app.post("/api/datasets/{dataset_id}/episodes/{episode_id}/replay/start", dependencies=[Depends(single_settings_writer)])
    async def replay_start(dataset_id: str, episode_id: str, payload: dict[str, Any]) -> ApiEnvelope:
        if payload.get("confirmMotion") is not True:
            raise HTTPException(400, detail={"code": "REPLAY_CONFIRM_REQUIRED", "message": "请确认起点对齐及真机运动"})
        try:
            return envelope(await replay.start(dataset_id, episode_id, float(payload.get("speed", .25)), payload.get("participation")))
        except (TypeError, ValueError, RuntimeError) as exc:
            raise HTTPException(409, detail={"code": "REPLAY_REJECTED", "message": str(exc)}) from exc

    @app.get("/api/datasets")
    async def list_datasets() -> ApiEnvelope:
        datasets = await asyncio.to_thread(recorder.list_datasets)
        return envelope({"datasets": datasets})

    # 创建数据集。
    @app.post("/api/datasets")
    async def create_dataset(payload: dict[str, Any]) -> ApiEnvelope:
        try:
            return envelope(await asyncio.to_thread(recorder.create_dataset, payload))
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": "NATIVE_DATASET_UNAVAILABLE", "message": str(exc)},
            ) from exc

    # 更新 Hugging Face Hub 上传开关，不接收或保存 token。
    @app.patch("/api/datasets/hub")
    async def update_dataset_hub(payload: dict[str, Any]) -> ApiEnvelope:
        return envelope(await asyncio.to_thread(recorder.update_hub_settings, payload))

    # 更新指定数据集元信息。
    @app.patch("/api/datasets/{dataset_id}")
    async def update_dataset(dataset_id: str, payload: dict[str, Any]) -> ApiEnvelope:
        try:
            return envelope(await asyncio.to_thread(recorder.update_dataset, dataset_id, payload))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "DATASET_NOT_FOUND", "message": dataset_id}) from exc

    # 删除指定数据集。
    @app.delete("/api/datasets/{dataset_id}")
    async def delete_dataset(dataset_id: str) -> ApiEnvelope:
        try:
            return envelope(await asyncio.to_thread(recorder.delete_dataset, dataset_id))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "DATASET_NOT_FOUND", "message": dataset_id}) from exc
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "DATASET_DELETE_REFUSED", "message": str(exc)},
            ) from exc

    # 保存指定数据集的审核结果。
    @app.post("/api/datasets/{dataset_id}/review/save")
    async def save_dataset_review(dataset_id: str) -> ApiEnvelope:
        try:
            return envelope(await asyncio.to_thread(recorder.save_review, dataset_id))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "DATASET_NOT_FOUND", "message": dataset_id}) from exc

    # 导出指定数据集。
    @app.post("/api/datasets/{dataset_id}/export")
    async def export_dataset(dataset_id: str) -> ApiEnvelope:
        try:
            return envelope(await asyncio.to_thread(recorder.export_dataset, dataset_id))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "DATASET_NOT_FOUND", "message": dataset_id}) from exc

    # 查询指定数据集统计信息。
    @app.get("/api/datasets/{dataset_id}/stats")
    async def dataset_stats(dataset_id: str) -> ApiEnvelope:
        try:
            return envelope(await asyncio.to_thread(recorder.dataset_stats, dataset_id))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "DATASET_NOT_FOUND", "message": dataset_id}) from exc

    # 拆分指定数据集。
    @app.post("/api/datasets/{dataset_id}/split")
    async def split_dataset(dataset_id: str, payload: dict[str, Any]) -> ApiEnvelope:
        try:
            return envelope(await asyncio.to_thread(recorder.split_dataset, dataset_id, payload))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "DATASET_NOT_FOUND", "message": dataset_id}) from exc

    # 清理指定数据集。
    @app.post("/api/datasets/{dataset_id}/clean")
    async def clean_dataset(dataset_id: str, payload: dict[str, Any]) -> ApiEnvelope:
        try:
            return envelope(await asyncio.to_thread(recorder.clean_dataset, dataset_id, payload))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "DATASET_NOT_FOUND", "message": dataset_id}) from exc

    # 推送指定数据集到外部目标。
    @app.post("/api/datasets/{dataset_id}/push")
    async def push_dataset(dataset_id: str, payload: dict[str, Any]) -> ApiEnvelope:
        try:
            return envelope(await asyncio.to_thread(recorder.push_dataset, dataset_id, payload))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "DATASET_NOT_FOUND", "message": dataset_id}) from exc
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail={"code": "DATASET_PUSH_FAILED", "message": str(exc)}) from exc

    # 查询指定数据集片段详情。
    @app.get("/api/datasets/{dataset_id}/episodes/{episode_id}")
    async def dataset_episode_detail(dataset_id: str, episode_id: str) -> ApiEnvelope:
        """Return one episode review detail in the standard envelope."""
        try:
            return envelope(await asyncio.to_thread(recorder.episode_detail, dataset_id, episode_id))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "EPISODE_NOT_FOUND", "message": episode_id}) from exc

    # 更新指定数据集片段信息。
    @app.patch("/api/datasets/{dataset_id}/episodes/{episode_id}")
    async def update_dataset_episode(dataset_id: str, episode_id: str, payload: dict[str, Any]) -> ApiEnvelope:
        try:
            return envelope(await asyncio.to_thread(recorder.update_episode, dataset_id, episode_id, payload))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "EPISODE_NOT_FOUND", "message": episode_id}) from exc

    # 删除指定数据集片段。
    @app.delete("/api/datasets/{dataset_id}/episodes/{episode_id}")
    async def delete_dataset_episode(dataset_id: str, episode_id: str) -> ApiEnvelope:
        try:
            return envelope(await asyncio.to_thread(recorder.delete_episode, dataset_id, episode_id))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "EPISODE_NOT_FOUND", "message": episode_id}) from exc

    # 下载指定数据集文件。
    @app.get("/api/datasets/{dataset_id}/file")
    async def dataset_file(dataset_id: str, path: str) -> FileResponse:
        try:
            target = await asyncio.to_thread(recorder.resolve_file, dataset_id, path)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "FILE_NOT_FOUND", "message": path}) from exc
        except ControlLeaseUnavailable as exc:
            raise HTTPException(status_code=409, detail={"code": "CONTROL_LEASE_UNAVAILABLE", "message": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail={"code": "BAD_FILE_PATH", "message": str(exc)}) from exc
        return FileResponse(target)

    # 获取指定数据集帧图像。
    @app.get("/api/datasets/{dataset_id}/frame_image")
    async def dataset_frame_image(dataset_id: str, episode_id: str, camera: str, frame: int) -> Response:
        try:
            jpeg = await asyncio.to_thread(recorder.resolve_frame_image, dataset_id, episode_id, camera, frame)
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=404,
                detail={"code": "FRAME_IMAGE_NOT_FOUND", "message": f"{episode_id}:{camera}:{frame}"},
            ) from exc
        return Response(content=jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    # 推送遥测、日志与运行状态的 WebSocket 通道。
    # 遥测出口：将服务采样与日志推给界面。先看此循环如何刷新缓存，再回到 TelemetryHub 的组帧逻辑。
    @app.websocket("/ws")
    async def websocket_endpoint(ws: WebSocket) -> None:
        await ws.accept()
        send_lock = asyncio.Lock()

        async def send_json(message: dict[str, Any]) -> None:
            # 租约通知和遥测共用连接，避免并发发送触发底层 drain 断言。
            async with send_lock:
                await ws.send_json(message)
        shutdown_task = app.state.shutdown_task
        if shutdown_task is not None:
            if not shutdown_task.done():
                shutdown_task.cancel()
            app.state.shutdown_task = None
            logs.info("[BACKEND]", "runtime shutdown cancelled; WebSocket client reconnected")
        client_token = id(ws)
        last_log_id = 0
        polling_errors = PollingErrorLog(logs)
        last_loop_error = ""
        last_loop_error_at = 0.0
        # 缓存低频健康读取，但 DDS 源有效期优先于界面刷新周期。
        cached_health = HalHealth(
            ltdmc_ok=False, omega7_ok=False, version="unknown", uptime_s=0,
            connected=False,
            mode=str(os.environ.get("APPSTATION_HAL_MODE") or startup_config.get("hal", {}).get("mode", "real")),
        )
        last_health_at = float("-inf")
        cached_motion_state: dict[str, Any] | None = None
        cached_omega_hands: list[dict[str, Any]] | None = None
        cached_force_state: dict[str, Any] | None = None
        last_motion_state_at = 0.0
        last_omega_state_at = 0.0
        last_force_state_at = 0.0
        # 30Hz upstream is plenty for charts/UI; the underlying motion thread runs at 1kHz.
        # Higher rates were the dominant source of frontend jank.
        ws_period = float(os.environ.get("APPSTATION_WS_PERIOD_SEC", "0.033"))
        health_period = float(os.environ.get("APPSTATION_HEALTH_PERIOD_SEC", "1.0"))
        state_period = float(os.environ.get("APPSTATION_HAL_STATE_PERIOD_SEC", "0.05"))
        control_session_id: str | None = None
        receive_task: asyncio.Task[None] | None = None
        interruption_reported = False
        last_force_safety: tuple[Any, ...] | None = None

        async def receive_control_connection() -> None:
            try:
                while True:
                    # 只监听真实断开，不要求页面主线程定时应答。
                    await ws.receive_json()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if control_session_id is not None:
                    control_watchdog.remove(control_session_id)
                logs.event(
                    "[BACKEND]", "WARNING", "ws_receive_ended", component="WS",
                    errorType=type(exc).__name__, closeCode=getattr(exc, "code", None),
                    reason=str(exc),
                )

        app.state.ws_clients.add(client_token)
        try:
            # HAL 续租独立于页面和遥测组帧，控制连接仍保持单一所有者。
            if getattr(ws, "query_params", {}).get("mode") != "observe":
                if control_watchdog.clients:
                    await ws.close(code=1008, reason="another browser owns control; use ?mode=observe")
                    return
                control_session_id = control_watchdog.register(send_json)
                receive_task = asyncio.create_task(receive_control_connection(), name="browser-control-connection")
            while True:
                try:
                    now = time.monotonic()
                    health_source_expired = (
                        cached_health.source_valid_until_ms is not None
                        and int(time.time() * 1000) > cached_health.source_valid_until_ms
                    )
                    if now - last_health_at >= health_period or health_source_expired:
                        try:
                            cached_health = await hal.health()
                            polling_errors.recovered("health refresh")
                        except Exception as exc:  # noqa: BLE001
                            # 读取失败即标记当前状态不可用，不能延用旧 connected=True。
                            cached_health = HalHealth(
                                ltdmc_ok=False, omega7_ok=False, version="unknown", uptime_s=0,
                                connected=False, mode=cached_health.mode, message=str(exc),
                            )
                            polling_errors.failed("health refresh", "[HAL]", f"health refresh failed: {exc}")
                        last_health_at = now
                    hal_health = cached_health
                    active_config = await get_config_async()

                    motion_state: dict[str, Any] | None = None
                    if hal_health.connected and hal_health.ltdmc_ok:
                        if now - last_motion_state_at >= state_period:
                            last_motion_state_at = now
                            try:
                                # 运动轴状态变化快，但 50ms 缓存足够支撑 UI，并减少 HAL HTTP 往返。
                                cached_motion_state = await hal.motion_state()
                                polling_errors.recovered("motion state")
                            except RuntimeError as exc:
                                cached_motion_state = None
                                polling_errors.failed("motion state", "[HAL]", f"motion state failed: {exc}")
                        motion_state = cached_motion_state
                    motion_positions = None
                    motion_pulses = None
                    motion_estop_active = None
                    motion_enabled = None
                    motion_axis_enabled = None
                    motion_axis_enabled_confirmed = None
                    if motion_state is not None:
                        raw_positions = motion_state.get("positions")
                        if isinstance(raw_positions, list) and len(raw_positions) == 12:
                            motion_positions = [float(value) for value in raw_positions]
                        raw_pulses = motion_state.get("pulses")
                        if isinstance(raw_pulses, list) and len(raw_pulses) == 12:
                            motion_pulses = [float(value) for value in raw_pulses]
                        if motion_positions is not None:
                            motion_positions = relative_motion_positions(
                                active_config,
                                motion_positions,
                                motion_pulses,
                            )
                        if isinstance(motion_state.get("estop_active"), bool):
                            motion_estop_active = bool(motion_state["estop_active"])
                        raw_enabled = motion_state.get("enabled")
                        if isinstance(raw_enabled, list) and len(raw_enabled) == 12:
                            left_axis_enabled = normalize_motion_axis_enabled("left", raw_enabled[:6])
                            right_axis_enabled = normalize_motion_axis_enabled("right", raw_enabled[6:12])
                            motion_axis_enabled = {
                                "left": left_axis_enabled,
                                "right": right_axis_enabled,
                            }
                            left_known_enabled = [value for value in left_axis_enabled if value is not None]
                            right_known_enabled = [value for value in right_axis_enabled if value is not None]
                            motion_enabled = {
                                "left": (
                                    all(value is True for value in left_known_enabled)
                                    if left_known_enabled
                                    else None
                                ),
                                "right": (
                                    all(value is True for value in right_known_enabled)
                                    if right_known_enabled
                                    else None
                                ),
                            }
                        elif isinstance(raw_enabled, dict):
                            raw_left_enabled = raw_enabled.get("left")
                            raw_right_enabled = raw_enabled.get("right")
                            motion_enabled = {
                                "left": raw_left_enabled if isinstance(raw_left_enabled, bool) else None,
                                "right": raw_right_enabled if isinstance(raw_right_enabled, bool) else None,
                            }
                        raw_enabled_confirmed = motion_state.get("enabled_confirmed")
                        if (isinstance(raw_enabled_confirmed, list) and len(raw_enabled_confirmed) == 12
                                and all(type(value) is bool for value in raw_enabled_confirmed)):
                            motion_axis_enabled_confirmed = {
                                "left": list(raw_enabled_confirmed[:6]),
                                "right": list(raw_enabled_confirmed[6:12]),
                            }
                    omega_hands: list[dict[str, Any]] | None = None
                    if hal_health.connected and hal_health.omega7_ok:
                        if now - last_omega_state_at >= state_period:
                            last_omega_state_at = now
                            try:
                                # Omega.7 状态随遥操作连接一起推送，前端再按逻辑连接过滤显示。
                                omega_state = await hal.omega_state()
                                polling_errors.recovered("omega state")
                                raw_hands = omega_state.get("hands")
                                cached_omega_hands = [
                                    item for item in raw_hands if isinstance(item, dict)
                                ] if isinstance(raw_hands, list) else None
                                if cached_omega_hands is not None:
                                    emit_omega_device_logs(logs, active_config, cached_omega_hands)
                            except RuntimeError as exc:
                                cached_omega_hands = None
                                polling_errors.failed("omega state", "[HAL]", f"omega state failed: {exc}")
                        omega_hands = cached_omega_hands
                    force_state: dict[str, Any] | None = None
                    force_source = str(active_config.get("force", {}).get("source", "hkvl_serial")).lower()
                    if force_source == "hkvl_serial" and hal_health.connected:
                        if now - last_force_state_at >= min(state_period, 0.02):
                            last_force_state_at = now
                            try:
                                cached_force_state = await hal.force_state()
                                polling_errors.recovered("HAL force state")
                            except RuntimeError as exc:
                                cached_force_state = None
                                polling_errors.failed("HAL force state", "[FORCE]", f"HAL force state failed: {exc}")
                        force_state = cached_force_state
                    safety = force_state.get("safety") if isinstance(force_state, dict) else None
                    if isinstance(safety, dict):
                        pico_teleop.set_force_latched(bool(safety.get("latched")))
                        safety_signature = tuple(safety.get(key) for key in ("latched", "reason", "side", "channel"))
                        if safety_signature != last_force_safety:
                            logs.event(
                                "[SAFETY]", "WARNING" if safety.get("latched") else "INFO",
                                "hal_safety_state", component="SAFETY",
                                latched=safety.get("latched"), reason=safety.get("reason"),
                                side=safety.get("side"), channel=safety.get("channel"),
                                value=safety.get("value"), canAcknowledge=safety.get("canAcknowledge"),
                            )
                            last_force_safety = safety_signature
                    hal_ok = hal_health.connected and (
                        hal_health.mode != "real" or (hal_health.ltdmc_ok and motion_state is not None)
                    )
                    active_native_gripper_status = None
                    if gripper_router.is_native(active_config) or gripper_router.is_pgea(active_config):
                        try:
                            active_native_gripper_status = await gripper_router.status(active_config)
                        except Exception as exc:
                            # 夹爪状态失败只影响夹爪；运动、力状态与日志仍须送达。
                            message = f"gripper status unavailable: {exc}"
                            active_native_gripper_status = {
                                "ok": False, "message": message, "nativeManaged": gripper_router.is_native(active_config),
                                "pgeaManaged": gripper_router.is_pgea(active_config),
                                "positionMm": {"left": -1.0, "right": -1.0},
                                "sides": {
                                    side: {"ok": False, "positionMm": -1.0, "message": message}
                                    for side in ("left", "right")
                                },
                            }
                            logs.event(
                                "[GRIPPER]", "ERROR", "status_unavailable", component="GRIPPER",
                                rate_key="ws_gripper_status_unavailable", rate_ms=2000, message=str(exc),
                            )
                    frame = await asyncio.to_thread(
                        telemetry.next_frame,
                        motion_positions,
                        motion_estop_active=motion_estop_active,
                        motion_enabled=motion_enabled,
                        motion_axis_enabled=motion_axis_enabled,
                        motion_axis_enabled_confirmed=motion_axis_enabled_confirmed,
                        omega_hands=omega_hands,
                        force_state=force_state,
                        native_gripper_status=active_native_gripper_status,
                        pico_teleop_status=pico_teleop.status(active_config),
                        hal_ok=hal_ok,
                        config=active_config,
                    )
                    frame.halOk = frame.halOk and hal_ok
                    if motion_estop_active:
                        recorder.interrupt_for_safety()
                    frame.processStatus[0].label = "HalServer.exe" if hal_health.mode == "real" else "Test HAL boundary"
                    frame.processStatus[0].status = "running" if hal_health.connected else "error"
                    await send_json({"type": "telemetry", "data": frame.model_dump(mode="json")})
                    if recorder.safety_interrupted:
                        if not interruption_reported:
                            await send_json({"type": "record_status", "data": await asyncio.to_thread(recorder.status)})
                            interruption_reported = True
                    else:
                        interruption_reported = False
                    # 日志和遥测走同一条 WebSocket，前端不需要再轮询日志接口。
                    for entry in logs.entries_after(last_log_id):
                        await send_json({"type": "log", "data": entry.model_dump(mode="json")})
                        last_log_id = max(last_log_id, entry.id)
                    await asyncio.sleep(ws_period)
                except WebSocketDisconnect:
                    return
                except Exception as exc:
                    if ws.client_state != WebSocketState.CONNECTED:
                        return
                    now = time.monotonic()
                    message = str(exc)
                    if message != last_loop_error or now - last_loop_error_at > 2:
                        logs.error("[BACKEND]", f"websocket telemetry loop recovered: {message}")
                        last_loop_error = message
                        last_loop_error_at = now
                    await asyncio.sleep(0.1)
        except WebSocketDisconnect:
            return
        finally:
            polling_errors.flush()
            app.state.ws_clients.discard(client_token)
            if control_session_id is not None:
                control_watchdog.remove(control_session_id)
            if receive_task is not None:
                receive_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await receive_task

    return app


# 传输选择集中在这里：test 使用替身；real 走 DDS。client.py 中仍存在的 HTTP 类不是当前默认链路。
def make_hal_client(config: dict[str, Any], logs: LogService) -> HalClient:
    # HAL 模式优先读取环境变量，方便测试脚本覆盖持久化配置。
    env_mode = os.environ.get("APPSTATION_HAL_MODE")
    hal_config = config.get("hal", {})
    mode = str(env_mode or hal_config.get("mode", "real")).lower()
    if mode != "real":
        logs.info("[HAL]", "Test HAL mode enabled")
        return TestHalClient(logs)

    transport = str(os.environ.get("APPSTATION_HAL_TRANSPORT") or hal_config.get("transport", "dds")).lower()
    if transport == "http":
        raise RuntimeError("HTTP HAL transport is disabled for real HAL; use APPSTATION_HAL_TRANSPORT=dds")
    if transport != "dds":
        raise RuntimeError(f"Unsupported APPSTATION_HAL_TRANSPORT: {transport}")
    domain_id = int(
        os.environ.get("APPSTATION_DDS_DOMAIN_ID") or hal_config.get("ddsDomainId", DEFAULT_DDS_DOMAIN_ID)
    )
    logs.warning("[HAL]", f"Real HAL DDS transport enabled: domain={domain_id}")
    try:
        return DdsHalClient(logs, domain_id=domain_id)
    except RuntimeError as exc:
        raise RuntimeError(f"Real HAL DDS transport failed to start: {exc}") from exc
