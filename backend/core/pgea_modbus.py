# 阅读导航 03｜后端契约与配置
# 职责：大寰 PGEA-2-10-O-S 电动夹爪寄存器表与 Modbus-RTU 编解码（纯协议层，不依赖串口）。
# 先看：Reg → InitState → GripState → crc16 → read_holding / write_single / write_multiple → parse_response。
# 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。

"""大寰 PGEA-2-10-O-S 电动夹爪 Modbus-RTU 寄存器与帧编解码（移植自新平台 micromani_hw.pgea）。"""

from __future__ import annotations

import enum
import struct

PGEA_DEFAULT_MODEL = "PGEA-2-10-O-S"
PGEA_DEFAULT_STROKE_MM = 10.0
PGEA_POSITION_SCALE = 1000

STROKE_MM: dict[str, float] = {
    "PGEA-2-10-O-S": 10.0,
    "PGEA-2-10": 10.0,
    "pgea_2_10_o_s": 10.0,
    "PGEA-15-10": 10.0,
    "PGEA-15-26": 26.0,
    "PGEA-50-26": 26.0,
    "PGEA-100-26": 26.0,
    "PGEA-15-40": 40.0,
    "PGEA-50-40": 40.0,
    "PGEA-100-40": 40.0,
}

# 0x0303 波特率编码（手册 V4.0）
BAUD_CODES: dict[int, int] = {
    0: 115200,
    1: 57600,
    2: 38400,
    3: 19200,
    4: 9600,
    5: 4800,
    6: 230400,
    7: 460800,
    8: 921600,
}


class Reg(enum.IntEnum):
    # 基础控制
    INIT = 0x0100            # 写 1：单向回零；写 0xA5：完全重新标定
    FORCE = 0x0101           # 20–100 %
    POSITION = 0x0103        # 0–1000 ‰（或 0x0501=1 时单位 0.01 mm）
    SPEED = 0x0104           # 1–100 %
    JOG = 0x010A             # -1 / 0 / 1
    # 反馈
    INIT_STATE = 0x0200      # 0 未初始化 1 成功 2 进行中 0xFFFF 行程标定异常
    GRIP_STATE = 0x0201      # 0 运动中 1 到位 2 夹住 3 掉落
    POSITION_FB = 0x0202
    SPEED_FB = 0x0203
    CURRENT_FB = 0x0204
    ERROR = 0x0205
    RESET_STATE = 0x0206
    MOTOR_TEMP = 0x020F
    # 用户参数
    SAVE = 0x0300
    INIT_DIR = 0x0301
    DEVICE_ID = 0x0302
    BAUD = 0x0303
    STOP_BITS = 0x0304
    PARITY = 0x0305
    IO_MODE = 0x0402
    # 特殊功能
    DIR_SWITCH = 0x0500
    UNIT = 0x0501            # 0 千分比；1 0.01 mm
    BRAKE_STOP = 0x0502      # 1 规划性停转；2 恢复到刹车前目标
    CLEAR_ERROR = 0x0503
    AUTO_INIT = 0x0504
    SYSTEM_ENABLE = 0x050F   # 0 失能（可自由推动）；1 使能
    BUS_VOLTAGE = 0x0600
    MOTOR_TEMP2 = 0x0602


class InitState(enum.IntEnum):
    NOT_INIT = 0
    OK = 1
    RUNNING = 2
    STROKE_FAULT = 0xFFFF


class GripState(enum.IntEnum):
    MOVING = 0
    ARRIVED = 1
    GRASPED = 2
    DROPPED = 3
    NOT_INITIALIZED = 0xFFFF


GRIP_STATE_TEXT: dict[int, str] = {
    int(GripState.MOVING): "运动中",
    int(GripState.ARRIVED): "已到位",
    int(GripState.GRASPED): "已夹住",
    int(GripState.DROPPED): "掉落",
    int(GripState.NOT_INITIALIZED): "未初始化",
    255: "未初始化",
}

