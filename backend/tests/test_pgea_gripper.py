"""DH-Robotics PGEA-2-10-O-S 电动夹爪协议、驱动、热保护与服务集成测试。"""
from __future__ import annotations

import json
import math
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.core.config import SettingsService
from backend.core.data_contract import data_contract_metadata, recording_format_metadata
from backend.core.defaults import default_config
from backend.core.logging import LogService
from backend.core.pgea_modbus import (
    GripState,
    InitState,
    ModbusError,
    Reg,
    crc16,
    parse_response,
    pgea_mm_to_permille,
    pgea_permille_to_mm,
    read_holding,
    write_multiple,
    write_single,
)
from backend.drivers.gripper_pgea import (
    GripperDisabledError,
    LoopbackTransport,
    PGEAGripper,
    PGEASim,
)
from backend.services import gripper_raw_samples
from backend.services.dataset_recorder import DatasetRecorderService
from backend.services.dataset_resume import resume_metadata_error
from backend.services.gripper_backend import hal_gripper_sampling_fields
from backend.services.pgea_gripper_service import (
    GripperCommand,
    GripperLoop,
    GripperLoopConfig,
    PgeaGripperService,
    Thermal,
)
from backend.services.policy_gripper_feedback import (
    GripperIncrementTracker,
    gripper_target_reached,
)


def test_pgea_modbus_crc_and_frames() -> None:
    req = read_holding(1, Reg.INIT_STATE, 3)
    assert len(req) == 8
    assert crc16(req[:-2]) == int.from_bytes(req[-2:], "little")

    sim = PGEASim(slave=1, initialized_on_boot=True)
    rsp = sim.feed(req)
    vals = parse_response(req, rsp)
    assert vals[0] == int(InitState.OK)
    assert vals[1] == int(GripState.ARRIVED)

    w1 = write_single(1, Reg.FORCE, 45)
    assert parse_response(w1, sim.feed(w1)) == []

    wm = write_multiple(1, Reg.FORCE, [30, 0, 600, 80])
    assert parse_response(wm, sim.feed(wm)) == []
    assert sim.regs[Reg.FORCE] == 30
    assert sim.regs[Reg.POSITION] == 600
    assert sim.regs[Reg.SPEED] == 80

    # CRC 错误应抛 ModbusError
    bad = bytearray(rsp)
    bad[-1] ^= 0xFF
    with pytest.raises(ModbusError):
        parse_response(req, bytes(bad))


def test_pgea_unit_conversions() -> None:
    assert pgea_permille_to_mm(0, 10.0) == 0.0
    assert pgea_permille_to_mm(1000, 10.0) == 10.0
    assert math.isclose(pgea_permille_to_mm(500, 10.0), 5.0)
    assert pgea_mm_to_permille(0.0, 10.0) == 0
    assert pgea_mm_to_permille(10.0, 10.0) == 1000
    assert pgea_mm_to_permille(15.0, 10.0) == 1000
    assert pgea_mm_to_permille(-2.0, 10.0) == 0


def test_pgea_driver_disable_latch_enable_no_move_and_dedup() -> None:
    sim = PGEASim(slave=1, initialized_on_boot=True)
    gripper = PGEAGripper(LoopbackTransport(sim.feed), slave=1, stroke_mm=10.0)

    state = gripper.read_state()
    assert state.initialized
    assert math.isclose(state.opening_mm, 10.0, abs_tol=0.05)

    # 下发移动并验证去重（相同目标不重复写寄存器）
    assert gripper.move_to(5.0, force_pct=30, speed_pct=60) is True
    assert gripper.move_to(5.0, force_pct=30, speed_pct=60) is False

    # 失能锁存后禁止继续 move_to
    gripper.disable()
    assert gripper.disabled_latched is True
    with pytest.raises(GripperDisabledError):
        gripper.move_to(2.0)

    # 重新使能只清锁存，不主动移动手指（目标寄存器保持不变）
    prev_target = sim.regs[Reg.POSITION]
    gripper.enable()
    assert gripper.disabled_latched is False
    assert sim.regs[Reg.POSITION] == prev_target

    # 清错在失能时也允许
    sim.regs[Reg.ERROR] = 0x04
    gripper.disable()
    gripper.clear_error()
    assert sim.regs[Reg.ERROR] == 0


