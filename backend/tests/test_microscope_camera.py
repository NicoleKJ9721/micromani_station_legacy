import json
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from backend.core.camera_roles import (
    MICROSCOPE_ROI_KEY,
    MICROSCOPE_ROI_SIZE,
    MICROSCOPE_SAVE_SIZE,
    MICROSCOPE_SIZE,
    STANDARD_CAMERA_KEYS,
    downscale_microscope_full,
    extract_microscope_roi,
    microscope_mode_matches,
    microscope_roi_geometry,
    recorded_camera_keys,
)
from backend.core.data_contract import data_contract_metadata
from backend.core.defaults import default_config
from backend.drivers.camera_opencv import OpenCVCameraDriver
from backend.services.dataset_recorder import (
    CAMERA_FEATURE_KEYS,
    DatasetRecorderService,
    FrameAssembler,
)
from backend.services.dataset_resume import resume_metadata_error


def test_microscope_binding_is_optional_unique_and_never_steals_a_wrist(monkeypatch):
    driver = OpenCVCameraDriver()
    config = default_config()
    devices = {
        index: {"parentId": f"USB\\{serial}", "devicePath": serial, "name": serial}
        for index, serial in enumerate(("20250606105", "wrist-a", "wrist-b", "optics"))
    }
    monkeypatch.setattr(driver, "_camera_identities_by_index", lambda: devices)
    config["cameras"].update(wristLeftIdentity="wrist-a", wristRightIdentity="wrist-b")
    assert [item["name"] for item in driver.microscope_candidates(config)] == ["optics"]
    assert tuple(driver._resolved_indices(object(), config, 30)) == STANDARD_CAMERA_KEYS
    config["cameras"].update(microscopeEnabled=True, microscopeIdentity="optics")
    assert driver._resolved_indices(object(), config, 30)["microscope"] == 3
    config["cameras"]["microscopeIdentity"] = "wrist-a"
    roles = driver._resolved_indices(object(), config, 30)
    assert roles["microscope"] == -1 and roles["wrist_left"] == 1


def test_microscope_format_and_five_stream_recording_contract(monkeypatch):
    recorder = object.__new__(DatasetRecorderService)
    recorder._native_use_videos = True
    recorder._record_fps_hz = 30
    monkeypatch.setattr(recorder, "_native_imports", lambda: (object(), np))
    config = default_config()
    config["storage"]["recordFps"] = 20
    key = CAMERA_FEATURE_KEYS["microscope"]
    roi_key = CAMERA_FEATURE_KEYS[MICROSCOPE_ROI_KEY]
    assert key not in recorder._native_features(config)
    assert roi_key not in recorder._native_features(config)
    assert "camera_microscope" not in recorder._new_sample_buffers(config)
    assert recorder._record_fps_from_config(config) == 20

    # 启用显微相机：统一 30 Hz（遵循 storage.recordFps），默认 5 路视觉特征（显微全局 1280×720 + ROI 1024×1024）。
    config["cameras"].update(microscopeEnabled=True, fps=15)
    config["storage"]["recordFps"] = 30
    features = recorder._native_features(config)
    assert features[key]["shape"] == (MICROSCOPE_SAVE_SIZE[1], MICROSCOPE_SAVE_SIZE[0], 3)
    assert features[roi_key]["shape"] == (MICROSCOPE_ROI_SIZE[1], MICROSCOPE_ROI_SIZE[0], 3)
    assert recorded_camera_keys(config) == (*STANDARD_CAMERA_KEYS, "microscope", MICROSCOPE_ROI_KEY)
    assert recorder._record_fps_from_config(config) == 30
    assert recorder._source_sample_rate_hz("camera_microscope", config) == 30
    assert recorder._source_sample_rate_hz("camera_global", config) == 15
    assert "camera_microscope" in recorder._new_sample_buffers(config)

    # 显式配置 60 fps 采流时，物理采集源率切换到 60 Hz，而统一录制 FPS 仍遵循 storage.recordFps。
    config["cameras"]["microscopeCaptureFps"] = 60
    assert recorder._source_sample_rate_hz("camera_microscope", config) == 60
    assert recorder._record_fps_from_config(config) == 30
    assert OpenCVCameraDriver()._capture_size(config, "microscope") == MICROSCOPE_SIZE

    # 30 fps 与 60 fps 模式校验
    assert microscope_mode_matches(3840, 2160, 29.97, expected_fps=30)
    assert microscope_mode_matches(3840, 2160, 30, expected_fps=30)
    assert microscope_mode_matches(3840, 2160, 59.94, expected_fps=60)
    assert microscope_mode_matches(3840, 2160, 60, expected_fps=60)
    assert not microscope_mode_matches(3840, 2160, 30, expected_fps=60)
    assert not microscope_mode_matches(3840, 2160, 0, expected_fps=30)
    assert not microscope_mode_matches(3840, 2160, None, expected_fps=30)
    assert not microscope_mode_matches(3840, 2160, 15, expected_fps=30)
    assert not microscope_mode_matches(1920, 1080, 30, expected_fps=30)
    with pytest.raises(ValueError, match="3840"):
        recorder._coerce_rgb_frame(np.zeros((480, 640, 3), np.uint8), "microscope")


