# 阅读导航 04｜后端业务与采集
# 职责：大寰 PGEA-2-10-O-S 双侧夹爪后台循环服务（含过热降力/保护、急停保持、断使能锁存与采样历史缓存）。
# 先看：Thermal → GripperLoop → PgeaGripperService。
# 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。

"""大寰 PGEA-2-10-O-S 电动夹爪后台循环与双侧管理服务（移植自新平台 runtime/gripper_loop.py）。"""

from __future__ import annotations

import enum
import math
import os
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any

from backend.core.gripper_protection import protected_gripper_target_mm
from backend.core.pgea_modbus import GRIP_STATE_TEXT, GripState
from backend.drivers.gripper_pgea import (
    GripperDisabledError,
    GripperState,
    LoopbackTransport,
    PGEAGripper,
    PGEASim,
    SerialTransport,
    Transport,
)

FAULT_OK = 0
FAULT_COMM = 1
GRIP_NOT_INITIALIZED_MSG = 255
PGEA_SAMPLE_HISTORY_FORMAT = "pgea_seq_monotonicUs_pv_sv_cv_permille_cur_init_grip_err_temp_enabled_v1"
HARDWARE_SIDES = ("left", "right")


class Thermal(enum.IntEnum):
    NORMAL = 0
    DERATED = 1
    PROTECT = 2  # 过热保护：拒收指令（默认原地最小力保持，可配置为张开）


THERMAL_TEXT: dict[Thermal, str] = {
    Thermal.NORMAL: "正常",
    Thermal.DERATED: "过热降力",
    Thermal.PROTECT: "过热保护",
}


@dataclass
class GripperCommand:
    opening_mm: float
    force_pct: int = 20
    speed_pct: int = 50


@dataclass
class GripperLoopConfig:
    temp_every: int = 5
    derate_c: float = 70.0
    release_c: float = 82.0
    hysteresis_c: float = 5.0
    derate_force_pct: int = 20
    min_force_pct: int = 20
    overheat_action: str = "hold"  # "hold" | "open"
    release_permille: int = 1000
    hold_speed_pct: int = 20
    watchdog_s: float = 0.2
    max_consecutive_errors: int = 3


@dataclass
class GripperSnapshot:
    stamp: float
    stamp_unix_ms: int
    seq: int
    online: bool
    initialized: bool
    enabled: bool
    disable_latched: bool
    watchdog_holding: bool
    opening_mm: float
    position_permille: int
    init_state: int
    grip_state: int
    force_pct: int
    current_raw: int
    temperature_c: int | None
    error_code: int
    error_text: str
    thermal: Thermal
    fault_code: int
    fault_text: str
    loop_rate_hz: float
    stats: dict[str, int] = field(default_factory=dict)