def test_pgea_thermal_derate_and_overheat_protect() -> None:
    now_box = [100.0]
    sim = PGEASim(slave=1, clock=lambda: now_box[0], initialized_on_boot=True)
    gripper = PGEAGripper(LoopbackTransport(sim.feed), slave=1, stroke_mm=10.0)
    protected_temps: list[int | None] = []

    cfg = GripperLoopConfig(
        watchdog_s=1.0,
        temp_every=1,
        derate_c=70.0,
        release_c=82.0,
        hysteresis_c=10.0,
        derate_force_pct=30,
        min_force_pct=20,
        overheat_action="hold",
    )
    loop = GripperLoop(
        gripper,
        cfg,
        clock=lambda: now_box[0],
        on_thermal_protect=lambda temp: protected_temps.append(temp),
    )

    # 常温（35℃）：力按请求 80% 下发
    sim._temp = 35.0
    assert loop.submit(GripperCommand(opening_mm=4.0, force_pct=80, speed_pct=50)) is True
    snap = loop.step()
    assert snap.thermal == Thermal.NORMAL
    assert sim.regs[Reg.FORCE] == 80

    # 升温至 72℃：进入 DERATED，力被限制到 30%
    now_box[0] += 0.05
    sim._temp = 72.0
    assert loop.submit(GripperCommand(opening_mm=3.0, force_pct=80, speed_pct=50)) is True
    snap = loop.step()
    assert snap.thermal == Thermal.DERATED
    assert sim.regs[Reg.FORCE] == 30

    # 升温至 85℃：触发 PROTECT、拒收新指令并调用 on_thermal_protect
    now_box[0] += 0.05
    sim._temp = 85.0
    loop.submit(GripperCommand(opening_mm=2.0, force_pct=80, speed_pct=50))
    snap = loop.step()
    assert snap.thermal == Thermal.PROTECT
    assert protected_temps == [85]
    assert loop.submit(GripperCommand(opening_mm=1.0, force_pct=80, speed_pct=50)) is False

    # 降温至 55℃（< 70 - 10）：恢复 NORMAL
    now_box[0] += 0.05
    sim._temp = 55.0
    snap = loop.step()
    assert snap.thermal == Thermal.NORMAL


def test_pgea_service_sim_lifecycle_samples_and_estop(monkeypatch) -> None:
    monkeypatch.setenv("APPSTATION_HAL_MODE", "test")
    cfg = default_config()
    cfg["gripper"]["leftEnabled"] = True
    cfg["gripper"]["rightEnabled"] = True
    svc = PgeaGripperService()
    try:
        svc.ensure_started(cfg)
        time.sleep(0.08)
        status = svc.status(cfg)
        assert status["pgeaManaged"] is True
        assert status["sides"]["left"]["positionSource"] == "pgea_read"
        assert status["sides"]["left"]["positionOk"] is True
        assert status["sides"]["left"]["sample"]["protocol"] == "pgea"

        # 移动到 4.0 mm（轮询等待仿真完成）
        ok, _msg, _pos, _extra = svc.manual_command(cfg, "left", "target", 4.0, force_pct=35, speed_pct=100)
        assert ok is True
        deadline = time.monotonic() + 2.0
        st = svc.status(cfg)["sides"]["left"]
        while time.monotonic() < deadline and abs(st["positionMm"] - 4.0) >= 0.2:
            time.sleep(0.05)
            st = svc.status(cfg)["sides"]["left"]
        assert abs(st["positionMm"] - 4.0) < 0.2

        # 历史采样环可用且 seq 单调
        batch = svc.samples_since(svc.instance_id, 0, 0)
        rows_left = batch["gripperSampleHistory"]["left"]
        assert len(rows_left) >= 1
        assert batch["latestSeq"][0] >= rows_left[-1][0]
        assert len(rows_left[-1]) == 12

        # 急停锁存拒绝手动移动，解除后恢复
        svc.set_estop_latched(True)
        ok_estop, msg_estop, _p, _e = svc.manual_command(cfg, "left", "target", 6.0)
        assert ok_estop is False
        assert "急停" in msg_estop
        svc.set_estop_latched(False)
        ok2, _msg2, _p2, _e2 = svc.manual_command(cfg, "left", "target", 6.0)
        assert ok2 is True

        # 诊断返回单侧探针结果
        ok_diag, _diag_msg, _diag_pos, diag_detail = svc.diagnose(cfg, "left")
        assert ok_diag is True
        assert isinstance(diag_detail, dict)
    finally:
        svc.stop()


