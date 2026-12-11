# 阅读导航 04｜后端业务与采集
# 职责：PGEA-2-10-O-S 串口传输层、Modbus-RTU 客户端与离线模拟器（含锁存断使能和指令去重）。
# 先看：SerialTransport → LoopbackTransport → PGEAGripper → PGEASim。
# 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。

"""大寰 PGEA-2-10-O-S 电动夹爪驱动与模拟器（移植自新平台 micromani_hw.pgea）。

关键安全语义：
1. 断使能锁存（disable_latched）：disable() 先置锁存再发 0x050F=0，之后任何运动指令直接抛
   GripperDisabledError，绝不自动重使能；仅显式 enable() 解锁。
2. 状态读取 read_state() 绝不会顺带使能或移动夹爪。
3. move_to() 按 (position_permille, force_pct, speed_pct) 去重，避免高频循环持续刷串口。
"""

from __future__ import annotations

import struct
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from backend.core import pgea_modbus as modbus
from backend.core.pgea_modbus import ERROR_TEXT, STROKE_MM, GripState, InitState, Reg


class TransportTimeout(TimeoutError):
    """串口或回环在超时时间内未收到足够字节。"""


class Transport(Protocol):
    def write(self, data: bytes) -> None: ...
    def read_exact(self, n: int, timeout_s: float) -> bytes: ...
    def reset_input(self) -> None: ...
    def close(self) -> None: ...


class SerialTransport:
    """pyserial 封装，默认 115200 8N1（PGEA 出厂默认参数）。"""

    def __init__(
        self,
        port: str,
        baudrate: int = 115200,
        *,
        bytesize: int = 8,
        parity: str = "N",
        stopbits: int = 1,
    ) -> None:
        import serial  # 延迟导入，离线单测不强制依赖物理串口

        self.port = port
        self._ser = serial.Serial(
            port=port,
            baudrate=baudrate,
            bytesize=bytesize,
            parity=parity,
            stopbits=stopbits,
            timeout=0,
        )

    def write(self, data: bytes) -> None:
        self._ser.write(data)
        self._ser.flush()

    def read_exact(self, n: int, timeout_s: float) -> bytes:
        deadline = time.monotonic() + timeout_s
        buf = bytearray()
        while len(buf) < n:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TransportTimeout(f"{self.port}: expected {n} bytes, got {len(buf)}: {bytes(buf).hex(' ')}")
            self._ser.timeout = min(remaining, 0.05)
            chunk = self._ser.read(n - len(buf))
            if chunk:
                buf.extend(chunk)
        return bytes(buf)

    def reset_input(self) -> None:
        self._ser.reset_input_buffer()

    def close(self) -> None:
        self._ser.close()


class LoopbackTransport:
    """进程内回环传输，用于单元测试与离线仿真。"""

    def __init__(self, responder: Callable[[bytes], bytes]) -> None:
        self._responder = responder
        self._rx = bytearray()
        self.tx_log: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.tx_log.append(bytes(data))
        self._rx.extend(self._responder(bytes(data)))

    def read_exact(self, n: int, timeout_s: float) -> bytes:
        _ = timeout_s
        if len(self._rx) < n:
            got = bytes(self._rx)
            self._rx.clear()
            raise TransportTimeout(f"loopback: expected {n} bytes, got {len(got)}: {got.hex(' ')}")
        out = bytes(self._rx[:n])
        del self._rx[:n]
        return out

    def reset_input(self) -> None:
        self._rx.clear()

    def close(self) -> None:
        pass


class GripperDisabledError(RuntimeError):
    """夹爪处于锁存断使能状态时拒绝运动指令。"""


class GripperConfigError(RuntimeError):
    """夹爪配置不允许 Modbus 运动控制（如 IO 模式开启）或行程标定异常。"""