class GripperLoop:
    """单个 PGEA 夹爪的串口主循环，保证断使能抢占、过热保护与急停保持按固定顺序执行。"""

    def __init__(
        self,
        gripper: PGEAGripper,
        config: GripperLoopConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
        *,
        on_thermal_protect: Callable[[int | None], None] | None = None,
    ) -> None:
        self.g = gripper
        self.cfg = config or GripperLoopConfig()
        self.clock = clock
        self._on_thermal_protect = on_thermal_protect
        self._lock = threading.Lock()
        self._pending: GripperCommand | None = None
        self._last_cmd: GripperCommand | None = None
        self._disable_req = threading.Event()
        self._teleop_active = False
        self._estop_latched = False
        self._estop_hold_done = False
        self._last_cmd_t = clock()
        self._commanded_since_hold = False
        self._holding = False
        self._thermal = Thermal.NORMAL
        self._temp: int | None = None
        self._state: GripperState | None = None
        self._cycle = 0
        self._seq = 0
        self._errors = 0
        self._fault_code = FAULT_OK
        self._fault_text = ""
        self._prev_step_t: float | None = None
        self._rate = 0.0
        self._calls: list[tuple[Callable[[PGEAGripper], Any], Future[Any]]] = []
        self.stats: dict[str, int] = {
            "commands_accepted": 0,
            "commands_superseded": 0,
            "commands_sent": 0,
            "commands_refused": 0,
            "disables": 0,
            "thermal_derates": 0,
            "thermal_protects": 0,
            "comm_errors": 0,
        }

    def submit(self, cmd: GripperCommand) -> bool:
        with self._lock:
            if self._estop_latched or self.g.disabled_latched or self._thermal == Thermal.PROTECT:
                self.stats["commands_refused"] += 1
                return False
            if self._pending is not None:
                self.stats["commands_superseded"] += 1
            self._pending = cmd
            self._last_cmd_t = self.clock()
            self.stats["commands_accepted"] += 1
            return True

    def manual_submit(self, cmd: GripperCommand) -> str:
        """网页手动开合：遥操作激活时拒绝抢占；急停/断使能/过热保护时拒绝。返回空串表示已接受。"""
        with self._lock:
            if self._teleop_active:
                return "遥操作 / 录制中，夹爪由手柄控制"
        return "" if self.submit(cmd) else "急停锁存、断使能或过热保护中，指令被拒"

    def request_disable(self) -> None:
        self._disable_req.set()

    def call_in_loop(self, fn: Callable[[PGEAGripper], Any]) -> Future[Any]:
        fut: Future[Any] = Future()
        with self._lock:
            self._calls.append((fn, fut))
        return fut

    def set_teleop_active(self, active: bool) -> None:
        with self._lock:
            if active and not self._teleop_active:
                self._last_cmd_t = self.clock()
            self._teleop_active = active

    def set_estop_latched(self, latched: bool) -> None:
        with self._lock:
            if latched and not self._estop_latched:
                self._estop_hold_done = False
                self._pending = None
            self._estop_latched = latched

    def step(self) -> GripperSnapshot:
        now = self.clock()
        if self._prev_step_t is not None and now > self._prev_step_t:
            inst = 1.0 / (now - self._prev_step_t)
            self._rate = inst if self._rate == 0.0 else 0.8 * self._rate + 0.2 * inst
        self._prev_step_t = now

        if self._disable_req.is_set():
            self._disable_req.clear()
            self._drop_pending()
            self.stats["disables"] += 1
            self._guard(self.g.disable)

        self._read_state()
        self._thermal_guard()
        self._estop_hold()
        self._watchdog(now)
        self._run_calls()

        cmd = self._take_pending()
        if cmd is not None:
            if (
                self._disable_req.is_set()
                or self.g.disabled_latched
                or self._estop_latched
                or self._thermal == Thermal.PROTECT
            ):
                self.stats["commands_refused"] += 1
            else:
                self._holding = False
                self._send(cmd)

        self._cycle += 1
        return self._snapshot(now)

    def run(
        self,
        period_s: float,
        stop: threading.Event,
        on_snapshot: Callable[[GripperSnapshot], None],
    ) -> None:
        next_t = time.monotonic()
        while not stop.is_set():
            on_snapshot(self.step())
            next_t += period_s
            delay = next_t - time.monotonic()
            if delay > 0:
                stop.wait(delay)
            else:
                next_t = time.monotonic()

    def _drop_pending(self) -> None:
        with self._lock:
            self._pending = None

    def _take_pending(self) -> GripperCommand | None:
        with self._lock:
            cmd, self._pending = self._pending, None
            return cmd

    def _guard(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        try:
            out = fn(*args, **kwargs)
        except GripperDisabledError:
            self.stats["commands_refused"] += 1
            return None
        except Exception as exc:  # noqa: BLE001
            self._errors += 1
            self.stats["comm_errors"] += 1
            if self._errors >= self.cfg.max_consecutive_errors:
                self._fault_code, self._fault_text = FAULT_COMM, f"连续通信失败 {self._errors} 次：{exc}"
            return None
        if self._errors:
            self._errors = 0
            if self._fault_code == FAULT_COMM:
                self._fault_code, self._fault_text = FAULT_OK, ""
        return out

    def _read_state(self) -> None:
        with_temp = self._cycle % max(1, self.cfg.temp_every) == 0
        state = self._guard(self.g.read_state, with_temperature=with_temp)
        if state is not None:
            self._state = state
            self._seq += 1
            if state.temperature_raw is not None:
                self._temp = state.temperature_raw

    def _force_cap(self, force: int) -> int:
        capped = max(self.cfg.min_force_pct, min(100, int(force)))
        if self._thermal == Thermal.DERATED:
            capped = min(capped, self.cfg.derate_force_pct)
        return capped

    def _thermal_guard(self) -> None:
        if self._temp is None:
            return
        temp = self._temp
        if temp >= self.cfg.release_c and self._thermal != Thermal.PROTECT:
            self._thermal = Thermal.PROTECT
            self.stats["thermal_protects"] += 1
            self._drop_pending()
            if not self.g.disabled_latched:
                if self.cfg.overheat_action == "open":
                    self._guard(
                        self.g.move_to,
                        self.cfg.release_permille,
                        self.cfg.min_force_pct,
                        self.cfg.hold_speed_pct,
                        force_resend=True,
                    )
                else:
                    self._protective_hold()
            if self._on_thermal_protect is not None:
                try:
                    self._on_thermal_protect(temp)
                except Exception:  # noqa: BLE001
                    pass
        elif self.cfg.derate_c <= temp < self.cfg.release_c and self._thermal == Thermal.NORMAL:
            self._thermal = Thermal.DERATED
            self.stats["thermal_derates"] += 1
            if self._last_cmd is not None and not self.g.disabled_latched:
                self._send(self._last_cmd, force_resend=True)
        elif temp < self.cfg.derate_c - self.cfg.hysteresis_c and self._thermal != Thermal.NORMAL:
            self._thermal = Thermal.NORMAL

    def _protective_hold(self) -> None:
        state = self._state
        if state is None or not state.initialized or self.g.disabled_latched:
            return
        if state.grip_state == GripState.MOVING:
            self._guard(self.g.stop)
        elif state.grip_state == GripState.GRASPED:
            self._guard(
                self.g.move_to,
                state.position_permille,
                self.cfg.min_force_pct,
                self.cfg.hold_speed_pct,
                force_resend=True,
            )

    def _estop_hold(self) -> None:
        with self._lock:
            need = self._estop_latched and not self._estop_hold_done
        if not need or self._state is None:
            return
        self._protective_hold()
        with self._lock:
            self._estop_hold_done = True

    def _watchdog(self, now: float) -> None:
        with self._lock:
            active, last = self._teleop_active, self._last_cmd_t
        if active and not self._holding and self._commanded_since_hold and now - last > self.cfg.watchdog_s:
            self._holding = True
            self._commanded_since_hold = False

    def _run_calls(self) -> None:
        with self._lock:
            calls, self._calls = self._calls, []
        for fn, fut in calls:
            try:
                fut.set_result(fn(self.g))
            except Exception as exc:  # noqa: BLE001
                fut.set_exception(exc)

    def _send(self, cmd: GripperCommand, *, force_resend: bool = False) -> None:
        sent = self._guard(self._move, cmd, force_resend)
        if sent is not None:
            self._last_cmd = cmd
            self._commanded_since_hold = True
            if sent:
                self.stats["commands_sent"] += 1

    def _move(self, cmd: GripperCommand, force_resend: bool) -> bool:
        permille = round(cmd.opening_mm / self.g.stroke_mm * 1000.0)
        return self.g.move_to(permille, self._force_cap(cmd.force_pct), cmd.speed_pct, force_resend=force_resend)

    def _snapshot(self, now: float) -> GripperSnapshot:
        state = self._state
        protect = "已张开" if self.cfg.overheat_action == "open" else "已原地最小力保持"
        thermal_text = {
            Thermal.DERATED: f"温度 {self._temp} ℃：已降力至 {self.cfg.derate_force_pct}%",
            Thermal.PROTECT: f"温度 {self._temp} ℃：过热保护，{protect}并拒收指令，降温后自动恢复",
        }.get(self._thermal, "")
        fault = "；".join(part for part in (self._fault_text, thermal_text) if part)
        last_force = self._force_cap(self._last_cmd.force_pct) if self._last_cmd else 0
        return GripperSnapshot(
            stamp=now,
            stamp_unix_ms=int(time.time() * 1000),
            seq=self._seq,
            online=self._fault_code != FAULT_COMM and state is not None,
            initialized=bool(state and state.initialized),
            enabled=not self.g.disabled_latched,
            disable_latched=self.g.disabled_latched,
            watchdog_holding=self._holding,
            opening_mm=state.opening_mm if state else float("nan"),
            position_permille=state.position_permille if state else 0,
            init_state=state.init_state if state else 0,
            grip_state=(GRIP_NOT_INITIALIZED_MSG if not state or not state.initialized else int(state.grip_state) & 0xFF),
            force_pct=last_force,
            current_raw=state.current_raw if state else 0,
            temperature_c=self._temp,
            error_code=state.error_code if state else 0,
            error_text=(state.error_text if state and state.error_code else ""),
            thermal=self._thermal,
            fault_code=self._fault_code,
            fault_text=fault,
            loop_rate_hz=round(self._rate, 2),
            stats=dict(self.stats),
        )


def _loop_config_from_app_config(config: dict[str, Any]) -> GripperLoopConfig:
    gripper = config.get("gripper", {}) if isinstance(config.get("gripper"), dict) else {}
    return GripperLoopConfig(
        temp_every=max(1, int(gripper.get("tempEveryCycles", 5))),
        derate_c=float(gripper.get("derateC", 70.0)),
        release_c=float(gripper.get("releaseC", 82.0)),
        hysteresis_c=float(gripper.get("hysteresisC", 5.0)),
        derate_force_pct=min(max(int(gripper.get("derateForcePct", 20)), 20), 100),
        min_force_pct=min(max(int(gripper.get("minForcePct", 20)), 20), 100),
        overheat_action="open" if str(gripper.get("overheatAction", "hold")).lower() == "open" else "hold",
        release_permille=min(max(int(gripper.get("releasePermille", 1000)), 0), 1000),
        hold_speed_pct=min(max(int(gripper.get("holdSpeedPct", 20)), 1), 100),
        watchdog_s=max(0.05, float(gripper.get("watchdogSec", 0.2))),
        max_consecutive_errors=max(1, int(gripper.get("maxConsecutiveErrors", 3))),
    )


def _pgea_defaults(config: dict[str, Any]) -> tuple[int, int, float, float]:
    gripper = config.get("gripper", {}) if isinstance(config.get("gripper"), dict) else {}
    force_pct = min(max(int(gripper.get("forcePct", 20)), 20), 100)
    speed_pct = min(max(int(gripper.get("speedPct", 50)), 1), 100)
    stroke_mm = max(0.001, float(gripper.get("strokeMm", 10.0)))
    sample_hz = min(max(float(gripper.get("sampleHz", 30.0)), 1.0), 100.0)
    return force_pct, speed_pct, stroke_mm, sample_hz


class _SideWorker:
    """单侧 PGEA 夹爪后台线程与历史样本缓冲。"""

    def __init__(
        self,
        side: str,
        key: tuple[str, int, int, float, float, bool],
        gripper: PGEAGripper,
        loop: GripperLoop,
        sample_hz: float,
    ) -> None:
        self.side = side
        self.key = key
        self.gripper = gripper
        self.loop = loop
        self.sample_hz = sample_hz
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.latest: GripperSnapshot | None = None
        self.history: deque[list[int]] = deque(maxlen=512)
        self.last_command_ts = 0
        self.last_target_mm: float | None = None
        self._last_recorded_seq = 0
        self.thread = threading.Thread(
            target=self._run,
            name=f"pgea-gripper-{side}",
            daemon=True,
        )

    def start(self) -> None:
        self.thread.start()

    def _run(self) -> None:
        period_s = 1.0 / max(1.0, self.sample_hz)
        self.loop.run(period_s, self.stop_event, self._on_snapshot)

    def _on_snapshot(self, snap: GripperSnapshot) -> None:
        with self.lock:
            self.latest = snap
            if snap.online and snap.seq > self._last_recorded_seq:
                self._last_recorded_seq = snap.seq
                row = [
                    snap.seq,
                    int(snap.stamp * 1_000_000),
                    1 if math.isfinite(snap.opening_mm) else 0,
                    1,
                    1,
                    int(snap.position_permille),
                    int(snap.current_raw),
                    int(snap.init_state),
                    int(snap.grip_state),
                    int(snap.error_code),
                    int(snap.temperature_c) if snap.temperature_c is not None else -1000,
                    1 if snap.enabled else 0,
                ]
                self.history.append(row)

    def close(self) -> None:
        self.stop_event.set()
        if self.thread.is_alive():
            self.thread.join(timeout=1.5)
        try:
            self.gripper.close()
        except Exception:  # noqa: BLE001
            pass


class PgeaGripperService:
    """管理硬件左右两侧 PGEA-2-10-O-S 夹爪的生命周期、安全联动、手动/遥操下发与遥测采样。"""

    def __init__(
        self,
        logs: Any | None = None,
        *,
        safety: Any | None = None,
        transport_factory: Callable[[str, str, int, int, bool], Transport] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._logs = logs
        self._safety = safety
        self._transport_factory = transport_factory
        self._clock = clock
        self._lock = threading.Lock()
        self._workers: dict[str, _SideWorker] = {}
        self._open_errors: dict[str, str] = {}
        self._teleop_active = False
        self._estop_latched = False
        self._instance_id = f"pgea-{uuid.uuid4().hex[:12]}"

    @property
    def instance_id(self) -> str:
        return self._instance_id

    def _use_sim(self, config: dict[str, Any], port: str) -> bool:
        if port.strip().lower().startswith("sim:"):
            return True
        env_mode = os.environ.get("APPSTATION_HAL_MODE")
        mode = str(env_mode or config.get("hal", {}).get("mode", "real")).lower()
        return mode != "real"

    def _open_transport(self, side: str, port: str, baudrate: int, slave: int, use_sim: bool) -> Transport:
        if self._transport_factory is not None:
            return self._transport_factory(side, port, baudrate, slave, use_sim)
        if use_sim:
            sim = PGEASim(slave=slave, clock=self._clock, initialized_on_boot=True)
            return LoopbackTransport(sim.feed)
        return SerialTransport(port, baudrate)

    def _ensure_side(self, config: dict[str, Any], side: str) -> _SideWorker | None:
        if side not in HARDWARE_SIDES:
            raise ValueError(f"invalid gripper side: {side}")
        gripper_cfg = config.get("gripper", {}) if isinstance(config.get("gripper"), dict) else {}
        port = str(gripper_cfg.get(f"{side}Port", "COM8" if side == "left" else "COM9")).strip()
        if not port:
            self._open_errors[side] = f"{side} 串口未配置"
            return None
        baudrate = int(gripper_cfg.get("baudrate", 115200))
        slave = int(gripper_cfg.get(f"{side}SlaveId", 1))
        _force_pct, _speed_pct, stroke_mm, sample_hz = _pgea_defaults(config)
        use_sim = self._use_sim(config, port)
        key = (port, baudrate, slave, stroke_mm, sample_hz, use_sim)
        with self._lock:
            existing = self._workers.get(side)
            if existing is not None and existing.key == key and existing.thread.is_alive():
                existing.loop.cfg = _loop_config_from_app_config(config)
                return existing
            if existing is not None:
                self._workers.pop(side, None)
            else:
                existing = None
        if existing is not None:
            existing.close()

        try:
            transport = self._open_transport(side, port, baudrate, slave, use_sim)
            model = str(gripper_cfg.get("model", "PGEA-2-10-O-S"))
            timeout_s = min(max(float(gripper_cfg.get("serialTimeoutSec", 0.1)), 0.02), 1.0)
            client = PGEAGripper(transport, slave=slave, model=model, stroke_mm=stroke_mm, timeout_s=timeout_s)
            try:
                client.sync_enable_state()
            except Exception:  # noqa: BLE001
                pass
            loop_cfg = _loop_config_from_app_config(config)
            loop = GripperLoop(
                client,
                loop_cfg,
                clock=self._clock,
                on_thermal_protect=lambda temp, s=side: self._handle_thermal_protect(s, temp),
            )
            loop.set_teleop_active(self._teleop_active)
            loop.set_estop_latched(self._estop_latched)
            worker = _SideWorker(side, key, client, loop, sample_hz)
            # 先同步执行一拍，保证首次查询立刻有初始状态而不返回 NaN。
            worker._on_snapshot(loop.step())
            worker.start()
        except Exception as exc:  # noqa: BLE001
            self._open_errors[side] = f"无法打开 {port} (slave={slave}): {exc}"
            if self._logs is not None:
                self._logs.event(
                    "[GRIPPER]",
                    "WARNING",
                    "pgea_open_failed",
                    component="GRIPPER",
                    rate_key=f"pgea_open_{side}",
                    rate_ms=5000,
                    side=side,
                    port=port,
                    slave=slave,
                    error=str(exc),
                )
            return None

        with self._lock:
            self._workers[side] = worker
            self._open_errors.pop(side, None)
        if self._logs is not None:
            self._logs.info(
                "[GRIPPER]",
                f"PGEA-2-10-O-S {side} started on {port} (slave={slave}, sim={use_sim}, {sample_hz:g} Hz)",
            )
        return worker

    def _handle_thermal_protect(self, side: str, temp: int | None) -> None:
        if self._logs is not None:
            self._logs.error(
                "[SAFETY]",
                f"PGEA {side} 夹爪过热保护触发（温度 {temp} ℃），已联动安全停机",
            )
        if self._safety is not None:
            interrupt = getattr(self._safety, "interrupt", None)
            if callable(interrupt):
                interrupt(emergency=True)

    def ensure_started(self, config: dict[str, Any]) -> None:
        for side in HARDWARE_SIDES:
            self._ensure_side(config, side)

    def stop(self) -> None:
        with self._lock:
            workers = list(self._workers.values())
            self._workers.clear()
        for worker in workers:
            worker.close()

    def set_teleop_active(self, active: bool) -> None:
        with self._lock:
            self._teleop_active = bool(active)
            workers = list(self._workers.values())
        for worker in workers:
            worker.loop.set_teleop_active(bool(active))

    def set_estop_latched(self, latched: bool) -> None:
        with self._lock:
            self._estop_latched = bool(latched)
            workers = list(self._workers.values())
        for worker in workers:
            worker.loop.set_estop_latched(bool(latched))

    def latest_snapshot(self, side: str) -> GripperSnapshot | None:
        with self._lock:
            worker = self._workers.get(side)
        if worker is None:
            return None
        with worker.lock:
            return worker.latest

    def latest_opening_mm(self, side: str) -> float | None:
        snap = self.latest_snapshot(side)
        if snap is None or not snap.online or not math.isfinite(snap.opening_mm):
            return None
        return float(snap.opening_mm)

    def submit_teleop_target(
        self,
        config: dict[str, Any],
        side: str,
        opening_mm: float,
        *,
        force_pct: int | None = None,
        speed_pct: int | None = None,
    ) -> bool:
        worker = self._ensure_side(config, side)
        if worker is None:
            return False
        default_force, default_speed, _stroke, _hz = _pgea_defaults(config)
        safe_mm = protected_gripper_target_mm(config, opening_mm)
        cmd = GripperCommand(
            opening_mm=safe_mm,
            force_pct=default_force if force_pct is None else min(max(int(force_pct), 20), 100),
            speed_pct=default_speed if speed_pct is None else min(max(int(speed_pct), 1), 100),
        )
        accepted = worker.loop.submit(cmd)
        if accepted:
            with worker.lock:
                worker.last_target_mm = safe_mm
                worker.last_command_ts = int(time.time() * 1000)
        return accepted

    def manual_command(
        self,
        config: dict[str, Any],
        side: str,
        command: str,
        target_mm: float | None = None,
        *,
        force_pct: int | None = None,
        speed_pct: int | None = None,
        full_calibration: bool = False,
        allow_during_teleop: bool = False,
    ) -> tuple[bool, str, float | None, dict[str, Any]]:
        worker = self._ensure_side(config, side)
        if worker is None:
            return False, self._open_errors.get(side, f"{side} PGEA 夹爪离线"), None, {}
        default_force, default_speed, stroke_mm, _hz = _pgea_defaults(config)
        use_force = default_force if force_pct is None else min(max(int(force_pct), 20), 100)
        use_speed = default_speed if speed_pct is None else min(max(int(speed_pct), 1), 100)
        timeout_s = min(max(float(config.get("gripper", {}).get("workerCommandTimeoutSec", 2.0)), 0.5), 10.0)

        if command == "disable":
            worker.loop.request_disable()
            # 通过一次同步调用等待主循环完成断使能抢占，确保返回时硬件已断使能。
            try:
                worker.loop.call_in_loop(lambda _g: None).result(timeout=timeout_s)
            except Exception:  # noqa: BLE001
                pass
            return True, "PGEA 夹爪已断使能（锁存）", self.latest_opening_mm(side), {"disabledLatched": True}

        if command == "enable":
            try:
                worker.loop.call_in_loop(lambda g: g.enable()).result(timeout=timeout_s)
            except Exception as exc:  # noqa: BLE001
                return False, f"PGEA 使能失败: {exc}", None, {}
            return True, "PGEA 夹爪已使能（未自动移动）", self.latest_opening_mm(side), {"disabledLatched": False}

        if command == "initialize":
            try:
                worker.loop.call_in_loop(
                    lambda g: g.start_initialize(full_calibration=bool(full_calibration))
                ).result(timeout=timeout_s)
            except Exception as exc:  # noqa: BLE001
                return False, f"PGEA 初始化失败: {exc}", None, {}
            return True, "PGEA 初始化已下发", self.latest_opening_mm(side), {"fullCalibration": bool(full_calibration)}

        if command == "clear_error":
            try:
                worker.loop.call_in_loop(lambda g: g.clear_error()).result(timeout=timeout_s)
            except Exception as exc:  # noqa: BLE001
                return False, f"PGEA 清错失败: {exc}", None, {}
            return True, "PGEA 故障清除已下发", self.latest_opening_mm(side), {}

        if command == "stop":
            try:
                worker.loop.call_in_loop(lambda g: g.stop()).result(timeout=timeout_s)
            except Exception as exc:  # noqa: BLE001
                return False, f"PGEA 停止失败: {exc}", None, {}
            return True, "PGEA 夹爪已规划停止", self.latest_opening_mm(side), {}

        if command == "open":
            goal = stroke_mm
        elif command in {"close", "home"}:
            goal = protected_gripper_target_mm(config, 0.0)
        elif command == "target":
            if target_mm is None or not math.isfinite(float(target_mm)):
                return False, "缺少有效的目标开口 mm", None, {}
            goal = protected_gripper_target_mm(config, float(target_mm))
        else:
            return False, f"不支持的 PGEA 命令: {command}", None, {}

        snap = self.latest_snapshot(side)
        if snap is not None and snap.disable_latched:
            return False, "夹爪已断使能（锁存），请先点击使能", None, {}
        if snap is not None and not snap.initialized:
            return False, "PGEA 夹爪未初始化，请先执行初始化", None, {}

        cmd = GripperCommand(opening_mm=goal, force_pct=use_force, speed_pct=use_speed)
        if allow_during_teleop:
            accepted = worker.loop.submit(cmd)
            err = "" if accepted else "急停锁存、断使能或过热保护中，指令被拒"
        else:
            err = worker.loop.manual_submit(cmd)
        if err:
            return False, err, None, {}
        with worker.lock:
            worker.last_target_mm = goal
            worker.last_command_ts = int(time.time() * 1000)
        return True, f"PGEA 目标已下发: {goal:.2f} mm (力 {use_force}%, 速 {use_speed}%)", goal, {
            "targetMm": goal,
            "forcePct": use_force,
            "speedPct": use_speed,
        }

    def diagnose(self, config: dict[str, Any], side: str) -> tuple[bool, str, float | None, dict[str, Any]]:
        worker = self._ensure_side(config, side)
        if worker is None:
            return False, self._open_errors.get(side, f"{side} PGEA 夹爪离线"), None, {}
        timeout_s = min(max(float(config.get("gripper", {}).get("workerCommandTimeoutSec", 2.0)), 0.5), 5.0)
        try:
            preflight = worker.loop.call_in_loop(lambda g: g.preflight()).result(timeout=timeout_s)
        except Exception as exc:  # noqa: BLE001
            return False, f"PGEA 预检失败: {exc}", self.latest_opening_mm(side), {"error": str(exc)}
        snap = self.latest_snapshot(side)
        pos = snap.opening_mm if snap and math.isfinite(snap.opening_mm) else None
        msg = (
            f"PGEA-2-10-O-S 在线 | 开口 {pos:.2f} mm | 温度 {snap.temperature_c} ℃ | 电流 {snap.current_raw}"
            if snap is not None and pos is not None
            else "PGEA-2-10-O-S 预检通过"
        )
        return True, msg, pos, {"preflight": preflight, "snapshot": self._side_status_dict(config, side, worker)}

    def _side_status_dict(self, config: dict[str, Any], side: str, worker: _SideWorker | None) -> dict[str, Any]:
        gripper_cfg = config.get("gripper", {}) if isinstance(config.get("gripper"), dict) else {}
        port = str(gripper_cfg.get(f"{side}Port", "COM8" if side == "left" else "COM9"))
        slave = int(gripper_cfg.get(f"{side}SlaveId", 1))
        baudrate = int(gripper_cfg.get("baudrate", 115200))
        target_key = "targetLeftMm" if side == "left" else "targetRightMm"
        fallback_target = float(gripper_cfg.get(target_key, 10.0))
        serial_info = {"side": side, "port": port, "slaveId": slave, "baudrate": baudrate}
        if worker is None:
            err = self._open_errors.get(side, f"{side} PGEA 夹爪离线")
            return {
                "ok": False,
                "driver": "pgea",
                "model": str(gripper_cfg.get("model", "PGEA-2-10-O-S")),
                "online": False,
                "initialized": False,
                "initState": 0,
                "initStateText": "离线",
                "enabled": False,
                "disableLatched": False,
                "watchdogHolding": False,
                "message": err,
                "serial": serial_info,
                "positionMm": -1.0,
                "positionOk": False,
                "positionSource": "unavailable",
                "positionSampleTs": 0,
                "targetMm": fallback_target,
                "lastCommandTs": 0,
                "gripState": GRIP_NOT_INITIALIZED_MSG,
                "gripStateText": "离线",
                "currentRaw": 0,
                "currentMa": 0,
                "temperatureC": None,
                "motorTempC": None,
                "thermal": int(Thermal.NORMAL),
                "thermalState": "normal",
                "thermalFactor": 1.0,
                "thermalText": "离线",
                "forcePct": max(20, int(gripper_cfg.get("forcePct", 20))),
                "speedPct": int(gripper_cfg.get("speedPct", 50)),
                "errorCode": 0,
                "errorText": "",
                "faultCode": FAULT_COMM,
                "faultText": err,
                "loopRateHz": 0.0,
                "sample": None,
                "sampleStats": None,
            }
        with worker.lock:
            snap = worker.latest
            last_cmd_ts = worker.last_command_ts
            target_mm = worker.last_target_mm if worker.last_target_mm is not None else fallback_target
        if snap is None:
            return {
                "ok": None,
                "driver": "pgea",
                "model": str(gripper_cfg.get("model", "PGEA-2-10-O-S")),
                "online": False,
                "initialized": False,
                "initState": 0,
                "initStateText": "等待反馈",
                "enabled": False,
                "disableLatched": False,
                "watchdogHolding": False,
                "message": "等待首帧反馈",
                "serial": serial_info,
                "positionMm": -1.0,
                "positionOk": False,
                "positionSource": "unavailable",
                "positionSampleTs": 0,
                "targetMm": target_mm,
                "lastCommandTs": last_cmd_ts,
                "gripState": GRIP_NOT_INITIALIZED_MSG,
                "gripStateText": "等待反馈",
                "currentRaw": 0,
                "currentMa": 0,
                "temperatureC": None,
                "motorTempC": None,
                "thermal": int(Thermal.NORMAL),
                "thermalState": "normal",
                "thermalFactor": 1.0,
                "thermalText": "正常",
                "forcePct": max(20, int(gripper_cfg.get("forcePct", 20))),
                "speedPct": int(gripper_cfg.get("speedPct", 50)),
                "errorCode": 0,
                "errorText": "",
                "faultCode": FAULT_OK,
                "faultText": "",
                "loopRateHz": 0.0,
                "sample": None,
                "sampleStats": None,
            }
        pos_valid = snap.online and math.isfinite(snap.opening_mm)
        pos_mm = round(snap.opening_mm, 4) if pos_valid else -1.0
        sample = (
            {
                "seq": snap.seq,
                "monotonicUs": int(snap.stamp * 1_000_000),
                "protocol": "pgea",
                "transport": "pgea_serial",
                "positionValid": pos_valid,
                "statusValid": snap.online,
                "currentValid": snap.online,
                "positionRaw": snap.position_permille,
                "positionMm": pos_mm,
                "currentRaw": snap.current_raw,
                "temperatureC": snap.temperature_c,
                "gACT": 1 if snap.enabled else 0,
                "gGTO": 1 if snap.initialized else 0,
                "gSTA": snap.init_state,
                "gOBJ": snap.grip_state,
                "fault": snap.error_code,
            }
            if snap.online
            else None
        )
        init_state_text = (
            "已初始化"
            if snap.initialized
            else ("初始化中" if snap.init_state == 0 else f"初始化异常 ({snap.init_state})")
        )
        thermal_state_map = {
            Thermal.NORMAL: "normal",
            Thermal.DERATED: "derated",
            Thermal.PROTECT: "critical",
        }
        thermal_state = thermal_state_map.get(snap.thermal, "normal")
        cfg_force = max(20, int(gripper_cfg.get("forcePct", 20)))
        cfg_derate_force = max(20, int(gripper_cfg.get("derateForcePct", 20)))
        thermal_factor = (
            0.0
            if snap.thermal == Thermal.PROTECT
            else (round(cfg_derate_force / max(1, cfg_force), 3) if snap.thermal == Thermal.DERATED else 1.0)
        )
        msg_parts = [part for part in (snap.fault_text, snap.error_text) if part]
        return {
            "ok": snap.online and snap.error_code == 0 and snap.thermal != Thermal.PROTECT,
            "driver": "pgea",
            "model": str(gripper_cfg.get("model", "PGEA-2-10-O-S")),
            "online": snap.online,
            "initialized": snap.initialized,
            "initState": snap.init_state,
            "initStateText": init_state_text,
            "enabled": snap.enabled,
            "disableLatched": snap.disable_latched,
            "watchdogHolding": snap.watchdog_holding,
            "message": "；".join(msg_parts),
            "serial": serial_info,
            "positionMm": pos_mm,
            "positionOk": pos_valid,
            "positionSource": "pgea_read" if pos_valid else "unavailable",
            "positionSampleTs": snap.stamp_unix_ms if pos_valid else 0,
            "positionSampleMonotonicMs": int(snap.stamp * 1000) if pos_valid else 0,
            "positionPermille": snap.position_permille,
            "targetMm": target_mm,
            "lastCommandTs": last_cmd_ts,
            "gripState": snap.grip_state,
            "gripStateText": GRIP_STATE_TEXT.get(snap.grip_state, f"状态 {snap.grip_state}"),
            "currentRaw": snap.current_raw,
            "currentMa": snap.current_raw,
            "temperatureC": snap.temperature_c,
            "motorTempC": snap.temperature_c,
            "thermal": int(snap.thermal),
            "thermalState": thermal_state,
            "thermalFactor": thermal_factor,
            "thermalText": THERMAL_TEXT.get(snap.thermal, "正常"),
            "forcePct": cfg_force,
            "speedPct": int(gripper_cfg.get("speedPct", 50)),
            "errorCode": snap.error_code,
            "errorText": snap.error_text,
            "faultCode": snap.fault_code,
            "faultText": snap.fault_text,
            "loopRateHz": snap.loop_rate_hz,
            "sample": sample,
            "sampleStats": {
                "samples": snap.seq,
                "effectiveHz": snap.loop_rate_hz,
                "maxGapMs": round(1000.0 / snap.loop_rate_hz, 1) if snap.loop_rate_hz > 0 else None,
            },
        }

    def status(self, config: dict[str, Any]) -> dict[str, Any]:
        force_pct, speed_pct, stroke_mm, sample_hz = _pgea_defaults(config)
        sides: dict[str, dict[str, Any]] = {}
        positions: dict[str, float] = {}
        messages: list[str] = []
        overall_ok = True
        workers_alive = False
        for side in HARDWARE_SIDES:
            worker = self._ensure_side(config, side)
            if worker is not None and worker.thread.is_alive():
                workers_alive = True
            detail = self._side_status_dict(config, side, worker)
            sides[side] = detail
            positions[side] = float(detail["positionMm"])
            if detail.get("ok") is False:
                overall_ok = False
                if detail.get("message"):
                    messages.append(f"{side}: {detail['message']}")
        ports = [sides["left"]["serial"], sides["right"]["serial"]]
        now_unix_ms = int(time.time() * 1000)
        now_mono_s = self._clock()
        return {
            "ok": overall_ok,
            "model": str(config.get("gripper", {}).get("model", "PGEA-2-10-O-S")),
            "driver": "pgea",
            "strokeMm": stroke_mm,
            "message": "; ".join(messages) if messages else "managed by PGEA-2-10-O-S Python service",
            "command": {
                "forcePct": force_pct,
                "speedPct": speed_pct,
                "torque": force_pct,
                "speed": speed_pct,
                "transport": "pgea_serial",
                "sampleIntervalMs": round(1000.0 / sample_hz, 3),
            },
            "nativeManaged": False,
            "pgeaManaged": True,
            "workersRunning": workers_alive,
            "teleopActive": self._teleop_active,
            "running": bool(workers_alive or self._teleop_active),
            "requestedRunning": self._teleop_active,
            "positionMm": positions,
            "sides": sides,
            "ports": ports,
            "nativeStatus": {
                "running": self._teleop_active,
                "dds_stamp_unix_ms": now_unix_ms,
                "dds_stamp_monotonic_ms": int(now_mono_s * 1000),
                "monotonic_s": now_mono_s,
                "grippers": sides,
                "gripperTargets": [sides["left"]["targetMm"], sides["right"]["targetMm"]],
            },
        }

    def samples_since(
        self,
        instance_id: str = "",
        after_seq_left: int = 0,
        after_seq_right: int = 0,
    ) -> dict[str, Any]:
        """返回自游标之后的 PGEA 原始读数增量，供录制器 GripperRawCollector 收集。"""
        same_instance = instance_id == self._instance_id
        cursors = {
            "left": int(after_seq_left) if same_instance else 0,
            "right": int(after_seq_right) if same_instance else 0,
        }
        history: dict[str, list[list[int]]] = {"left": [], "right": []}
        latest_seq = [0, 0]
        for idx, side in enumerate(HARDWARE_SIDES):
            with self._lock:
                worker = self._workers.get(side)
            if worker is None:
                continue
            with worker.lock:
                rows = [list(row) for row in worker.history if row[0] > cursors[side]]
                latest_seq[idx] = worker._last_recorded_seq
            history[side] = rows
        return {
            "gripperSampleHistoryFormat": PGEA_SAMPLE_HISTORY_FORMAT,
            "gripperSampleInstanceId": self._instance_id,
            "latestSeq": latest_seq,
            "gripperSampleHistory": history,
        }