def test_pgea_policy_feedback_and_raw_samples_round_trip(tmp_path: Path) -> None:
    pytest.importorskip("pyarrow.parquet")
    # 1. PolicyGripperFeedback PGEA 1000 分度正向映射（±0.05 mm 容差）
    now_t = 10_000.0
    assert gripper_target_reached(
        {
            "positionOk": True,
            "positionSource": "pgea_read",
            "positionMm": 5.04,
            "positionSampleTs": now_t - 20,
            "lastCommandTs": now_t - 50,
        },
        target_mm=5.0,
        stroke_mm=10.0,
        sent_at_ms=now_t - 60,
        now_ms=now_t,
    ) is True
    assert gripper_target_reached(
        {
            "positionOk": True,
            "positionSource": "pgea_read",
            "positionMm": 5.20,
            "positionSampleTs": now_t - 20,
            "lastCommandTs": now_t - 50,
        },
        target_mm=5.0,
        stroke_mm=10.0,
        sent_at_ms=now_t - 60,
        now_ms=now_t,
    ) is False

    tracker = GripperIncrementTracker(stroke_mm=10.0, min_gap_mm=1.02, max_step_mm=0.2, encoder_steps=1000)
    assert math.isclose(tracker.next_target(5.0, -0.1), 4.9, abs_tol=1e-6)

    # 2. PGEA 12 列原始采样收集与 parquet 落盘
    recorder = object.__new__(DatasetRecorderService)
    recorder._record_fps_hz = 30
    recorder._episode_index = 1
    recorder._participation = {"version": "appstation.participation.v1", "arms": ["left"], "grippers": ["left"]}
    recorder._dataset_dir = tmp_path
    cfg = default_config()
    assert hal_gripper_sampling_fields(cfg)["gripperWorkerTransport"] == "pgea_serial"
    recorder._recording_config = lambda: cfg  # type: ignore[method-assign]
    recorder._require_dataset_dir = lambda: tmp_path  # type: ignore[method-assign]
    recorder._gripper_idle_check = "passed_without_current_threshold"

    collector = recorder._gripper_raw_collector()
    collector.begin_episode(100.0)
    # 12 列 PGEA 原始行: [seq, monotonic_us, pv, sv, cv, permille, cur, init, grip, err, temp, enabled]
    pgea_rows = [
        [1, 100_000_000, 1, 1, 1, 500, 20, 1, 1, 0, 35, 1],  # ARRIVED
        [2, 100_020_000, 1, 1, 1, 480, 350, 1, 2, 0, 36, 1],  # GRASPED
        [3, 100_040_000, 1, 1, 1, 480, 360, 1, 2, 0, 36, 1],  # GRASPED
        [4, 100_060_000, 1, 1, 1, 480, 360, 1, 2, 0, 36, 1],  # GRASPED
    ]
    collector.ingest(
        {
            "gripperSampleHistoryFormat": gripper_raw_samples.PGEA_SAMPLE_HISTORY_FORMAT,
            "gripperSampleInstanceId": "pgea-test-1",
            "gripperSampleHistory": {"left": [], "right": pgea_rows},
        },
        target_stamp_s=100.0,
        targets=[10.0, 2.0],
    )
    payload = recorder._gripper_raw_episode_payload()
    assert payload is not None
    assert recorder._episode_gripper_raw_meta["transport"] == "pgea_serial"
    assert len(recorder._episode_gripper_raw_meta["contactEvents"]) == 1
    assert recorder._episode_gripper_raw_meta["contactEvents"][0]["hardwareSide"] == "right"
    assert math.isclose(payload.rows[0]["gap_mm"], 5.0, abs_tol=1e-6)