ERROR_TEXT: dict[int, str] = {
    0: "无",
    1: "欠压",
    2: "过压",
    3: "过流",
    4: "过热",
    5: "电机断线",
    8: "过载",
    10: "电机缺相",
    11: "过速",
    15: "启动异常",
    32: "编码器状态异常",
    33: "编码器通讯异常",
    34: "采样电路异常",
    35: "驱动IC异常",
    36: "FLASH异常",
    37: "参数异常",
}

PROBE_BLOCKS: list[tuple[int, int]] = [
    (0x0100, 5),
    (0x0200, 7),
    (0x020F, 1),
    (0x0300, 6),
    (0x0402, 1),
    (0x0500, 6),
    (0x050F, 1),
    (0x0600, 3),
]

EXCEPTION_TEXT: dict[int, str] = {
    1: "非法功能码",
    2: "非法数据地址",
    3: "非法数据值",
    4: "从站设备故障",
}


class ModbusError(RuntimeError):
    """Modbus-RTU 帧校验、异常回包或回显不一致错误。"""


def crc16(data: bytes) -> int:
    """Modbus CRC16（多项式 0xA001，初值 0xFFFF），低字节在前写入帧尾。"""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def with_crc(body: bytes) -> bytes:
    return body + struct.pack("<H", crc16(body))


def check_crc(frame: bytes) -> bool:
    return len(frame) >= 4 and crc16(frame[:-2]) == struct.unpack("<H", frame[-2:])[0]


def read_holding(slave: int, addr: int, count: int = 1) -> bytes:
    return with_crc(struct.pack(">BBHH", slave, 0x03, addr, count))


def write_single(slave: int, addr: int, value: int) -> bytes:
    return with_crc(struct.pack(">BBHH", slave, 0x06, addr, value & 0xFFFF))


def write_multiple(slave: int, addr: int, values: list[int]) -> bytes:
    body = struct.pack(">BBHHB", slave, 0x10, addr, len(values), 2 * len(values))
    body += b"".join(struct.pack(">H", v & 0xFFFF) for v in values)
    return with_crc(body)


def expected_response_len(request: bytes) -> int:
    """正常回包长度（异常回包固定 5 字节，读取时应先读 5 字节再判断）。"""
    func = request[1]
    if func == 0x03:
        count = struct.unpack(">H", request[4:6])[0]
        return 5 + 2 * count
    if func in (0x06, 0x10):
        return 8
    raise ValueError(f"unsupported function 0x{func:02X}")


def parse_response(request: bytes, response: bytes) -> list[int]:
    """校验回包并返回寄存器值（0x03）或空列表（0x06/0x10）。"""
    if not check_crc(response):
        raise ModbusError(f"CRC 错误: {response.hex(' ')}")
    if response[0] != request[0]:
        raise ModbusError(f"从站地址不符: 期望 {request[0]}, 收到 {response[0]}")
    func = request[1]
    if response[1] == (func | 0x80):
        code = response[2]
        raise ModbusError(f"异常回包 0x{code:02X}（{EXCEPTION_TEXT.get(code, '未知')}）")
    if response[1] != func:
        raise ModbusError(f"功能码不符: {response.hex(' ')}")
    if func == 0x03:
        count = response[2] // 2
        return list(struct.unpack(f">{count}H", response[3 : 3 + 2 * count]))
    if func == 0x06 and response[:6] != request[:6]:
        raise ModbusError(f"写入回显不一致: {response.hex(' ')}")
    if func == 0x10 and response[:6] != request[:6]:
        raise ModbusError(f"批量写回包不一致: {response.hex(' ')}")
    return []


def to_signed(value: int) -> int:
    return value - 0x10000 if value & 0x8000 else value


def pgea_permille_to_mm(position_permille: int, stroke_mm: float = PGEA_DEFAULT_STROKE_MM) -> float:
    clamped = min(max(int(position_permille), 0), PGEA_POSITION_SCALE)
    return clamped / float(PGEA_POSITION_SCALE) * float(stroke_mm)


def pgea_mm_to_permille(opening_mm: float, stroke_mm: float = PGEA_DEFAULT_STROKE_MM) -> int:
    stroke = max(0.001, float(stroke_mm))
    ratio = min(max(float(opening_mm) / stroke, 0.0), 1.0)
    return int(round(ratio * PGEA_POSITION_SCALE))