def test_microscope_roi_geometry_clamping_and_synchronized_five_stream_assembly():
    config = default_config()
    config["cameras"].update(
        microscopeEnabled=True,
        microscopeRoiEnabled=True,
        microscopeRoiSize=[1024, 1024],
        microscopeRoiCenter=[100, 50],  # 故意靠近左上边界，检验自动夹紧
    )
    x0, y0, rw, rh, cx, cy = microscope_roi_geometry(config)
    assert (x0, y0, rw, rh) == (0, 0, 1024, 1024)
    assert (cx, cy) == (512, 512)

    config["cameras"]["microscopeRoiCenter"] = [3800, 2100]  # 右下边界夹紧
    x0, y0, rw, rh, cx, cy = microscope_roi_geometry(config)
    assert (x0, y0, rw, rh) == (3840 - 1024, 2160 - 1024, 1024, 1024)
    assert (cx, cy) == (3840 - 512, 2160 - 512)

    # 构造带唯一位置标记的 4K 帧，验证 FrameAssembler 从同一 4K 帧同步派生全局缩略图和 1:1 ROI。
    config["cameras"]["microscopeRoiCenter"] = [1920, 1080]
    raw_4k = np.zeros((2160, 3840, 3), dtype=np.uint8)
    raw_4k[1080, 1920] = [11, 222, 33]
    raw_4k[0:200, 0:200] = [250, 10, 20]

    roi = extract_microscope_roi(raw_4k, config)
    down = downscale_microscope_full(raw_4k, config)
    assert roi.shape == (1024, 1024, 3)
    assert down.shape == (720, 1280, 3)
    assert tuple(roi[512, 512]) == (11, 222, 33)

    # 验证 FrameAssembler 从同一同步 4K 帧同时派生全局缩小图与 1:1 局部缩放 ROI（零时间差）。
    t_s = 10.0
    fake_samples = {
        f"camera_{cam}": SimpleNamespace(ok=True, stale=False, value=np.zeros((480, 640, 3), dtype=np.uint8), message="", monotonic_s=t_s)
        for cam in STANDARD_CAMERA_KEYS
    }
    fake_samples["camera_microscope"] = SimpleNamespace(ok=True, stale=False, value=raw_4k, message="", monotonic_s=t_s)
    fake_samples["hal"] = SimpleNamespace(ok=True, stale=False, value=([0.0] * 12, [0.0] * 12), message="", monotonic_s=t_s)
    fake_samples["gripper"] = SimpleNamespace(ok=True, stale=False, value=(10.0, 10.0, False), message="", monotonic_s=t_s)
    fake_samples["force"] = SimpleNamespace(ok=True, stale=False, value=([0.0] * 6, [0.0] * 6), message="", monotonic_s=t_s)
    fake_samples["omega"] = SimpleNamespace(ok=True, stale=False, value=([0.0] * 12, 10.0, 10.0), message="", monotonic_s=t_s)
    fake_recorder = SimpleNamespace(
        telemetry=SimpleNamespace(motion_positions=[0.0] * 12, gripper_positions=[10.0, 10.0]),
        _record_fps_hz=30,
        _episode_index=0,
        _latest_motion_pulses=lambda: [0.0] * 12,
        _remember_motion_pulses=lambda _pulses: None,
        _recording_motion_positions=lambda _cfg, pos, _pulses: pos,
        _compose_observation_state=lambda pos, grp: [*pos[:6], grp[0], *pos[6:12], grp[1]],
        _record_force_enabled=lambda _cfg: False,
        _aligned_sample=lambda source, _target: fake_samples[source],
        _real_hardware_mode=lambda _cfg: True,
        _camera_placeholder_value=lambda _fk: None,
        _latest_action_vector=lambda obs, _cfg, _t: list(obs),
        _using_real_hal_native_teleop=lambda _cfg: False,
        _gripper_raw_collector=lambda: SimpleNamespace(
            current_feature=lambda *_args, **_kwargs: ([0.0, 0.0], [0.0, 0.0])
        ),
    )
    assembler = FrameAssembler(fake_recorder)
    assembled = assembler.assemble(config, t_s, 0)
    images = assembled["images"]
    assert set(images.keys()) == {
        CAMERA_FEATURE_KEYS["global"],
        CAMERA_FEATURE_KEYS["wrist_left"],
        CAMERA_FEATURE_KEYS["wrist_right"],
        CAMERA_FEATURE_KEYS["microscope"],
        CAMERA_FEATURE_KEYS[MICROSCOPE_ROI_KEY],
    }
    assert images[CAMERA_FEATURE_KEYS["microscope"]].shape == (720, 1280, 3)
    assert images[CAMERA_FEATURE_KEYS[MICROSCOPE_ROI_KEY]].shape == (1024, 1024, 3)
    assert tuple(images[CAMERA_FEATURE_KEYS[MICROSCOPE_ROI_KEY]][512, 512]) == (11, 222, 33)