def test_pgea_config_migration_and_resume_mismatch(tmp_path: Path) -> None:
    # 旧版未写 model/driver 的 26mm Jodell 配置自动迁移到 PGEA-2-10-O-S 并保留串口
    dir1 = tmp_path / "legacy"
    dir1.mkdir()
    legacy = {
        "gripper": {
            "leftPort": "COM11",
            "rightPort": "COM12",
            "leftSlaveId": 10,
            "rightSlaveId": 9,
            "strokeMm": 26.0,
            "targetLeftMm": 26.0,
            "targetRightMm": 26.0,
        },
        "storage": {"recordStartGripperMm": 26.0},
    }
    (dir1 / "config.json").write_text(json.dumps(legacy), encoding="utf-8")
    migrated = SettingsService(dir1, LogService(emit_startup=False)).get_config()
    assert migrated["gripper"]["driver"] == "pgea"
    assert migrated["gripper"]["model"] == "PGEA-2-10-O-S"
    assert migrated["gripper"]["leftPort"] == "COM11"
    assert migrated["gripper"]["rightPort"] == "COM12"
    assert migrated["gripper"]["leftSlaveId"] == 1
    assert migrated["gripper"]["rightSlaveId"] == 1
    assert migrated["gripper"]["strokeMm"] == 10.0
    assert migrated["gripper"]["targetLeftMm"] == 10.0
    assert migrated["storage"]["recordStartGripperMm"] == 10.0

    # 显式指定 driver="jodell" 的配置保持不变
    dir2 = tmp_path / "jodell"
    dir2.mkdir()
    explicit_jodell = {
        "gripper": {
            "driver": "jodell",
            "strokeMm": 26.0,
            "leftSlaveId": 10,
            "rightSlaveId": 9,
        },
    }
    (dir2 / "config.json").write_text(json.dumps(explicit_jodell), encoding="utf-8")
    kept = SettingsService(dir2, LogService(emit_startup=False)).get_config()
    assert kept["gripper"]["driver"] == "jodell"
    assert kept["gripper"]["strokeMm"] == 26.0
    assert kept["gripper"]["leftSlaveId"] == 10

    # 数据集续录拒绝 Jodell 26mm 与 PGEA 10mm 混录
    contract = data_contract_metadata()
    origin = {"valid": True, "leftValid": True, "rightValid": True, "leftPulse": [0.0] * 6, "rightPulse": [0.0] * 6}
    motion = {
        "kinematics": {
            "axisOrder": ["X", "Y", "Z", "Roll", "Pitch", "Yaw"],
            "axisUnitSpec": ["mm", "mm", "mm", "deg", "deg", "deg"],
            "leftSignedPulsePerUnit": [1.0] * 6,
            "rightSignedPulsePerUnit": [1.0] * 6,
        }
    }
    cameras = {
        "fps": 30,
        "globalIdentity": "usb:global",
        "wristLeftIdentity": "usb:wl",
        "wristRightIdentity": "usb:wr",
    }
    resolutions = {
        "global": {"capture": "640x480", "saved": "640x480"},
        "wrist_left": {"capture": "640x480", "saved": "640x480"},
        "wrist_right": {"capture": "640x480", "saved": "640x480"},
    }
    features = {"observation.state": {"dtype": "float32", "shape": [14], "names": None}}
    info = {
        "fps": 30,
        "total_frames": 30,
        "total_episodes": 1,
        "dataContract": contract,
        "features": features,
    }
    saved = {
        "dataContract": contract,
        "recordingFormat": recording_format_metadata(),
        "participation": None,
        "sessionOrigin": origin,
        "hardware": {
            "cameras": cameras,
            "cameraResolutions": resolutions,
            "motion": motion,
            "gripper": {"driver": "jodell", "model": "Jodell", "strokeMm": 26.0},
        },
    }
    err = resume_metadata_error(
        info,
        saved,
        fps=30,
        origin=origin,
        selected=None,
        cameras=cameras,
        resolutions=resolutions,
        features=features,
        motion=motion,
        gripper={"driver": "pgea", "model": "PGEA-2-10-O-S", "strokeMm": 10.0},
    )
    assert err and ("夹爪" in err or "行程" in err)