@dataclass
class GripperState:
    init_state: int
    grip_state: int
    position_permille: int
    current_raw: int
    error_code: int
    temperature_raw: int | None
    stroke_mm: float
    stamp_monotonic: float

    @property
    def opening_mm(self) -> float:
        return self.position_permille / 1000.0 * self.stroke_mm

    @property
    def error_text(self) -> str:
        return ERROR_TEXT.get(self.error_code, f"错误码 {self.error_code}")

    @property
    def grasped(self) -> bool:
        return self.grip_state == GripState.GRASPED

    @property
    def initialized(self) -> bool:
        return self.init_state == InitState.OK and self.grip_state != GripState.NOT_INITIALIZED

    @property
    def stroke_fault(self) -> bool:
        return self.init_state == InitState.STROKE_FAULT

    @property
    def settled(self) -> bool:
        return self.grip_state in (GripState.ARRIVED, GripState.GRASPED, GripState.DROPPED)


class PGEAGripper:
    """大寰 PGEA 系列电动夹爪 Modbus-RTU 主站客户端。"""

    def __init__(
        self,
        transport: Transport,
        slave: int = 1,
        *,
        model: str = "PGEA-2-10-O-S",
        stroke_mm: float | None = None,
        timeout_s: float = 0.1,
    ) -> None:
        self.t = transport
        self.slave = int(slave)
        self.model = model
        self.stroke_mm = float(stroke_mm) if stroke_mm is not None and stroke_mm > 0 else STROKE_MM.get(model, 10.0)
        self.timeout_s = float(timeout_s)
        self._lock = threading.Lock()
        self._disabled_latched = False
        self._last_cmd: tuple[int, int, int] | None = None
        self.stats: dict[str, int] = {"requests": 0, "timeouts": 0, "errors": 0, "skipped_duplicates": 0}

    def close(self) -> None:
        with self._lock:
            self.t.close()

    def _transact(self, request: bytes) -> list[int]:
        with self._lock:
            self.stats["requests"] += 1
            self.t.reset_input()
            self.t.write(request)
            try:
                head = self.t.read_exact(5, self.timeout_s)
                if head[1] & 0x80:
                    raw = head
                else:
                    raw = head + self.t.read_exact(modbus.expected_response_len(request) - 5, self.timeout_s)
            except TransportTimeout:
                self.stats["timeouts"] += 1
                raise
        try:
            return modbus.parse_response(request, raw)
        except modbus.ModbusError:
            self.stats["errors"] += 1
            raise

    def read(self, addr: int, count: int = 1) -> list[int]:
        return self._transact(modbus.read_holding(self.slave, addr, count))

    def write(self, addr: int, value: int) -> None:
        self._transact(modbus.write_single(self.slave, addr, value))

    def write_many(self, addr: int, values: list[int]) -> None:
        self._transact(modbus.write_multiple(self.slave, addr, values))

    def preflight(self) -> dict[str, int]:
        """运动前检查：IO 模式必须关闭且无行程标定异常；不自动改写夹爪 Flash 配置。"""
        io_mode = self.read(Reg.IO_MODE)[0]
        init_state = self.read(Reg.INIT_STATE)[0]
        info = {"io_mode": io_mode, "init_state": init_state}
        if io_mode != 0:
            raise GripperConfigError(f"IO 模式已打开（0x0402={io_mode}），Modbus 运动控制被禁止；请人工确认后关闭并保存")
        if init_state == InitState.STROKE_FAULT:
            raise GripperConfigError("行程标定异常（0x0200=0xFFFF），需人工检查指尖后做完全初始化（0xA5）")
        return info

    def start_initialize(self, *, full_calibration: bool = False) -> None:
        self._require_enabled()
        self.preflight()
        self.write(Reg.INIT, 0xA5 if full_calibration else 0x01)
        self._last_cmd = None

    def initialize(self, *, full_calibration: bool = False, wait_s: float = 5.0) -> bool:
        self.start_initialize(full_calibration=full_calibration)
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            state = self.read(Reg.INIT_STATE)[0]
            if state == InitState.OK:
                self._last_cmd = None
                return True
            if state == InitState.STROKE_FAULT:
                raise GripperConfigError("初始化结果：行程标定异常（0xFFFF）")
            time.sleep(0.05)
        return False

    def sync_enable_state(self) -> bool:
        """读 0x050F 同步本端断使能锁存，保证重启后软硬件使能一致。"""
        enabled = self.read(Reg.SYSTEM_ENABLE)[0] == 1
        if not enabled:
            self._disabled_latched = True
            self._last_cmd = None
        return enabled

    @property
    def disabled_latched(self) -> bool:
        return self._disabled_latched

    def disable(self) -> None:
        """断使能并锁存；先置锁存再发指令，即使通信失败本端也不再下发运动指令。"""
        self._disabled_latched = True
        self._last_cmd = None
        self.write(Reg.SYSTEM_ENABLE, 0)

    def enable(self) -> None:
        self.write(Reg.SYSTEM_ENABLE, 1)
        self._disabled_latched = False
        self._last_cmd = None

    def _require_enabled(self) -> None:
        if self._disabled_latched:
            raise GripperDisabledError("夹爪已断使能（锁存），需先执行使能")

    def move_to(
        self,
        position_permille: int,
        force_pct: int = 20,
        speed_pct: int = 50,
        *,
        force_resend: bool = False,
    ) -> bool:
        """一次 0x10 写入 力/保留/位置/速度（0x0101–0x0104），返回是否实际下发。"""
        self._require_enabled()
        cmd = (
            int(min(max(position_permille, 0), 1000)),
            int(min(max(force_pct, 20), 100)),
            int(min(max(speed_pct, 1), 100)),
        )
        if not force_resend and cmd == self._last_cmd:
            self.stats["skipped_duplicates"] += 1
            return False
        pos, force, speed = cmd
        self.write_many(Reg.FORCE, [force, 0, pos, speed])
        self._last_cmd = cmd
        return True

    def move_to_mm(self, opening_mm: float, force_pct: int = 20, speed_pct: int = 50) -> bool:
        return self.move_to(round(opening_mm / self.stroke_mm * 1000.0), force_pct, speed_pct)

    def stop(self) -> None:
        self.write(Reg.BRAKE_STOP, 1)
        self._last_cmd = None

    def clear_error(self) -> None:
        self.write(Reg.CLEAR_ERROR, 1)

    def read_state(self, *, with_temperature: bool = True) -> GripperState:
        block = self.read(Reg.INIT_STATE, 6)
        temp = None
        if with_temperature:
            temp = modbus.to_signed(self.read(Reg.MOTOR_TEMP)[0])
        return GripperState(
            init_state=block[0],
            grip_state=block[1],
            position_permille=block[2],
            current_raw=modbus.to_signed(block[4]),
            error_code=block[5],
            temperature_raw=temp,
            stroke_mm=self.stroke_mm,
            stamp_monotonic=time.monotonic(),
        )


