"""轻量化 PICO-4 遥操作引擎、坐标/轴序换算、安全看门狗与 FastAPI 路由回归测试。"""
from __future__ import annotations

import asyncio
import json
import math
import socket
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.core.config import SettingsService
from backend.core.defaults import default_config
from backend.core.logging import LogService
from backend.services.pgea_gripper_service import PgeaGripperService
from backend.services.pico_teleop import (
    PicoTeleopService,
    _SourcePacket,
    _UdpSource,
    hardware_to_mapper_state_14d,
    mapper_action_to_hardware_targets,
    pico_config_from_app_config,
)
from backend.teleop_pico import (
    DEFAULT_HOME_ACTION,
    SUPPORTED_FILTER_METHODS,
    BimanualTeleopMapper,
    HandInput,
    XRoboPoller,
    create_filter,
    load_teleop_config,
)


def test_teleop_pico_zero_heavy_dependencies() -> None:
    forbidden = ("pxr", "omni", "isaacsim", "carb", "torch", "rclpy")
    loaded = [m for m in forbidden if m in sys.modules]
    assert loaded == []


@pytest.mark.parametrize("method", SUPPORTED_FILTER_METHODS)
def test_all_seven_tremor_filters_run_and_attenuate_10hz(method: str) -> None:
    cfg = load_teleop_config()["filter"]
    cfg["method"] = method
    flt = create_filter(cfg, dim=6, is_rotation_mask=(False, False, False, True, True, True))
    dt = 1.0 / 90.0
    outs = []
    for k in range(180):
        t = k * dt
        tremor = 0.01 * math.sin(2.0 * math.pi * 10.0 * t)
        outs.append(flt.update([tremor, 0.0, 0.0, tremor, 0.0, 0.0], dt)[0])
    steady = outs[90:]
    peak = max(abs(v) for v in steady)
    if method == "none":
        assert peak > 0.009
    else:
        assert peak < 0.009, f"filter {method} did not attenuate 10 Hz tremor: peak={peak}"


def test_mapper_clutch_gear_rotation_lock_jump_reject_and_events() -> None:
    cfg = load_teleop_config()
    mapper = BimanualTeleopMapper(cfg)
    mapper.set_measured_state(DEFAULT_HOME_ACTION)

    # 左手握紧离合并移动，右手按 A 切换录制、按 B 触发安全回原点（实机不直接跳变）
    h_l0 = HandInput(position=(0.0, 1.0, -0.3), orientation=(0.0, 0.0, 0.0, 1.0), grip=0.8, trigger=0.0, tracked=True)
    h_r0 = HandInput(position=(0.2, 1.0, -0.3), orientation=(0.0, 0.0, 0.0, 1.0), grip=0.0, trigger=0.5, tracked=True)
    a0, s0 = mapper.step(h_l0, h_r0, dt=0.02, now=1.0, apply_reset_home=False)
    assert s0["left_clutched"] is True
    assert s0["right_clutched"] is False

    # 左手 X 切档 + Y 锁旋转
    h_l1 = HandInput(
        position=(0.0, 1.0, -0.25),
        orientation=(0.0, 0.0, 0.0, 1.0),
        grip=0.8,
        primary_button=True,
        secondary_button=True,
        tracked=True,
    )
    a1, s1 = mapper.step(h_l1, h_r0, dt=0.02, now=1.02, apply_reset_home=False)
    assert "scale_preset:fine" in s1["events"]
    assert "rotation_locked:True" in s1["events"]
    assert s1["active_preset"] == "fine"
    assert s1["rotation_locked"] is True

    # 光学追踪突跳（>0.15 m）应被拒绝并计数
    h_jump = HandInput(position=(1.0, 1.0, -0.25), orientation=(0.0, 0.0, 0.0, 1.0), grip=0.8, tracked=True)
    _a2, s2 = mapper.step(h_jump, h_r0, dt=0.02, now=1.04, apply_reset_home=False)
    assert s2["jump_rejected"]["left"] == 1

    # 右手 A 触发 episode:start，右手 B 触发 reset_home 但不直接覆写动作到 URDF Home
    h_ra = HandInput(position=(0.2, 1.0, -0.3), orientation=(0.0, 0.0, 0.0, 1.0), primary_button=True, tracked=True)
    _a3, s3 = mapper.step(h_l0, h_ra, dt=0.02, now=1.06, apply_reset_home=False)
    assert "episode:start" in s3["events"]
    before_b = list(mapper.action)
    h_rb = HandInput(position=(0.2, 1.0, -0.3), orientation=(0.0, 0.0, 0.0, 1.0), secondary_button=True, tracked=True)
    a4, s4 = mapper.step(h_l0, h_rb, dt=0.02, now=1.08, apply_reset_home=False)
    assert "reset_home" in s4["events"]
    assert s4["left_clutched"] is False
    assert a4 == before_b