def test_pgea_policy_observation_and_command_api_integration(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("APPSTATION_HAL_MODE", "test")
    monkeypatch.setenv("APPSTATION_DISABLE_CAMERA_PROBE", "1")
    app = create_app(tmp_path)
    cfg = app.state.settings.get_config()
    assert cfg["gripper"]["driver"] == "pgea"
    assert cfg["gripper"]["strokeMm"] == 10.0
    cfg["gripper"].update(leftEnabled=True, rightEnabled=True, leftPort="sim:left", rightPort="sim:right")
    app.state.settings.save_config(cfg)

    # 通过模拟 PGEA 串口启动读取，验证策略观测直接走 pgea_read
    app.state.services.pgea_gripper.ensure_started(cfg)
    app.state.hal.motion_state = AsyncMock(return_value={"positions": [0.0] * 12})
    time.sleep(0.1)

    with TestClient(app) as client:
        monkeypatch.setenv("APPSTATION_HAL_MODE", "real")
        rsp = client.get("/api/policy/observation", params={"controlledSides": ["left", "right"]})
        assert rsp.status_code == 200, rsp.text
        data = rsp.json()["data"]
        assert data["gripperFeedback"]["left"]["source"] == "pgea_read"
        assert data["gripperFeedback"]["right"]["source"] == "pgea_read"
        assert 0.0 <= data["state"][6] <= 10.0
        assert 0.0 <= data["state"][13] <= 10.0


def test_pgea_status_frontend_contract_and_idle_running() -> None:
    cfg = default_config()
    assert cfg["storage"]["recordStartGripperMm"] == 10.0
    cfg["gripper"].update(leftPort="sim:left", rightPort="sim:right")

    svc = PgeaGripperService()
    try:
        # 1. 未启动时离线状态字典也包含前端统一字段，避免访问 undefined
        offline_detail = svc._side_status_dict(cfg, "left", None)
        assert offline_detail["driver"] == "pgea"
        assert offline_detail["motorTempC"] is None
        assert offline_detail["currentMa"] == 0
        assert offline_detail["thermalState"] == "normal"
        assert offline_detail["thermalFactor"] == 1.0
        assert offline_detail["initStateText"] == "离线"

        # 2. 启动后台串口轮询但未激活遥操作：running 必须为 True 供前端反馈健康判定
        svc.ensure_started(cfg)
        svc.set_teleop_active(False)
        time.sleep(0.12)
        st = svc.status(cfg)
        assert st["running"] is True
        assert st["workersRunning"] is True
        assert st["teleopActive"] is False
        for side in ("left", "right"):
            detail = st["sides"][side]
            assert detail["driver"] == "pgea"
            assert detail["model"] == "PGEA-2-10-O-S"
            assert detail["motorTempC"] == detail["temperatureC"]
            assert detail["currentMa"] == detail["currentRaw"]
            assert detail["thermalState"] in {"normal", "derated", "critical"}
            assert isinstance(detail["thermalFactor"], float)
            assert detail["initStateText"]
            assert detail["forcePct"] == cfg["gripper"]["forcePct"]
            assert detail["speedPct"] == cfg["gripper"]["speedPct"]
    finally:
        svc.stop()