def test_microscope_record_payload_and_video_review(tmp_path, monkeypatch):
    recorder = object.__new__(DatasetRecorderService)
    recorder._task = "显微测试"
    monkeypatch.setattr(recorder, "_native_imports", lambda: (object(), np))
    config = {"cameras": {"microscopeEnabled": True, "microscopeRoiEnabled": True}}
    recorder._recording_config_snapshot = config
    rgb = np.zeros((2160, 3840, 3), np.uint8)
    rgb[:, :, 0] = 220
    recorder.hardware = SimpleNamespace(cameras=SimpleNamespace(
        snapshot_frame_with_timestamp=lambda *_: SimpleNamespace(frame=rgb, monotonic_s=42.5)))
    frame, timestamp = recorder._camera_recording_frame_with_time(config, "microscope")
    assert timestamp == 42.5 and frame.shape == (2160, 3840, 3)

    key = CAMERA_FEATURE_KEYS["microscope"]
    roi_key = CAMERA_FEATURE_KEYS[MICROSCOPE_ROI_KEY]
    down_frame = downscale_microscope_full(frame, config)
    roi_frame = extract_microscope_roi(frame, config)
    images = {CAMERA_FEATURE_KEYS[camera]: np.zeros((480, 640, 3), np.uint8) for camera in STANDARD_CAMERA_KEYS}
    images[key] = down_frame
    images[roi_key] = roi_frame
    payload = recorder._native_frame_payload({
        "observation.state": [0] * 14, "action": [0] * 14, "observation.pulses": [0] * 12,
        "observation.force_left": [0] * 6, "observation.force_right": [0] * 6, "images": images,
    })
    assert set(images).issubset(payload)
    assert payload[key].shape == (720, 1280, 3)
    assert payload[roi_key].shape == (1024, 1024, 3)

    for feature_key, save_size, _cam_name in (
        (key, MICROSCOPE_SAVE_SIZE, "microscope"),
        (roi_key, MICROSCOPE_ROI_SIZE, MICROSCOPE_ROI_KEY),
    ):
        path = tmp_path / "videos" / feature_key / "chunk-000" / "file-000.mp4"
        path.parent.mkdir(parents=True)
        writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 30, save_size)
        assert writer.isOpened()
        try:
            for _ in range(3):
                writer.write(cv2.cvtColor(payload[feature_key], cv2.COLOR_RGB2BGR))
        finally:
            writer.release()

    (tmp_path / "meta").mkdir()
    (tmp_path / "meta" / "info.json").write_text(
        json.dumps(
            {
                "features": {
                    key: {"dtype": "video", "shape": [720, 1280, 3]},
                    roi_key: {"dtype": "video", "shape": [1024, 1024, 3]},
                }
            }
        )
    )
    summary = recorder._camera_resolution_summary(tmp_path)
    assert summary["microscope"]["saved"] == "1280x720"
    assert summary[MICROSCOPE_ROI_KEY]["saved"] == "1024x1024"

    for feature_key, cam_name, expected_shape in (
        (key, "microscope", (720, 1280, 3)),
        (roi_key, MICROSCOPE_ROI_KEY, (1024, 1024, 3)),
    ):
        prefix = f"videos/{feature_key}"
        row = {
            prefix + "/chunk_index": 0,
            prefix + "/file_index": 0,
            prefix + "/from_timestamp": 0,
            prefix + "/to_timestamp": 3 / 30,
        }
        jpeg = recorder._native_video_row_to_jpeg(tmp_path, {"fps": 30}, cam_name, 2, row)
        bgr = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        assert bgr.shape == expected_shape and int(bgr[100, 100, 2]) > 200