def test_golden_v1_replay_parity_if_reference_present() -> None:
    golden = Path(
        "/home/nkj/.gemini/antigravity/brain/82773355-9d10-4e5f-9291-e5265567e3b4/scratch"
        "/micro_station_isaac/packages/micromani_teleop/tests/data/golden_v1.jsonl"
    )
    if not golden.is_file():
        pytest.skip("golden_v1.jsonl reference fixture not present")
    cfg = load_teleop_config()
    cfg["safety"]["watchdog_timeout_s"] = 1.0
    mapper = BimanualTeleopMapper(cfg)
    mapper.set_measured_state(DEFAULT_HOME_ACTION)

    def _hand(d: dict | None) -> HandInput | None:
        if d is None:
            return None
        return HandInput(
            position=tuple(d["position"]) if d.get("position") is not None else None,
            orientation=tuple(d["orientation"]) if d.get("orientation") is not None else None,
            thumbstick=tuple(d["thumbstick"]),
            trigger=float(d["trigger"]),
            grip=float(d["grip"]),
            primary_button=bool(d["primary_button"]),
            secondary_button=bool(d["secondary_button"]),
            thumbstick_click=bool(d["thumbstick_click"]),
            tracked=bool(d["tracked"]),
        )

    steps = 0
    with golden.open("r", encoding="utf-8") as fp:
        for line in fp:
            if not line.strip():
                continue
            rec = json.loads(line)
            steps += 1
            if rec.get("measured_sync") is not None:
                mapper.set_measured_state(rec["measured_sync"])
            if rec.get("watchdog_release"):
                mapper.release_clutches()
                action = list(mapper.action)
                status = mapper.status_dict()
                status["events"] = ["watchdog_timeout_release"]
            else:
                action, status = mapper.step(_hand(rec["left"]), _hand(rec["right"]), dt=float(rec["dt"]), now=float(rec["now"]))
            for a, b in zip(action, rec["action"]):
                assert abs(a - b) <= 1e-12
            assert status["events"] == rec["events"]
            assert status["active_preset"] == rec["active_preset"]
            assert status["rotation_locked"] == rec["rotation_locked"]
    assert steps >= 3000


def test_axis_swap_operator_hardware_mapping_and_legacy_soft_limits() -> None:
    cfg = default_config()
    cfg["motion"]["rotationWorkLimits"]["enabled"] = False
    cfg["motion"]["origin"] = {
        "valid": True,
        "leftValid": True,
        "rightValid": True,
        "leftPulse": [0.0] * 6,
        "rightPulse": [0.0] * 6,
    }
    # 硬件左（= 操作者右）: X=1000um, Pitch=2deg, Yaw=3deg；硬件右（= 操作者左）: Y=-2000um, Pitch=-1deg, Yaw=4deg
    motion_state = {
        "positions": [1000.0, 0.0, 0.0, 0.5, 2.0, 3.0, 0.0, -2000.0, 0.0, -0.5, -1.0, 4.0],
    }
    state_14d, origin_ui, limits_by_hw = hardware_to_mapper_state_14d(
        cfg, motion_state, {"left": 8.0, "right": 6.0}
    )
    # 操作者左 = 硬件右: [x=0, y=-0.002m, z=0, rx=-0.5deg, rz=Yaw=4deg, ry=Pitch=-1deg, grip=3mm=0.003m]
    assert math.isclose(state_14d[1], -0.002, abs_tol=1e-9)
    assert math.isclose(math.degrees(state_14d[3]), -0.5, abs_tol=1e-6)
    assert math.isclose(math.degrees(state_14d[4]), 4.0, abs_tol=1e-6)  # rz = Yaw
    assert math.isclose(math.degrees(state_14d[5]), -1.0, abs_tol=1e-6)  # ry = Pitch
    assert math.isclose(state_14d[6], 0.003, abs_tol=1e-9)

    # 操作者右 = 硬件左
    assert math.isclose(state_14d[7], 0.001, abs_tol=1e-9)
    assert math.isclose(math.degrees(state_14d[11]), 3.0, abs_tol=1e-6)  # rz = Yaw
    assert math.isclose(math.degrees(state_14d[12]), 2.0, abs_tol=1e-6)  # ry = Pitch
    assert math.isclose(state_14d[13], 0.004, abs_tol=1e-9)

    # 往返转换：确认 Pitch/Yaw 换回硬件 UI 顺序，且夹爪受 ICF 1.02mm 保护
    action = list(state_14d)
    action[6] = 0.0001  # 0.2 mm -> 应被 ICF 最小夹缝保护钳位到 >= 1.02 mm
    hw_targets, dataset_14d = mapper_action_to_hardware_targets(cfg, action, origin_ui, limits_by_hw)
    assert math.isclose(hw_targets["right"]["absUi"][1], -2000.0, abs_tol=1e-4)
    assert math.isclose(hw_targets["right"]["absUi"][4], -1.0, abs_tol=1e-4)  # Pitch
    assert math.isclose(hw_targets["right"]["absUi"][5], 4.0, abs_tol=1e-4)  # Yaw
    assert hw_targets["right"]["gripperMm"] >= 1.02
    assert math.isclose(dataset_14d[4], -1000.0, abs_tol=1e-2)  # Pitch mdeg
    assert math.isclose(dataset_14d[5], 4000.0, abs_tol=1e-2)  # Yaw mdeg
    assert dataset_14d[6] >= 1.02