@dataclass
class PGEASim:
    """PGEA 电爪 Modbus-RTU 从站模拟器，供离线测试与仿真使用。"""

    slave: int = 1
    clock: Callable[[], float] = time.monotonic
    object_width_permille: int | None = None
    full_speed_permille_per_s: float = 2000.0
    initialized_on_boot: bool = True
    regs: dict[int, int] = field(default_factory=dict)
    _rx: bytearray = field(default_factory=bytearray)
    _pos: float = 1000.0
    _target: float = 1000.0
    _t_last: float = 0.0
    _init_done_at: float | None = None
    _temp: float = 30.0

    def __post_init__(self) -> None:
        defaults = {
            Reg.FORCE: 20,
            Reg.POSITION: 1000,
            Reg.SPEED: 50,
            Reg.INIT_STATE: 1 if self.initialized_on_boot else 0,
            Reg.GRIP_STATE: 1 if self.initialized_on_boot else 0xFFFF,
            Reg.ERROR: 0,
            Reg.SYSTEM_ENABLE: 1,
            Reg.DEVICE_ID: self.slave,
            Reg.BAUD: 0,
            Reg.UNIT: 0,
            Reg.AUTO_INIT: 0,
            Reg.BUS_VOLTAGE: 240,
            Reg.IO_MODE: 0,
        }
        for key, value in defaults.items():
            self.regs.setdefault(int(key), value)
        self._t_last = self.clock()

    def _update(self) -> None:
        now = self.clock()
        dt = max(0.0, now - self._t_last)
        self._t_last = now
        if self._init_done_at is not None:
            if now >= self._init_done_at:
                self.regs[Reg.INIT_STATE] = 1
                self._init_done_at = None
            else:
                self.regs[Reg.INIT_STATE] = 2
        enabled = self.regs[Reg.SYSTEM_ENABLE] == 1 and self.regs[Reg.IO_MODE] == 0
        stalled = False
        if self.regs[Reg.INIT_STATE] != 1:
            self.regs[Reg.GRIP_STATE] = 0xFFFF
        if enabled and self.regs[Reg.INIT_STATE] == 1:
            speed = self.full_speed_permille_per_s * self.regs[Reg.SPEED] / 100.0
            limit = self._target
            if self.object_width_permille is not None and self._target < self.object_width_permille <= self._pos + 1e-9:
                limit = float(self.object_width_permille)
            step = speed * dt
            if abs(limit - self._pos) <= step:
                self._pos = limit
            else:
                self._pos += step if limit > self._pos else -step
            at_limit = abs(self._pos - limit) < 1e-6
            if not at_limit:
                self.regs[Reg.GRIP_STATE] = 0
            elif limit != self._target:
                self.regs[Reg.GRIP_STATE] = 2
                stalled = True
            else:
                self.regs[Reg.GRIP_STATE] = 1
        force = self.regs[Reg.FORCE]
        if stalled:
            self._temp += dt * 0.5 * force / 20.0
        else:
            self._temp += (30.0 - self._temp) * min(1.0, dt * 0.05)
        if self._temp >= 90.0:
            self.regs[Reg.ERROR] = 4
        self.regs[Reg.POSITION_FB] = int(round(self._pos))
        self.regs[Reg.CURRENT_FB] = int(force * 3) if stalled else (40 if self.regs[Reg.GRIP_STATE] == 0 else 5)
        self.regs[Reg.MOTOR_TEMP] = int(round(self._temp))

    def feed(self, data: bytes) -> bytes:
        self._rx.extend(data)
        out = bytearray()
        while len(self._rx) >= 8:
            func = self._rx[1]
            if func in (0x03, 0x06):
                n = 8
            elif func == 0x10:
                if len(self._rx) < 7:
                    break
                n = 9 + self._rx[6]
            else:
                del self._rx[0]
                continue
            if len(self._rx) < n:
                break
            frame = bytes(self._rx[:n])
            del self._rx[:n]
            if not modbus.check_crc(frame):
                continue
            if frame[0] != self.slave:
                continue
            out += self._handle(frame)
        return bytes(out)

    def _exc(self, func: int, code: int) -> bytes:
        return modbus.with_crc(bytes([self.slave, func | 0x80, code]))

    def _handle(self, frame: bytes) -> bytes:
        self._update()
        func = frame[1]
        addr = struct.unpack(">H", frame[2:4])[0]
        if func == 0x03:
            count = struct.unpack(">H", frame[4:6])[0]
            values = [self.regs.get(addr + i, 0) & 0xFFFF for i in range(count)]
            body = bytes([self.slave, 0x03, 2 * count]) + b"".join(struct.pack(">H", v) for v in values)
            return modbus.with_crc(body)
        if func == 0x06:
            value = struct.unpack(">H", frame[4:6])[0]
            self._write(addr, value)
            return frame
        if func == 0x10:
            count = struct.unpack(">H", frame[4:6])[0]
            values = struct.unpack(f">{count}H", frame[7 : 7 + 2 * count])
            for i, value in enumerate(values):
                self._write(addr + i, value)
            return modbus.with_crc(frame[:6])
        return self._exc(func, 1)

    def _write(self, addr: int, value: int) -> None:
        if addr == Reg.INIT:
            if value in (0x01, 0xA5) and self.regs[Reg.SYSTEM_ENABLE] == 1 and self.regs[Reg.IO_MODE] == 0:
                self._init_done_at = self.clock() + 0.3
                self.regs[Reg.INIT_STATE] = 2
                self._pos = self._target = 1000.0
            return
        if addr == Reg.POSITION:
            self.regs[addr] = min(value, 1000)
            if self.regs[Reg.SYSTEM_ENABLE] == 1 and self.regs[Reg.IO_MODE] == 0:
                self._target = float(self.regs[addr])
            return
        if addr == Reg.CLEAR_ERROR and value == 1:
            if self._temp < 80.0:
                self.regs[Reg.ERROR] = 0
            return
        if addr == Reg.BRAKE_STOP and value == 1:
            self._target = self._pos
            return
        self.regs[addr] = value