def test_microscope_stream_roi_width_and_tuning_over_http(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from backend.app import create_app

    monkeypatch.setenv("APPSTATION_HAL_MODE", "test")
    monkeypatch.setenv("APPSTATION_DISABLE_CAMERA_PROBE", "1")
    app = create_app(tmp_path)
    client = TestClient(app)
    base = "/api/cameras/microscope"
    roi_base = f"/api/cameras/{MICROSCOPE_ROI_KEY}"
    assert client.get(f"{base}/stream").status_code == 409
    assert client.get(f"{base}/snapshot").status_code == 409
    assert client.get(f"{roi_base}/snapshot").status_code == 409
    assert client.get(f"{roi_base}/stream").status_code == 409
    assert client.post(f"{base}/tuning/apply").status_code == 409

    config = client.get("/api/settings").json()
    config["cameras"].update(
        microscopeEnabled=True,
        microscopeIdentity="fixture-4k30",
        microscopeRoiEnabled=True,
    )
    assert client.put("/api/settings", json=config).status_code == 200
    ok, encoded = cv2.imencode(".jpg", np.zeros((720, 1280, 3), np.uint8))
    assert ok
    jpeg = encoded.tobytes()
    driver = app.state.hardware.cameras

    seen_calls: list[tuple[str, int | None]] = []

    def snapshot(config, camera, **kwargs):
        assert camera in ("microscope", MICROSCOPE_ROI_KEY) and config["cameras"]["microscopeEnabled"]
        seen_calls.append((camera, kwargs.get("width")))
        return jpeg

    def last_frame(config, camera, sequence, timeout, **kwargs):
        assert sequence == -1
        frame = snapshot(config, camera, **kwargs)
        config["cameras"]["microscopeEnabled"] = False
        app.state.settings.save_config(config, emit_log=False)
        return 1, frame

    monkeypatch.setattr(driver, "snapshot", snapshot)
    monkeypatch.setattr(driver, "wait_for_frame", last_frame)
    monkeypatch.setattr(
        driver,
        "apply_tuning",
        lambda cfg, cam: {"camera": cam, "profile": cfg["cameras"]["tuning"][cam]},
    )

    still = client.get(f"{base}/snapshot")
    assert still.headers["content-type"] == "image/jpeg" and still.content == jpeg

    roi_still = client.get(f"{roi_base}/snapshot?w=512")
    assert roi_still.status_code == 200 and roi_still.content == jpeg
    assert ("microscope_roi", 512) in seen_calls

    tuned = client.post(f"{base}/tuning/apply")
    assert tuned.status_code == 200 and tuned.json()["data"]["camera"] == "microscope"

    response = client.get(f"{base}/stream")
    assert response.headers["content-type"] == "multipart/x-mixed-replace; boundary=frame"
    assert response.content.startswith(b"--frame")
    assert f"Content-Length: {len(jpeg)}".encode("ascii") in response.content
    assert jpeg in response.content


def test_opencv_driver_derived_preview_and_probe_cache_invalidation(monkeypatch):
    driver = OpenCVCameraDriver()
    config = default_config()
    config["cameras"].update(
        microscopeEnabled=True,
        microscopeIdentity="optics",
        microscopeRoiEnabled=True,
        microscopeRoiCenter=[1920, 1080],
        microscopeRoiSize=[1024, 1024],
    )
    raw_4k = np.zeros((2160, 3840, 3), dtype=np.uint8)
    raw_4k[1080, 1920] = [10, 200, 30]
    driver._latest_frames[3] = raw_4k
    driver._raw_sequences[3] = 5

    roi_jpeg = driver._encode_derived_preview(cv2, config, MICROSCOPE_ROI_KEY, 3, width=512)
    assert roi_jpeg is not None
    decoded_roi = cv2.imdecode(np.frombuffer(roi_jpeg, np.uint8), cv2.IMREAD_COLOR)
    assert decoded_roi.shape == (512, 512, 3)

    full_jpeg = driver._encode_derived_preview(cv2, config, "microscope", 3, width=960)
    assert full_jpeg is not None
    decoded_full = cv2.imdecode(np.frombuffer(full_jpeg, np.uint8), cv2.IMREAD_COLOR)
    assert decoded_full.shape == (540, 960, 3)

    # 同一 raw_seq 命中缓存，变更 ROI 中心后重新编码
    assert driver._encode_derived_preview(cv2, config, MICROSCOPE_ROI_KEY, 3, width=512) == roi_jpeg
    config["cameras"]["microscopeRoiCenter"] = [600, 600]
    roi_moved = driver._encode_derived_preview(cv2, config, MICROSCOPE_ROI_KEY, 3, width=512)
    assert roi_moved is not None and roi_moved != roi_jpeg

    # probe() 缓存应响应 microscopeCaptureFps / microscopeIdentity 变化而重新探测
    probe_calls = 0

    def fake_resolved(_cv2, _cfg, _fps):
        nonlocal probe_calls
        probe_calls += 1
        return {cam: -1 for cam in (*STANDARD_CAMERA_KEYS, "microscope")}

    monkeypatch.setattr(driver, "_resolved_indices", fake_resolved)
    driver.probe(config)
    assert probe_calls == 1
    driver.probe(config)
    assert probe_calls == 1  # 5 秒内同配置命中缓存
    config["cameras"]["microscopeCaptureFps"] = 60
    driver.probe(config)
    assert probe_calls == 2  # 显微采集帧率变更立即失效缓存


def test_dataset_resume_checks_microscope_roi_geometry():
    base_cfg = default_config()
    base_cfg["cameras"].update(
        microscopeEnabled=True,
        microscopeIdentity="optics",
        wristLeftIdentity="wrist-l",
        wristRightIdentity="wrist-r",
        microscopeRoiEnabled=True,
        microscopeRoiCenter=[1920, 1080],
        microscopeRoiSize=[1024, 1024],
    )
    features = {
        CAMERA_FEATURE_KEYS["global"]: {"dtype": "video", "shape": [480, 640, 3], "names": ["height", "width", "channels"]},
        CAMERA_FEATURE_KEYS["wrist_left"]: {"dtype": "video", "shape": [480, 640, 3], "names": ["height", "width", "channels"]},
        CAMERA_FEATURE_KEYS["wrist_right"]: {"dtype": "video", "shape": [480, 640, 3], "names": ["height", "width", "channels"]},
        CAMERA_FEATURE_KEYS["microscope"]: {"dtype": "video", "shape": [720, 1280, 3], "names": ["height", "width", "channels"]},
        CAMERA_FEATURE_KEYS[MICROSCOPE_ROI_KEY]: {"dtype": "video", "shape": [1024, 1024, 3], "names": ["height", "width", "channels"]},
    }
    resolutions = {
        "global": {"capture": "640x480", "saved": "640x480"},
        "wrist_left": {"capture": "640x480", "saved": "640x480"},
        "wrist_right": {"capture": "640x480", "saved": "640x480"},
        "microscope": {"capture": "3840x2160", "saved": "1280x720"},
        "microscope_roi": {
            "capture": "3840x2160",
            "saved": "1024x1024",
            "roiCenterPx": [1920, 1080],
            "roiSizePx": [1024, 1024],
        },
    }
    kinematics = {
        "axisOrder": ["X", "Y", "Z", "Roll", "Pitch", "Yaw"],
        "axisUnitSpec": ["mm", "mm", "mm", "deg", "deg", "deg"],
        "leftSignedPulsePerUnit": [1000.0] * 6,
        "rightSignedPulsePerUnit": [1000.0] * 6,
    }
    origin = {"valid": True, "leftValid": True, "rightValid": True, "leftPulse": [0.0] * 6, "rightPulse": [0.0] * 6}
    contract = data_contract_metadata()
    info = {
        "dataContract": contract,
        "fps": 30,
        "total_frames": 30,
        "total_episodes": 1,
        "features": features,
    }
    saved = {
        "dataContract": contract,
        "participation": None,
        "sessionOrigin": origin,
        "hardware": {
            "cameras": dict(base_cfg["cameras"]),
            "cameraResolutions": resolutions,
            "motion": {"kinematics": kinematics},
            "gripper": {"driver": "pgea", "strokeMm": 10.0},
        },
    }
    # 相同几何允许续录
    assert resume_metadata_error(
        info,
        saved,
        fps=30,
        origin=origin,
        selected=None,
        cameras=base_cfg["cameras"],
        resolutions=resolutions,
        features=features,
        motion={"kinematics": kinematics},
        gripper={"driver": "pgea", "strokeMm": 10.0},
    ) == ""

    # ROI 中心偏移应拒绝续录
    shifted = json.loads(json.dumps(resolutions))
    shifted["microscope_roi"]["roiCenterPx"] = [1500, 1080]
    err = resume_metadata_error(
        info,
        saved,
        fps=30,
        origin=origin,
        selected=None,
        cameras=base_cfg["cameras"],
        resolutions=shifted,
        features=features,
        motion={"kinematics": kinematics},
        gripper={"driver": "pgea", "strokeMm": 10.0},
    )
    assert "ROI" in err and "roiCenterPx" in err


def test_microscope_mock_placeholder_shapes_and_drop_capture_cache_eviction(monkeypatch):
    from backend.drivers.camera_opencv import OpenCVCameraDriver
    from backend.services.dataset_recorder import FrameAssembler

    # 1. 非实机模式下 microscope 采样返回 None，FrameAssembler 应生成独立 1280x720 与 1024x1024 占位帧
    config = {
        "cameras": {
            "microscopeEnabled": True,
            "microscopeRoiEnabled": True,
            "microscopeRoiCenter": [1920, 1080],
            "microscopeRoiSize": [1024, 1024],
        },
        "storage": {"recordForce": False},
    }
    recorder = object.__new__(DatasetRecorderService)
    monkeypatch.setattr(recorder, "_real_hardware_mode", lambda _cfg: False)
    monkeypatch.setattr(recorder, "_camera_placeholder_value", lambda _fk: np.zeros((720, 1280, 3), dtype=np.uint8))
    sampled = recorder._sample_camera_source_sync(config, "microscope", 200.0)
    assert sampled.ok is True and sampled.value is None

    t_s = 200.0
    fake_samples = {
        f"camera_{cam}": SimpleNamespace(ok=True, stale=False, value=np.zeros((480, 640, 3), dtype=np.uint8), message="", monotonic_s=t_s)
        for cam in STANDARD_CAMERA_KEYS
    }
    fake_samples["camera_microscope"] = SimpleNamespace(ok=True, stale=False, value=None, message="", monotonic_s=t_s)
    fake_samples["hal"] = SimpleNamespace(ok=True, stale=False, value=([0.0] * 12, [0.0] * 12), message="", monotonic_s=t_s)
    fake_samples["gripper"] = SimpleNamespace(ok=True, stale=False, value=(10.0, 10.0, False), message="", monotonic_s=t_s)
    fake_samples["force"] = SimpleNamespace(ok=True, stale=False, value=([0.0] * 6, [0.0] * 6), message="", monotonic_s=t_s)
    fake_samples["omega"] = SimpleNamespace(ok=True, stale=False, value=([0.0] * 12, 10.0, 10.0), message="", monotonic_s=t_s)
    fake_recorder = SimpleNamespace(
        telemetry=SimpleNamespace(motion_positions=[0.0] * 12, gripper_positions=[10.0, 10.0]),
        _record_fps_hz=30,
        _episode_index=0,
        _latest_motion_pulses=lambda: [0.0] * 12,
        _remember_motion_pulses=lambda _pulses: None,
        _recording_motion_positions=lambda _cfg, pos, _pulses: pos,
        _compose_observation_state=lambda pos, grp: [*pos[:6], grp[0], *pos[6:12], grp[1]],
        _record_force_enabled=lambda _cfg: False,
        _aligned_sample=lambda source, _target: fake_samples[source],
        _real_hardware_mode=lambda _cfg: False,
        _camera_placeholder_value=lambda fk: np.zeros(
            (1024, 1024, 3) if fk == CAMERA_FEATURE_KEYS[MICROSCOPE_ROI_KEY]
            else (720, 1280, 3) if fk == CAMERA_FEATURE_KEYS["microscope"]
            else (480, 640, 3),
            dtype=np.uint8,
        ),
        _latest_action_vector=lambda obs, _cfg, _t: list(obs),
        _using_real_hal_native_teleop=lambda _cfg: False,
        _gripper_raw_collector=lambda: SimpleNamespace(
            current_feature=lambda *_args, **_kwargs: ([0.0, 0.0], [0.0, 0.0])
        ),
    )
    assembled = FrameAssembler(fake_recorder).assemble(config, t_s, 0)
    assert assembled["images"][CAMERA_FEATURE_KEYS["microscope"]].shape == (720, 1280, 3)
    assert assembled["images"][CAMERA_FEATURE_KEYS[MICROSCOPE_ROI_KEY]].shape == (1024, 1024, 3)

    # 2. _drop_capture 必须同步清理 _raw_sequences 与 _resized_previews，防止重连返回旧帧
    driver = OpenCVCameraDriver()
    driver._captures[3] = SimpleNamespace(release=lambda: None)
    driver._capture_roles[3] = "microscope"
    driver._raw_sequences[3] = 77
    driver._resized_previews[("microscope", 960)] = (77, b"stale-full")
    driver._resized_previews[(MICROSCOPE_ROI_KEY, 512)] = (77, b"stale-roi")
    driver._resized_previews[("global", 640)] = (5, b"keep-global")

    assert driver._drop_capture(3) is True
    assert 3 not in driver._raw_sequences
    assert ("microscope", 960) not in driver._resized_previews
    assert (MICROSCOPE_ROI_KEY, 512) not in driver._resized_previews
    assert ("global", 640) in driver._resized_previews