def test_xrobot_poller_dedup_and_untracked_clutch_guard() -> None:
    class FakeSdk:
        stamp = 100
        left_pose = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]  # 非单位四元数 -> untracked
        left_grip = 1.0

        def get_time_stamp_ns(self): return self.stamp
        def get_headset_pose(self): return [0, 1.5, 0, 0, 0, 0, 1]
        def get_left_controller_pose(self): return self.left_pose
        def get_right_controller_pose(self): return [0.2, 1.0, -0.3, 0, 0, 0, 1]
        def get_left_axis(self): return [0.0, 0.0]
        def get_right_axis(self): return [0.0, 0.0]
        def get_left_trigger(self): return 0.2
        def get_right_trigger(self): return 0.3
        def get_left_grip(self): return self.left_grip
        def get_right_grip(self): return 0.9
        def get_X_button(self): return False
        def get_Y_button(self): return False
        def get_A_button(self): return False
        def get_B_button(self): return False
        def get_left_menu_button(self): return False
        def get_right_menu_button(self): return False
        def get_left_axis_click(self): return False
        def get_right_axis_click(self): return False

    now_box = [10.0]
    sdk = FakeSdk()
    poller = XRoboPoller(sdk, stale_s=0.2, clock=lambda: now_box[0])

    f1 = poller.poll()
    assert f1 is not None
    assert f1.left.tracked is False
    assert f1.left.grip == 0.0  # 未跟踪绝不允许锁存离合
    assert f1.right.tracked is True and f1.right.grip == 0.9

    # 相同时间戳去重返回 None
    assert poller.poll() is None
    assert poller.stats["repeats"] == 1

    # 超过 200 ms 无新帧 -> connected=False
    now_box[0] += 0.25
    assert poller.connected is False


def test_udp_source_drains_burst_and_parses_packet() -> None:
    src = _UdpSource(host="127.0.0.1", port=0, stale_s=0.5)
    src.start()
    try:
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            for seq in range(5):
                pkt = {
                    "frame": "openxr",
                    "left": {
                        "position": {"x": 0.1 * seq, "y": 1.0, "z": -0.3},
                        "rotation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0},
                        "trigger": 0.4,
                        "grip": 0.8,
                        "isTracked": True,
                    },
                }
                tx.sendto(json.dumps(pkt).encode("utf-8"), ("127.0.0.1", src.bound_port))
        finally:
            tx.close()

        deadline = time.monotonic() + 1.5
        latest = None
        while time.monotonic() < deadline:
            latest = src.latest()
            if latest is not None and latest.left is not None and math.isclose(latest.left.position[0], 0.4, abs_tol=1e-6):
                break
            time.sleep(0.02)
        assert latest is not None and latest.left is not None
        assert math.isclose(latest.left.position[0], 0.4, abs_tol=1e-6)
        assert src.stats()["connected"] is True
    finally:
        src.close()


def test_pico_service_watchdog_estop_and_hal_dispatch(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("APPSTATION_HAL_MODE", "test")
    logs = LogService(emit_startup=False)
    settings = SettingsService(tmp_path, logs)
    cfg = settings.get_config()
    cfg["teleop"]["leftConnected"] = True
    cfg["teleop"]["rightConnected"] = True
    settings.save_config(cfg, emit_log=False)

    hal_calls: list[tuple[str, dict]] = []

    class FakeHal:
        async def motion_state(self):
            return {"positions": [0.0] * 12, "pulses": [0.0] * 12, "estop_active": False}

        async def command(self, name: str, payload: dict | None = None):
            hal_calls.append((name, payload or {}))
            return {"response": {"ok": True}}

    now_box = [100.0]
    pgea = PgeaGripperService()
    svc = PicoTeleopService(settings, FakeHal(), logs, pgea_gripper=pgea, clock=lambda: now_box[0])
    try:
        # 1. 新鲜手柄样本 -> 下发 motion.replay_absolute_target 且记录 action_history
        pkt = _SourcePacket(
            left=HandInput(position=(0.0, 1.0, -0.3), orientation=(0.0, 0.0, 0.0, 1.0), grip=0.9, trigger=0.5, tracked=True),
            right=HandInput(position=(0.2, 1.0, -0.3), orientation=(0.0, 0.0, 0.0, 1.0), grip=0.9, trigger=0.5, tracked=True),
            stamp_s=now_box[0],
        )
        asyncio.run(svc.step_once(cfg, injected_packet=pkt))
        now_box[0] += 0.02
        pkt2 = _SourcePacket(
            left=HandInput(position=(0.0, 1.0, -0.22), orientation=(0.0, 0.0, 0.0, 1.0), grip=0.9, trigger=0.5, tracked=True),
            right=HandInput(position=(0.2, 1.0, -0.3), orientation=(0.0, 0.0, 0.0, 1.0), grip=0.9, trigger=0.5, tracked=True),
            stamp_s=now_box[0],
        )
        st = asyncio.run(svc.step_once(cfg, injected_packet=pkt2))
        assert st["left_clutched"] is True
        assert any(name == "motion.replay_absolute_target" for name, _ in hal_calls)
        assert svc.latest_action_at(now_box[0]) is not None

        # 2. 超过 200 ms 未收到新包 -> 看门狗触发、离合释放并发送 motion.teleop_stop_side
        hal_calls.clear()
        now_box[0] += 0.30
        st_wd = asyncio.run(svc.step_once(cfg, injected_packet=pkt2))
        assert st_wd["watchdogTripped"] is True
        assert st_wd["left_clutched"] is False
        assert any(name == "motion.teleop_stop_side" for name, _ in hal_calls)

        # 3. 急停锁存后拒绝运动下发（同时验证共享 MotionSafetyGate.latched 同步拦截）
        hal_calls.clear()
        svc.safety.latched = True
        now_box[0] += 0.02
        pkt3 = _SourcePacket(
            left=HandInput(position=(0.0, 1.0, -0.15), orientation=(0.0, 0.0, 0.0, 1.0), grip=0.9, trigger=0.5, tracked=True),
            right=pkt2.right,
            stamp_s=now_box[0],
        )
        st_es = asyncio.run(svc.step_once(cfg, injected_packet=pkt3))
        assert st_es["estopLatched"] is True
        assert not any(name == "motion.replay_absolute_target" for name, _ in hal_calls)

        svc.safety.latched = False
        svc.set_estop_latched(True)
        now_box[0] += 0.02
        pkt3.stamp_s = now_box[0]
        st_es2 = asyncio.run(svc.step_once(cfg, injected_packet=pkt3))
        assert st_es2["estopLatched"] is True
        assert not any(name == "motion.replay_absolute_target" for name, _ in hal_calls)
    finally:
        pgea.stop()


def test_pico_teleop_rest_api_routes_and_real_mode_missing_sdk(tmp_path: Path, monkeypatch) -> None:
    from backend.teleop_pico import SUPPORTED_FILTER_METHODS
    from backend.tests.test_control_watchdog import confirm_mock_browser_lease

    monkeypatch.setenv("APPSTATION_HAL_MODE", "test")
    monkeypatch.setenv("APPSTATION_DISABLE_CAMERA_PROBE", "1")
    app = create_app(tmp_path)
    with TestClient(app) as client:
        # 0. 未持控制租约（旁观浏览器）应被 409 拦截
        no_lease_rsp = client.post("/api/teleop/pico/connect", json={"source": "mock"})
        assert no_lease_rsp.status_code == 409
        assert no_lease_rsp.json()["detail"]["code"] == "CONTROL_LEASE_UNAVAILABLE"
        assert client.put("/api/teleop/pico/config", json={"watchdogMs": 300}).status_code == 409
        assert client.post("/api/teleop/pico/gear", json={"preset": "fine"}).status_code == 409
        assert client.post("/api/teleop/pico/filter", json={"method": "ema"}).status_code == 409
        assert client.post("/api/teleop/pico/rotation_lock", json={"locked": True}).status_code == 409

        # 确认浏览器控制租约并解除开机急停门闩
        session = asyncio.run(confirm_mock_browser_lease(app.state.control_watchdog))
        client.headers["X-Control-Session"] = session
        assert client.post("/api/motion/safety/acknowledge").status_code == 200

        # 0.5 急停锁存时拒绝连接 PICO-4，且不修改 leftConnected/rightConnected
        app.state.commands.safety.latched = True
        blocked_rsp = client.post("/api/teleop/pico/connect", json={"source": "mock"})
        assert blocked_rsp.status_code == 409
        assert blocked_rsp.json()["detail"]["code"] == "SAFETY_BLOCKED"
        assert app.state.settings.get_config()["teleop"]["leftConnected"] is False
        app.state.commands.safety.latched = False

        # 1. 连接 mock 源并验证统一前后端契约字段
        rsp = client.post("/api/teleop/pico/connect", json={"source": "mock"})
        assert rsp.status_code == 200, rsp.text
        st = rsp.json()["data"]
        assert st["running"] is True and st["active"] is True
        assert "left" in st and "right" in st
        assert isinstance(st["left"]["stick"], list) and len(st["left"]["stick"]) == 2
        assert st["gearPreset"] == st["active_preset"]
        assert isinstance(st["gearIndex"], int) and isinstance(st["gearName"], str)
        assert isinstance(st["gearScale"], float)
        assert st["filterType"] == st["filter_method"]
        assert "framesReceived" in st and "commandsSent" in st and "sdkAvailable" in st

        # 2. PICO-4 运行期间拒绝力传感器去皮自检
        tare_rsp = client.post("/api/sensors/tare", json={"unloadedConfirmed": True})
        assert tare_rsp.status_code == 503

        # 3. 档位切换兼容 preset 名称与 gearIndex 索引
        gear_rsp = client.post("/api/teleop/pico/gear", json={"preset": "ultra_fine"})
        assert gear_rsp.status_code == 200
        assert gear_rsp.json()["data"]["active_preset"] == "ultra_fine"
        assert gear_rsp.json()["data"]["gearPreset"] == "ultra_fine"
        assert gear_rsp.json()["data"]["gearIndex"] == 4

        gear_idx_rsp = client.post("/api/teleop/pico/gear", json={"gearIndex": 0})
        assert gear_idx_rsp.status_code == 200
        assert gear_idx_rsp.json()["data"]["gearPreset"] == "direct_1to1"
        assert gear_idx_rsp.json()["data"]["gearIndex"] == 0

        # 4. 锁旋转与全部 7 种滤波器热更新（同时兼容 filterType 别名）
        lock_rsp = client.post("/api/teleop/pico/rotation_lock", json={"locked": True})
        assert lock_rsp.status_code == 200
        assert lock_rsp.json()["data"]["rotation_locked"] is True
        assert lock_rsp.json()["data"]["rotationLocked"] is True

        for method in SUPPORTED_FILTER_METHODS:
            flt_rsp = client.post("/api/teleop/pico/filter", json={"method": method})
            assert flt_rsp.status_code == 200, flt_rsp.text
            assert flt_rsp.json()["data"]["filter_method"] == method
            assert flt_rsp.json()["data"]["filterType"] == method
            assert flt_rsp.json()["data"]["filterEnabled"] is (method != "none")

        alias_flt = client.post("/api/teleop/pico/filter", json={"filterType": "kalman_cv"})
        assert alias_flt.status_code == 200
        assert alias_flt.json()["data"]["filterType"] == "kalman_cv"

        # 5. PUT /api/teleop/pico/config 与 PUT /api/settings 热更新映射器
        cfg_rsp = client.put(
            "/api/teleop/pico/config",
            json={"watchdogMs": 350, "clutch": {"mode": "toggle"}, "allowBButtonReturnHome": True},
        )
        assert cfg_rsp.status_code == 200, cfg_rsp.text
        assert cfg_rsp.json()["data"]["pico"]["watchdogMs"] == 350
        assert cfg_rsp.json()["data"]["pico"]["clutch"]["mode"] == "toggle"

        disc_rsp = client.post("/api/teleop/pico/disconnect")
        assert disc_rsp.status_code == 200
        assert disc_rsp.json()["data"]["running"] is False

        # 通过 PUT /api/settings 同步热更新 PICO-4 档位与旋转锁
        full_cfg = client.get("/api/settings").json()
        full_cfg["teleop"]["pico"]["activePreset"] = "fine"
        full_cfg["teleop"]["pico"]["rotationLocked"] = False
        put_rsp = client.put("/api/settings", json=full_cfg)
        assert put_rsp.status_code == 200, put_rsp.text
        st_after_put = client.get("/api/teleop/pico/status").json()["data"]
        assert st_after_put["gearPreset"] == "fine"
        assert st_after_put["rotationLocked"] is False

        # 6. 真实模式下缺失 xrobotoolkit_sdk 时明确报错并回滚 leftConnected/rightConnected
        monkeypatch.setenv("APPSTATION_HAL_MODE", "real")
        fail_rsp = client.post(
            "/api/teleop/pico/connect",
            json={"source": "xrobotoolkit", "sdkModule": "nonexistent_xrobotoolkit_sdk_xyz"},
        )
        assert fail_rsp.status_code == 503
        assert fail_rsp.json()["detail"]["code"] == "PICO_TELEOP_UNAVAILABLE"
        after_fail = app.state.settings.get_config()
        assert after_fail["teleop"]["leftConnected"] is False
        assert after_fail["teleop"]["rightConnected"] is False


def test_s1_gripper_soft_pickup_prevents_drop_on_start_sleep_and_watchdog(tmp_path: Path, monkeypatch) -> None:
    """S1：验证启动、手柄休眠、看门狗超时后必须完成对位接管才向 PGEA 下发，绝不瞬间松爪。"""
    monkeypatch.setenv("APPSTATION_HAL_MODE", "test")
    logs = LogService(emit_startup=False)
    settings = SettingsService(tmp_path, logs)
    cfg = settings.get_config()
    cfg["teleop"]["leftConnected"] = True
    cfg["teleop"]["rightConnected"] = True
    settings.save_config(cfg, emit_log=False)

    class FakeHal:
        async def motion_state(self):
            return {"positions": [0.0] * 12, "pulses": [0.0] * 12, "estop_active": False}

        async def command(self, name: str, payload: dict | None = None):
            return {"response": {"ok": True}}

    class FakeSnap:
        def __init__(self, opening_mm: float) -> None:
            self.online = True
            self.initialized = True
            self.disable_latched = False
            self.opening_mm = opening_mm

    submitted: list[tuple[str, float]] = []

    class FakePgea:
        def __init__(self) -> None:
            self.openings = {"left": 3.0, "right": 3.0}  # 正夹持 3.0 mm 工件

        def latest_snapshot(self, side: str):
            return FakeSnap(self.openings[side])

        def latest_opening_mm(self, side: str):
            return self.openings[side]

        def set_teleop_active(self, _active: bool) -> None:
            pass

        def submit_teleop_target(self, _cfg, side: str, opening_mm: float) -> bool:
            submitted.append((side, opening_mm))
            return True

    now_box = [200.0]
    pgea = FakePgea()
    svc = PicoTeleopService(settings, FakeHal(), logs, pgea_gripper=pgea, clock=lambda: now_box[0])
    svc.reconfigure_from_config(cfg)

    # 1. 启动首帧扳机=0（对应 10 mm 全开），夹爪正夹持 3.0 mm -> 绝不能下发全开，action 保持 3.0 mm
    pkt_open = _SourcePacket(
        left=HandInput(position=(0.0, 1.0, -0.3), orientation=(0.0, 0.0, 0.0, 1.0), grip=0.0, trigger=0.0, tracked=True),
        right=HandInput(position=(0.2, 1.0, -0.3), orientation=(0.0, 0.0, 0.0, 1.0), grip=0.0, trigger=0.0, tracked=True),
        stamp_s=now_box[0],
    )
    st1 = asyncio.run(svc.step_once(cfg, injected_packet=pkt_open))
    assert st1["left"]["gripperSynced"] is False
    assert st1["right"]["gripperSynced"] is False
    assert submitted == []
    act1 = svc.latest_action_at(now_box[0])
    assert act1 is not None and math.isclose(act1[6], 3.0, abs_tol=1e-4) and math.isclose(act1[13], 3.0, abs_tol=1e-4)

    # 2. 操作员捏扳机到 0.68（对应 3.2 mm，距 3.0 mm <= 0.5 mm 容差）-> 完成对位接管并开始跟随
    now_box[0] += 0.02
    pkt_match = _SourcePacket(
        left=HandInput(position=(0.0, 1.0, -0.3), orientation=(0.0, 0.0, 0.0, 1.0), grip=0.0, trigger=0.68, tracked=True),
        right=HandInput(position=(0.2, 1.0, -0.3), orientation=(0.0, 0.0, 0.0, 1.0), grip=0.0, trigger=0.0, tracked=True),
        stamp_s=now_box[0],
    )
    st2 = asyncio.run(svc.step_once(cfg, injected_packet=pkt_match))
    # 操作者左对应硬件右，仅左手完成对位接管
    assert st2["left"]["gripperSynced"] is True
    assert st2["right"]["gripperSynced"] is False
    assert any(side == "right" and math.isclose(mm, 3.2, abs_tol=0.1) for side, mm in submitted)
    assert not any(side == "left" for side, _ in submitted)

    # 3. 左手柄休眠/丢追踪后再醒来扳机=0 -> 必须重新对位，绝不松掉工件
    submitted.clear()
    now_box[0] += 0.02
    pkt_sleep = _SourcePacket(
        left=HandInput(position=(0.0, 1.0, -0.3), orientation=(0.0, 0.0, 0.0, 1.0), grip=0.0, trigger=0.0, tracked=False),
        right=pkt_match.right,
        stamp_s=now_box[0],
    )
    st_sleep = asyncio.run(svc.step_once(cfg, injected_packet=pkt_sleep))
    assert st_sleep["left"]["gripperSynced"] is False
    assert submitted == []

    now_box[0] += 0.02
    pkt_wake = _SourcePacket(
        left=HandInput(position=(0.0, 1.0, -0.3), orientation=(0.0, 0.0, 0.0, 1.0), grip=0.0, trigger=0.0, tracked=True),
        right=pkt_match.right,
        stamp_s=now_box[0],
    )
    st_wake = asyncio.run(svc.step_once(cfg, injected_packet=pkt_wake))
    assert st_wake["left"]["gripperSynced"] is False
    assert submitted == []


def test_s2_joystick_deadman_switch_and_dt_rate_mode() -> None:
    """S2：验证实机默认配置下握把为摇杆死人开关，且速率模式严格乘 dt、全档位 < 1 mm/s。"""
    app_cfg = default_config()
    mapper_cfg = pico_config_from_app_config(app_cfg)
    assert mapper_cfg["clutch"]["require_for_joystick"] is True
    assert mapper_cfg["joystick"]["use_rate_mode"] is True

    # 1. 不按握把拨摇杆：严禁产生任何机械臂位移
    m = BimanualTeleopMapper(config=mapper_cfg)
    m.sync_action_to_measured([0.0] * 14)
    h_no_grip = HandInput(
        position=(0.0, 1.0, -0.3),
        orientation=(0.0, 0.0, 0.0, 1.0),
        thumbstick=(1.0, -1.0),
        grip=0.0,
        tracked=True,
    )
    for i in range(10):
        act, _ = m.step(h_no_grip, None, dt=0.02, now=1.0 + i * 0.02)
    assert math.isclose(act[0], 0.0, abs_tol=1e-9) and math.isclose(act[1], 0.0, abs_tol=1e-9)

    # 2. 按住握把拨摇杆：50 Hz × 10 拍 与 100 Hz × 20 拍（同为 0.2 s）总位移一致，且速度 = 0.2 mm/s < 1 mm/s
    def run_for_0_2s(dt: float, steps: int) -> float:
        mp = BimanualTeleopMapper(config=pico_config_from_app_config(app_cfg))
        mp.sync_action_to_measured([0.0] * 14)
        h_grip = HandInput(
            position=(0.0, 1.0, -0.3),
            orientation=(0.0, 0.0, 0.0, 1.0),
            thumbstick=(0.0, -1.0),
            grip=0.9,
            tracked=True,
        )
        t = 10.0
        # 首帧建立离合锚点后连续微调
        for _ in range(steps):
            t += dt
            out, _ = mp.step(h_grip, None, dt=dt, now=t)
        return out[0]

    dx_50hz = run_for_0_2s(0.02, 10)
    dx_100hz = run_for_0_2s(0.01, 20)
    # 0.2 s × 0.2 mm/s = 0.04 mm = 4e-5 m（在去死区归一化后近似相等且与频率无关）
    assert dx_50hz > 0.0
    assert math.isclose(dx_50hz, dx_100hz, rel_tol=0.05)
    assert dx_50hz / 0.2 < 0.001  # 严格 < 1 mm/s

    # 确认 5 个档位默认摇杆线速度全部 < 1 mm/s
    for preset_name, mm_s in app_cfg["teleop"]["pico"]["joystick"]["linearSpeedMmS"].items():
        assert 0.0 < float(mm_s) < 1.0, f"{preset_name} 速度 {mm_s} mm/s 超过 1 mm/s"


def test_s3_s4_s5_mutual_exclusion_motion_fail_reject_and_omega_isolation(tmp_path: Path, monkeypatch) -> None:
    """S3/S4/S5：双向互斥、读位置失败拒绝启动（不回退全零）、PICO/PGEA 下隔离 Omega 与 HAL 夹爪。"""
    from backend.core.data_contract import data_contract_metadata
    from backend.services.teleop_mapping import TeleopMappingService
    from backend.tests.test_control_watchdog import confirm_mock_browser_lease

    # S5-a：默认配置中 gripperTeleop.enabled 为 False；即使旧配置设为 True，PGEA 模式下也强制关闭 HAL 夹爪
    cfg_default = default_config()
    assert cfg_default["teleop"]["gripperTeleop"]["enabled"] is False
    cfg_stale = default_config()
    cfg_stale["gripper"]["driver"] = "pgea"
    cfg_stale["teleop"]["gripperTeleop"]["enabled"] = True

    class _DummySettings:
        def get_config(self): return cfg_stale

    class _DummyHal:
        pass

    payload = TeleopMappingService(_DummySettings(), _DummyHal(), LogService(emit_startup=False))._native_payload(cfg_stale)
    assert payload["gripperTeleopEnabled"] is False
    assert payload["leftGripperParticipating"] is False
    assert payload["rightGripperParticipating"] is False

    monkeypatch.setenv("APPSTATION_HAL_MODE", "test")
    monkeypatch.setenv("APPSTATION_DISABLE_CAMERA_PROBE", "1")
    app = create_app(tmp_path)
    with TestClient(app) as client:
        session = asyncio.run(confirm_mock_browser_lease(app.state.control_watchdog))
        client.headers["X-Control-Session"] = session
        assert client.post("/api/motion/safety/acknowledge").status_code == 200

        # S5-b：遥操作源为 PICO-4 时禁用 Omega.7 连接路由
        omega_rsp = client.post("/api/teleop/left/connect")
        assert omega_rsp.status_code == 409
        assert omega_rsp.json()["detail"]["code"] == "TELEOP_SOURCE_MISMATCH"

        # S4：读取机械臂位置失败时直接拒绝启动 PICO-4，绝不当作全零并回滚连接状态
        orig_motion_state = app.state.hal.motion_state

        async def broken_motion_state():
            raise RuntimeError("DDS motion read timeout")

        monkeypatch.setattr(app.state.hal, "motion_state", broken_motion_state)
        bad_start = client.post("/api/teleop/pico/connect", json={"source": "mock"})
        assert bad_start.status_code == 503
        assert "无法读取机械臂当前位置" in bad_start.json()["detail"]["message"]
        assert app.state.pico_teleop.control_active() is False
        assert app.state.settings.get_config()["teleop"]["leftConnected"] is False

        # 恢复正常 motion_state 后启动 PICO-4
        monkeypatch.setattr(app.state.hal, "motion_state", orig_motion_state)
        ok_start = client.post("/api/teleop/pico/connect", json={"source": "mock"})
        assert ok_start.status_code == 200, ok_start.text

        # S3-a：PICO-4 运行期间，策略执行、自动策略、回放反馈全部被互斥拒绝
        policy_rsp = client.post(
            "/api/policy/action",
            json={"action": [0.0] * 14, "dryRun": False, "dataContract": data_contract_metadata()},
        )
        assert policy_rsp.status_code == 409
        assert policy_rsp.json()["detail"]["code"] == "POLICY_ACTION_BLOCKED"

        auto_rsp = client.post("/api/auto/start", json={"modelId": "act"})
        assert auto_rsp.status_code == 409
        assert auto_rsp.json()["detail"]["code"] == "AUTO_CONFLICT"

        disp_rsp = client.post("/api/auto/dispatch_next")
        assert disp_rsp.status_code == 409
        assert disp_rsp.json()["detail"]["code"] == "AUTO_CONFLICT"

        with pytest.raises(RuntimeError, match="示教遥操作"):
            app.state.replay._apply_feedback(
                app.state.settings.get_config(),
                {"pulses": [0.0] * 12},
                {"running": False},
            )

        assert client.post("/api/teleop/pico/disconnect").status_code == 200

        # S3-b：自动策略运行期间，拒绝启动 PICO-4 遥操作
        assert client.post("/api/auto/start", json={"modelId": "act"}).status_code == 200
        pico_conflict = client.post("/api/teleop/pico/connect", json={"source": "mock"})
        assert pico_conflict.status_code == 409
        assert pico_conflict.json()["detail"]["code"] == "TELEOP_CONFLICT"
        assert client.post("/api/auto/stop").status_code == 200
