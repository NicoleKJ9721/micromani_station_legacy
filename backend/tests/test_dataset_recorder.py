# 阅读导航 07｜测试与验证
# 职责：回归验证：按时间戳组帧、脉冲缓存、原点快照、episode 写入及录制回滚。
# 先看：hal_motion_fixture → omega_state_fixture → source_sample_fixture → force_source_fixture。
# 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。

from __future__ import annotations

import asyncio
import contextlib
import json
import queue
import time
from concurrent.futures import Future
from pathlib import Path
from threading import Event, Lock, Thread
from types import SimpleNamespace

import pytest

from backend.core.defaults import default_config
from backend.core.data_contract import data_contract_metadata
from backend.core.motion_safety import MotionSafetyGate
from backend.services import dataset_recorder as dataset_recorder_module
from backend.services.dataset_recorder import (
    DatasetRecorderService,
    DatasetSaveError,
    FrameAssembler,
    FrameAssemblyJob,
    LeRobotWriterThread,
    TimedRingBuffer,
    TimedSample,
    WriterCommand,
)


def hal_motion_fixture(timestamp_ms: int = 1234) -> dict[str, object]:
    return {
        "timestamp_ms": timestamp_ms,
        "dds_stamp_monotonic_ms": timestamp_ms,
        "monotonicMs": timestamp_ms,
        "estop_active": False,
        "positions": [0.0] * 12,
        "pulses": [0.0] * 12,
        "enabled": [True] * 12,
    }


def omega_state_fixture(timestamp_ms: int = 1234) -> dict[str, object]:
    return {
        "timestamp_ms": timestamp_ms,
        "dds_stamp_monotonic_ms": timestamp_ms,
        "monotonicMs": timestamp_ms,
        "hands": [
            {"side": "left", "connected": True, "openId": 0, "lastReadOk": True},
            {"side": "right", "connected": False, "openId": 1, "lastReadOk": False},
        ],
    }


def source_sample_fixture(source: str, timestamp_s: float = 1.0) -> dict[str, object]:
    return {
        "source": source,
        "monotonic_s": timestamp_s,
        "ok": True,
        "message": "",
        "timeout": False,
        "stale": False,
        "cacheUsed": False,
    }


def force_source_fixture(timestamp_s: float = 1.0) -> dict[str, object]:
    return {
        **source_sample_fixture("force", timestamp_s),
        "left": [0.0] * 6,
        "right": [0.0] * 6,
        "leftWindow": [[0.0] * 6],
        "rightWindow": [[0.0] * 6],
    }


def camera_source_fixture(timestamp_s: float = 1.0) -> dict[str, object]:
    return {
        **source_sample_fixture("camera", timestamp_s),
        "cacheUsedByCamera": {"global": False, "wrist_left": False, "wrist_right": False},
    }


def test_dataset_recorder_declares_and_writes_motion_pulses() -> None:
    source = (Path(__file__).resolve().parents[1] / "services" / "dataset_recorder.py").read_text(encoding="utf-8")

    assert "PULSE_FEATURE_NAMES" in source
    assert '"observation.pulses": recording_motion_pulses' in source
    assert '"observation.pulses": self._np_float32(frame["observation.pulses"])' in source
    assert '"observation.pulses": {"dtype": "float32", "shape": (12,)' in source


def test_dataset_recorder_hal_fallback_reuses_last_valid_motion_pulses() -> None:
    recorder = object.__new__(DatasetRecorderService)
    recorder.telemetry = SimpleNamespace(motion_positions=[100.0] * 12)
    recorder._last_motion_pulses = [float(value) for value in range(1, 13)]

    sample = recorder._fallback_sample("hal", 12.0, "hal missing")

    assert sample.value == {
        "positions": [100.0] * 12,
        "pulses": [float(value) for value in range(1, 13)],
    }


def test_frame_assembler_uses_cached_motion_pulses_when_hal_sample_lacks_pulses() -> None:
    recorder = object.__new__(DatasetRecorderService)
    recorder.telemetry = SimpleNamespace(
        motion_positions=[0.0] * 12,
        force_left=[0.0] * 6,
        force_right=[0.0] * 6,
        gripper_positions=[1.0, 2.0],
    )
    recorder._last_motion_pulses = [float(value) for value in range(10, 22)]
    recorder._record_fps_hz = 30
    recorder._episode_index = 0
    recorder._force_values_from_sample = lambda _sample: None
    recorder._recording_motion_positions = lambda _config, positions, _pulses: list(positions)
    recorder._compose_observation_state = lambda positions, grippers: list(positions) + list(grippers)
    recorder._camera_placeholder_value = lambda _feature_key: None
    recorder._latest_action_vector = lambda observation_state, _config, _target: list(observation_state)

    def aligned_sample(source: str, target_s: float) -> TimedSample:
        if source == "hal":
            return TimedSample(source, target_s, {"positions": [5.0] * 12})
        if source == "gripper":
            return TimedSample(source, target_s, [1.0, 2.0])
        return TimedSample(source, target_s, None)

    recorder._aligned_sample = aligned_sample

    frame = FrameAssembler(recorder).assemble(default_config(), 1.0, 0)

    assert frame["observation.pulses"] == [
        *[float(value) for value in range(16, 22)],
        *[float(value) for value in range(10, 16)],
    ]


def test_dataset_recorder_persists_episode_origin_and_config_snapshot() -> None:
    source = (Path(__file__).resolve().parents[1] / "services" / "dataset_recorder.py").read_text(encoding="utf-8")

    assert '"motionOrigin": self._episode_motion_origin_snapshot(config_snapshot)' in source
    assert '"motionCalibration": self._motion_calibration_snapshot(config_snapshot)' in source
    assert '"configHash": stable_config_hash(config_snapshot)' in source
    assert '"positionSource": motion.get("positionSource", "")' in source


def test_dataset_recorder_motion_calibration_snapshot_records_current_pulse_equivalents() -> None:
    recorder = object.__new__(DatasetRecorderService)
    config = default_config()

    snapshot = recorder._motion_calibration_snapshot(config)
    kinematics = snapshot["kinematics"]

    assert kinematics["axisOrder"] == ["x", "y", "z", "roll", "pitch", "yaw"]
    assert kinematics["axisUnitSpec"] == ["mm", "mm", "mm", "deg", "deg", "deg"]
    assert kinematics["leftPulsePerUnit"] == [5000.0, 5000.0, 10000.0, 1666.666667, 2500.0, 3333.333]
    assert kinematics["rightPulsePerUnit"] == [5000.0, 10000.0, 5000.0, 1666.666667, 2500.0, 3333.3333]
    assert kinematics["leftSignedPulsePerUnit"] == [-5000.0, 5000.0, -10000.0, 1666.666667, -2500.0, -3333.333]
    assert kinematics["rightSignedPulsePerUnit"] == [-5000.0, -10000.0, -5000.0, 1666.666667, 2500.0, 3333.3333]
    assert snapshot["teleop"]["leftImpulseCoeff"] == [-5000000.0, -5000000.0, -10000000.0, 1667.0, 2500.0, -333.3333]
    assert snapshot["teleop"]["rightImpulseCoeff"] == [-5000000.0, 10000000.0, -5000000.0, 1667.0, -2500.0, 3333.333]
    assert snapshot["stateUnitSpec"] == ["um", "um", "um", "mdeg", "mdeg", "mdeg"]
    assert isinstance(snapshot["configHash"], str)


def test_dataset_recorder_appstation_info_writes_motion_calibration(tmp_path: Path) -> None:
    recorder = object.__new__(DatasetRecorderService)
    recorder._dataset_name = "unit"
    recorder._native_use_videos = True
    recorder._record_fps_hz = 30
    recorder._force_sample_hz = 200.0
    dataset_dir = tmp_path / "dataset"
    config = default_config()
    (dataset_dir / "meta").mkdir(parents=True)
    (dataset_dir / "meta" / "info.json").write_text('{"fps":30}', encoding="utf-8")

    recorder._write_appstation_info(dataset_dir, config)

    payload = json.loads((dataset_dir / "meta" / "appstation_info.json").read_text(encoding="utf-8"))
    motion = payload["hardware"]["motion"]
    assert payload["dataContract"] == data_contract_metadata()
    native_info = json.loads((dataset_dir / "meta" / "info.json").read_text(encoding="utf-8"))
    assert native_info["dataContract"] == data_contract_metadata()
    assert native_info["fps"] == 30
    assert motion["kinematics"]["rightSignedPulsePerUnit"][5] == 3333.3333
    assert motion["teleop"]["rightImpulseCoeff"][5] == 3333.333


@pytest.mark.parametrize("record_force", [False, True])
def test_dataset_recorder_appstation_info_marks_record_force_and_gripper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record_force: bool
) -> None:
    monkeypatch.setenv("APPSTATION_HAL_MODE", "real")
    recorder = object.__new__(DatasetRecorderService)
    recorder._dataset_name = "unit"
    recorder._native_use_videos = True
    recorder._record_fps_hz = 30
    recorder._force_sample_hz = 200.0
    dataset_dir = tmp_path / "dataset"
    config = default_config()
    config["storage"]["recordForce"] = record_force

    recorder._write_appstation_info(dataset_dir, config)

    payload = json.loads((dataset_dir / "meta" / "appstation_info.json").read_text(encoding="utf-8"))
    recording = payload["recording"]
    assert recording["recordForce"] is record_force
    assert recording["forceFields"] == ("measured" if record_force else "zero_filled_record_force_disabled")
    assert recording["forceSampleHz"] == (200.0 if record_force else 0.0)
    gripper = payload["hardware"]["gripper"]
    assert gripper["driver"] == "pgea"
    assert gripper["model"] == "PGEA-2-10-O-S"
    assert gripper["strokeMm"] == 10.0
    assert gripper["hardwareSides"]["left"] == {"port": "COM8", "slaveId": 1, "enabled": False}
    assert gripper["hardwareSides"]["right"] == {"port": "COM9", "slaveId": 1, "enabled": False}
    assert gripper["gripTorqueRaw"] == 1
    assert gripper["gripperWorkerTransport"] == "pgea_serial"
    assert gripper["gripperSampleIntervalMs"] == pytest.approx(33.333)


def test_dataset_recorder_appstation_info_writes_session_origin(tmp_path: Path) -> None:
    recorder = object.__new__(DatasetRecorderService)
    recorder._dataset_name = "unit"
    recorder._native_use_videos = True
    recorder._record_fps_hz = 30
    recorder._force_sample_hz = 200.0
    dataset_dir = tmp_path / "dataset"
    config = default_config()
    config["motion"]["origin"]["leftPulse"] = [10.0, 20.0, 30.0, 40.0, 50.0, 60.0]
    config["motion"]["origin"]["rightPulse"] = [70.0, 80.0, 90.0, 100.0, 110.0, 120.0]

    recorder._write_appstation_info(dataset_dir, config)

    payload = json.loads((dataset_dir / "meta" / "appstation_info.json").read_text(encoding="utf-8"))
    assert payload["sessionOrigin"]["leftPulse"] == [10.0, 20.0, 30.0, 40.0, 50.0, 60.0]
    assert payload["sessionOrigin"]["rightPulse"] == [70.0, 80.0, 90.0, 100.0, 110.0, 120.0]


def test_native_placeholder_episode_samples_keep_preview_rows() -> None:
    recorder = object.__new__(DatasetRecorderService)

    samples = recorder._native_placeholder_episode_samples(
        "unit_dataset",
        {"id": "episode_000000", "frames": 3},
        max_samples=300,
    )

    assert [sample["frame"] for sample in samples] == [0, 1, 2]
    assert samples[0]["leftJoints"] == [0.0] * 6
    assert samples[0]["images"]["global"].endswith("episode_id=episode_000000&camera=global&frame=0")


def test_dataset_recorder_episode_origin_uses_recording_config_snapshot(tmp_path: Path) -> None:
    recorder = object.__new__(DatasetRecorderService)
    dataset_dir = tmp_path / "dataset"
    (dataset_dir / "meta").mkdir(parents=True)
    (dataset_dir / "meta" / "info.json").write_text('{"format":"lerobot-v3-native"}', encoding="utf-8")
    session_config = default_config()
    session_config["motion"]["origin"]["leftPulse"] = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
    session_config["motion"]["origin"]["rightPulse"] = [7.0, 8.0, 9.0, 10.0, 11.0, 12.0]
    current_config = default_config()
    current_config["motion"]["origin"]["leftPulse"] = [101.0, 102.0, 103.0, 104.0, 105.0, 106.0]
    current_config["motion"]["origin"]["rightPulse"] = [107.0, 108.0, 109.0, 110.0, 111.0, 112.0]
    recorder.settings = SimpleNamespace(get_config=lambda: current_config)
    recorder._recording_config_snapshot = session_config
    recorder._dataset_dir = dataset_dir
    recorder._dataset_name = "unit"
    recorder._task = "task"
    recorder._episode_index = 0
    recorder._episode_frames = 1
    recorder._episode_started_at = time.monotonic()
    recorder._native_dataset_from_index = 0
    recorder._record_fps_hz = 30
    recorder._force_sample_hz = 200.0
    recorder._native_use_videos = False
    recorder._episode_late_frames = 0
    recorder._camera_drops = {"global": 0, "wrist_left": 0, "wrist_right": 0}
    recorder._drop_counts = {}
    recorder._stale_counts = {}
    recorder._cache_counts = {}
    recorder._source_warnings = []
    recorder._tick_skews_ms = []
    recorder._source_skews_ms = {}
    recorder._max_force_left = 0.0
    recorder._max_force_right = 0.0
    recorder._native_writer_active = lambda: True

    recorder._participation = {"version": "appstation.participation.v1", "arms": ["left"], "grippers": []}
    episode = recorder._finalize_episode_locked(status="review", deleted=False)
    saved = recorder._read_episodes(dataset_dir)[0]
    assert saved["participation"] == recorder._participation
    assert saved["actionMask"] == [True] * 6 + [False] * 8
    assert saved["observationMask"] == saved["actionMask"]

    assert episode["motionOrigin"]["leftPulse"] == [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
    assert episode["motionOrigin"]["rightPulse"] == [7.0, 8.0, 9.0, 10.0, 11.0, 12.0]
    app_info = json.loads((dataset_dir / "meta" / "appstation_info.json").read_text(encoding="utf-8"))
    assert app_info["sessionOrigin"]["leftPulse"] == [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]


def test_dataset_recorder_declares_v3_state_and_action_shapes() -> None:
    source = (Path(__file__).resolve().parents[1] / "services" / "dataset_recorder.py").read_text(encoding="utf-8")

    assert '"observation.state": {"dtype": "float32", "shape": (14,)' in source
    assert '"action": {"dtype": "float32", "shape": (14,)' in source
    assert '"observation.gripper": {"dtype": "float32"' not in source


def test_dataset_recorder_native_features_follow_v3_contract() -> None:
    recorder = object.__new__(DatasetRecorderService)
    recorder._native_use_videos = True

    features = recorder._native_features({})

    assert features["observation.state"]["shape"] == (14,)
    assert features["action"]["shape"] == (14,)
    assert features["action"]["names"] == features["observation.state"]["names"]
    assert features["observation.images.global"]["dtype"] == "video"
    assert features["observation.images.global"]["shape"] == (480, 640, 3)
    assert "observation.gripper" not in features


def test_dataset_recorder_requires_streaming_video_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = object.__new__(DatasetRecorderService)
    monkeypatch.setenv("APPSTATION_LEROBOT_USE_VIDEOS", "0")
    monkeypatch.setenv("APPSTATION_LEROBOT_VCODEC", "h264")
    monkeypatch.setenv("APPSTATION_LEROBOT_ENCODER_QUEUE_MAXSIZE", "90")
    monkeypatch.setenv("APPSTATION_LEROBOT_ENCODER_THREADS", "2")

    assert recorder._native_use_videos_requested() is True
    assert recorder._native_writer_kwargs() == {
        "batch_encoding_size": 1,
        "vcodec": "h264",
        "streaming_encoding": True,
        "encoder_queue_maxsize": 90,
        "encoder_threads": 2,
    }


def test_dataset_recorder_saves_episode_with_parallel_encoding() -> None:
    source = (Path(__file__).resolve().parents[1] / "services" / "dataset_recorder.py").read_text(encoding="utf-8")

    assert "save_episode(parallel_encoding=True)" in source


@pytest.mark.parametrize("setting", [None, "", "invalid"])
def test_video_encoder_defaults_to_bounded_threads(monkeypatch, setting) -> None:
    if setting is None:
        monkeypatch.delenv("APPSTATION_LEROBOT_ENCODER_THREADS", raising=False)
    else:
        monkeypatch.setenv("APPSTATION_LEROBOT_ENCODER_THREADS", setting)
    recorder = object.__new__(DatasetRecorderService)
    assert recorder._native_writer_kwargs()["encoder_threads"] == 2


def test_writer_rejects_encoder_drop_error_and_does_not_save() -> None:
    saved = []
    written = []

    def add_frame(_frame):
        raise RuntimeError("video encoder dropped frames: {'observation.images.global': 1}")

    dataset = SimpleNamespace(
        add_frame=add_frame,
        save_episode=lambda **_kwargs: saved.append(True),
    )
    recorder = SimpleNamespace(
        _episode_index=0,
        _native_frame_payload=lambda frame: frame,
        _mark_frame_written=written.append,
        logs=SimpleNamespace(error=lambda *_args: None),
    )
    work_queue = queue.Queue()
    writer = LeRobotWriterThread(recorder, work_queue)
    writer._dataset = dataset
    work_queue.put(dataset_recorder_module.PendingFrame(0, 0, 0.0, {"episode_index": 0}))
    future = writer.submit("save_episode")
    work_queue.put(None)
    writer.start()
    writer.join(2)
    assert not writer.is_alive()
    with pytest.raises(RuntimeError, match="encoder dropped.*global"):
        future.result()
    assert written == []
    assert saved == []
    dataset.clear_episode_buffer = lambda: None
    cleared = Future()
    writer._handle_command(WriterCommand("clear_episode", cleared))
    assert cleared.result() is None
    dataset.add_frame = lambda _frame: None
    writer._write_frame({"episode_index": 0})
    assert len(written) == 1
    saved_future = Future()
    writer._handle_command(WriterCommand("save_episode", saved_future))
    assert saved_future.result() == 0
    assert saved == [True]


def test_lerobot_writer_keeps_dataset_open_after_saved_episode() -> None:
    class FakeDataset:
        def __init__(self) -> None:
            self.meta = SimpleNamespace(total_frames=3)
            self.save_calls = 0
            self.finalize_calls = 0

        def save_episode(self, *, parallel_encoding: bool) -> None:
            assert parallel_encoding is True
            self.save_calls += 1

        def finalize(self) -> None:
            self.finalize_calls += 1

    fake_dataset = FakeDataset()
    recorder = SimpleNamespace(
        _episode_index=0,
        _resume_native_dataset_locked=lambda: pytest.fail("save_episode should not resume the dataset"),
        logs=SimpleNamespace(error=lambda *_args: None),
    )
    writer = LeRobotWriterThread(recorder, queue.SimpleQueue())  # type: ignore[arg-type]
    writer._dataset = fake_dataset
    future: Future[object] = Future()

    writer._handle_command(WriterCommand("save_episode", future))

    assert future.result() == 3
    assert fake_dataset.save_calls == 1
    assert fake_dataset.finalize_calls == 0
    assert writer._dataset is fake_dataset


def test_native_writer_command_submit_does_not_block_when_queue_is_full() -> None:
    recorder = SimpleNamespace(logs=SimpleNamespace(error=lambda *_args: None))
    work_queue = queue.Queue(maxsize=1)
    work_queue.put(None)
    writer = LeRobotWriterThread(recorder, work_queue)  # type: ignore[arg-type]
    result: dict[str, object] = {}

    def submit_command() -> None:
        try:
            result["future"] = writer.submit("save_episode")
        except BaseException as exc:  # noqa: BLE001
            result["error"] = exc

    thread = Thread(target=submit_command)
    thread.start()
    thread.join(0.1)
    try:
        assert not thread.is_alive(), "writer command submit blocked on a full queue"
        assert isinstance(result.get("error"), RuntimeError)
        assert "native LeRobot writer command queue is full" in str(result["error"])
    finally:
        if thread.is_alive():
            work_queue.get_nowait()
            work_queue.task_done()
            thread.join(1.0)


def test_native_writer_command_times_out_when_writer_does_not_complete() -> None:
    class StalledWriter:
        def __init__(self) -> None:
            self.future: Future[object] | None = None

        def is_alive(self) -> bool:
            return True

        def submit(self, _kind: str) -> Future[object]:
            self.future = Future()
            return self.future

    async def run_case() -> None:
        writer = StalledWriter()
        recorder = object.__new__(DatasetRecorderService)
        recorder._writer_thread = writer
        recorder._native_writer_command_timeout_s = 0.05
        recorder._native_save_episode_timeout_s = 0.05
        task = asyncio.create_task(recorder._native_writer_command("save_episode"))
        try:
            with pytest.raises(RuntimeError, match="native LeRobot writer command timed out"):
                await asyncio.wait_for(task, timeout=2.0)
        finally:
            if writer.future is not None and not writer.future.done():
                writer.future.set_result(None)
            with contextlib.suppress(BaseException):
                await task

    asyncio.run(run_case())


def test_native_writer_open_uses_open_timeout() -> None:
    class DelayedWriter:
        def is_alive(self) -> bool:
            return True

        def submit(self, _kind: str) -> Future[object]:
            future: Future[object] = Future()
            asyncio.get_running_loop().call_later(0.05, future.set_result, 0)
            return future

    async def run_case() -> None:
        recorder = object.__new__(DatasetRecorderService)
        recorder._writer_thread = DelayedWriter()
        recorder._native_writer_command_timeout_s = 0.01
        recorder._native_open_timeout_s = 0.2

        assert await recorder._native_writer_command("open") == 0

    asyncio.run(run_case())


def test_native_writer_save_episode_uses_save_timeout() -> None:
    class DelayedWriter:
        def is_alive(self) -> bool:
            return True

        def submit(self, _kind: str) -> Future[object]:
            future: Future[object] = Future()
            asyncio.get_running_loop().call_later(0.05, future.set_result, 123)
            return future

    async def run_case() -> None:
        recorder = object.__new__(DatasetRecorderService)
        recorder._writer_thread = DelayedWriter()
        recorder._native_writer_command_timeout_s = 0.01
        recorder._native_save_episode_timeout_s = 0.2

        result = await recorder._native_writer_command("save_episode")

        assert result == 123

    asyncio.run(run_case())


def test_recording_queue_drain_times_out_when_write_enqueue_never_idles() -> None:
    async def run_case() -> None:
        recorder = object.__new__(DatasetRecorderService)
        recorder._assembly_queue = None
        recorder._write_enqueue_idle = asyncio.Event()
        recorder._write_queue = queue.Queue()
        recorder._recording_queue_drain_timeout_s = 0.01

        with pytest.raises(RuntimeError, match="recording queue drain timed out: writer enqueue"):
            await asyncio.wait_for(recorder._drain_recording_queues(), timeout=0.2)

    asyncio.run(run_case())


def test_stop_writer_task_fails_when_writer_thread_does_not_exit() -> None:
    class StalledWriter:
        def __init__(self) -> None:
            self.join_calls: list[float | None] = []

        def join(self, timeout: float | None = None) -> None:
            self.join_calls.append(timeout)

        def is_alive(self) -> bool:
            return True

    async def run_case() -> None:
        writer = StalledWriter()
        recorder = object.__new__(DatasetRecorderService)
        recorder._write_enqueue_idle = asyncio.Event()
        recorder._write_enqueue_idle.set()
        recorder._write_queue = queue.Queue()
        recorder._writer_thread = writer
        recorder._recording_queue_drain_timeout_s = 1.0

        with pytest.raises(RuntimeError, match="native LeRobot writer thread did not stop"):
            await recorder._stop_writer_task()

        assert writer.join_calls == [2.0]
        assert recorder._writer_thread is writer

    asyncio.run(run_case())


def test_stop_writer_task_times_out_when_stop_sentinel_cannot_enqueue() -> None:
    class FullStopQueue:
        def __init__(self) -> None:
            self.release = Event()
            self.put_nowait_calls: list[object] = []

        def join(self) -> None:
            return

        def put(self, _item: object) -> None:
            self.release.wait()

        def put_nowait(self, item: object) -> None:
            self.put_nowait_calls.append(item)
            raise queue.Full

    class IdleWriter:
        def __init__(self) -> None:
            self.join_calls: list[float | None] = []

        def join(self, timeout: float | None = None) -> None:
            self.join_calls.append(timeout)

        def is_alive(self) -> bool:
            return False

    async def run_case() -> None:
        write_queue = FullStopQueue()
        writer = IdleWriter()
        recorder = object.__new__(DatasetRecorderService)
        recorder._write_enqueue_idle = asyncio.Event()
        recorder._write_enqueue_idle.set()
        recorder._write_queue = write_queue
        recorder._writer_thread = writer
        recorder._recording_queue_drain_timeout_s = 1.0
        recorder._native_error = ""
        task = asyncio.create_task(recorder._stop_writer_task())
        try:
            with pytest.raises(RuntimeError, match="recording queue drain timed out: writer stop"):
                await asyncio.wait_for(task, timeout=2.0)
        finally:
            write_queue.release.set()
            with contextlib.suppress(BaseException):
                await task

        assert write_queue.put_nowait_calls == [None]
        assert writer.join_calls == []
        assert recorder._writer_thread is writer
        assert recorder._native_error == "recording queue drain timed out: writer stop"

    asyncio.run(run_case())


def test_recording_queue_drain_times_out_when_write_queue_does_not_join() -> None:
    class BlockingWriteQueue:
        def __init__(self) -> None:
            self.release = Event()

        def join(self) -> None:
            self.release.wait()

    async def run_case() -> None:
        write_queue = BlockingWriteQueue()
        recorder = object.__new__(DatasetRecorderService)
        recorder._assembly_queue = None
        recorder._write_enqueue_idle = asyncio.Event()
        recorder._write_enqueue_idle.set()
        recorder._write_queue = write_queue
        recorder._recording_queue_drain_timeout_s = 0.01
        task = asyncio.create_task(recorder._drain_recording_queues())
        try:
            with pytest.raises(RuntimeError, match="recording queue drain timed out: writer queue"):
                await asyncio.wait_for(task, timeout=0.2)
        finally:
            write_queue.release.set()
            with contextlib.suppress(BaseException):
                await task

    asyncio.run(run_case())


def test_stop_sampler_tasks_fails_and_keeps_threads_when_sampler_does_not_exit() -> None:
    class StalledSamplerThread:
        def __init__(self) -> None:
            self.join_calls: list[float | None] = []

        def is_alive(self) -> bool:
            return True

        def join(self, timeout: float | None = None) -> None:
            self.join_calls.append(timeout)

    async def run_case() -> None:
        thread = StalledSamplerThread()
        recorder = object.__new__(DatasetRecorderService)
        recorder._sampler_stop_event = Event()
        recorder._sampler_threads = {"hal": thread}

        with pytest.raises(RuntimeError, match="record sampler threads did not stop: hal"):
            await recorder._stop_sampler_tasks()

        assert thread.join_calls == [1.0]
        assert recorder._sampler_threads == {"hal": thread}

    asyncio.run(run_case())


def test_camera_configuration_stays_busy_until_finish_writer_cleanup_completes() -> None:
    async def run_case() -> None:
        recorder = object.__new__(DatasetRecorderService)
        recorder._lock = asyncio.Lock()
        recorder._session_starting = True
        recorder._session_active = False
        recorder._recording = False
        recorder._writer_thread = None
        assert recorder.camera_configuration_busy() is True

        recorder._session_starting = False
        recorder._session_active = True
        recorder._writer_thread = object()
        recorder._loop_task = None
        recorder.telemetry = SimpleNamespace(recording=False, frame_count=0)
        recorder.logs = SimpleNamespace(info=lambda *_args: None, error=lambda *_args: None)
        entered_cleanup = asyncio.Event()
        release_cleanup = asyncio.Event()

        async def noop(*_args: object) -> None:
            pass

        async def finish_writer() -> None:
            entered_cleanup.set()
            await release_cleanup.wait()
            recorder._writer_thread = None

        recorder.teleop = SimpleNamespace(stop=noop)
        recorder._stop_assembler_task = noop
        recorder._stop_sampler_tasks = noop
        recorder._finalize_native_dataset = noop
        recorder._stop_writer_task = finish_writer
        recorder.status = lambda: {"active": recorder._session_active}
        task = asyncio.create_task(recorder.finish_session())
        await entered_cleanup.wait()
        try:
            assert recorder.origin_mutation_locked() is False
            assert recorder.camera_configuration_busy() is True
        finally:
            release_cleanup.set()
            await task
        assert recorder.camera_configuration_busy() is False

    asyncio.run(run_case())


def test_finish_session_continues_cleanup_when_sampler_threads_do_not_stop() -> None:
    async def run_case() -> None:
        calls: list[str] = []

        class FakeTeleop:
            async def stop(self, source: str) -> None:
                calls.append(f"teleop:{source}")

            def status(self) -> dict[str, object]:
                return {}

        recorder = object.__new__(DatasetRecorderService)
        recorder._lock = asyncio.Lock()
        recorder._session_active = True
        recorder._recording = False
        recorder._accepting_frame_jobs = False
        recorder._last_saved_episode = None
        recorder._reset_pending = False
        recorder._reset_returned_sides = set()
        recorder.telemetry = SimpleNamespace(recording=True, frame_count=3)
        recorder.teleop = FakeTeleop()
        recorder._loop_task = None
        recorder.logs = SimpleNamespace(info=lambda *_args: calls.append("log"), error=lambda *_args: None)
        recorder.status = lambda: {"active": recorder._session_active, "recording": recorder._recording}

        async def stop_assembler() -> None:
            calls.append("assembler")

        async def stop_sampler() -> None:
            calls.append("sampler")
            raise RuntimeError("record sampler threads did not stop: hal")

        async def finalize_native() -> None:
            calls.append("finalize")

        async def stop_writer() -> None:
            calls.append("writer")

        recorder._stop_assembler_task = stop_assembler
        recorder._stop_sampler_tasks = stop_sampler
        recorder._finalize_native_dataset = finalize_native
        recorder._stop_writer_task = stop_writer

        with pytest.raises(RuntimeError, match="record sampler threads did not stop: hal"):
            await recorder.finish_session()

        assert calls == ["teleop:recording", "assembler", "sampler", "finalize", "writer"]

    asyncio.run(run_case())


def test_dataset_recorder_configures_native_chunk_settings_for_independent_episode_files() -> None:
    recorder = object.__new__(DatasetRecorderService)
    calls: list[dict[str, float]] = []
    dataset = SimpleNamespace(
        meta=SimpleNamespace(update_chunk_settings=lambda **kwargs: calls.append(kwargs)),
    )

    recorder._configure_native_chunk_settings(dataset)

    assert calls == [
        {
            "data_files_size_in_mb": 0.000001,
            "video_files_size_in_mb": 0.000001,
        }
    ]


def test_dataset_recorder_skip_reset_requires_saved_episode_waiting() -> None:
    recorder = object.__new__(DatasetRecorderService)
    recorder.safety = MotionSafetyGate()
    recorder._session_active = True
    recorder._recording = True
    recorder._reset_pending = False
    recorder._last_saved_episode = None
    recorder._lock = asyncio.Lock()
    recorder.telemetry = SimpleNamespace(recording=True)

    with pytest.raises(RuntimeError, match="record reset is not ready"):
        asyncio.run(recorder.skip_reset())


def test_dataset_recorder_skip_reset_requires_required_work_origin_side() -> None:
    async def run_case() -> None:
        recorder = object.__new__(DatasetRecorderService)
        recorder.safety = MotionSafetyGate()
        calls: list[str] = []
        recorder._session_active = True
        recorder._recording = False
        recorder._reset_pending = True
        recorder._reset_required_sides = {"left"}
        recorder._reset_returned_sides = set()
        recorder._last_saved_episode = {"id": "episode_000000"}
        recorder._episode_index = 1
        recorder._lock = asyncio.Lock()
        recorder.telemetry = SimpleNamespace(recording=False, frame_count=12)
        recorder.logs = SimpleNamespace(info=lambda *_args: calls.append("log"))
        recorder.status = lambda: {"recording": recorder._recording, "resetReady": recorder._reset_ready_locked()}

        def begin_episode(**_kwargs: object) -> None:
            calls.append("begin")
            recorder._recording = True

        async def start(source: str, *, pre_home: bool = True, prepare_only: bool = False) -> None:
            assert prepare_only is True
            calls.append(f"start:{source}:{pre_home}")

        async def release() -> None:
            assert recorder.telemetry.recording is False
            calls.append("release")

        async def warmup() -> None:
            calls.append("warmup")

        async def arm(_config: dict[str, object], _safety_token: object) -> None:
            calls.append("arm")
            recorder.telemetry.recording = False

        recorder._begin_episode_locked = begin_episode
        recorder.teleop = SimpleNamespace(start=start, release_recording=release)
        recorder._arm_episode_after_feedback = arm
        recorder._wait_for_episode_warmup = warmup

        with pytest.raises(RuntimeError, match="record reset work origin is not ready"):
            await recorder.skip_reset()

        recorder.mark_reset_origin_returned("right")
        with pytest.raises(RuntimeError, match="record reset work origin is not ready"):
            await recorder.skip_reset()

        recorder.mark_reset_origin_returned("left")
        result = await recorder.skip_reset()

        assert result["recording"] is True
        assert recorder._reset_pending is False
        assert recorder._reset_returned_sides == set()
        assert recorder.telemetry.recording is True
        assert recorder.telemetry.frame_count == 0
        assert calls == ["begin", "start:recording:False", "arm", "warmup", "release", "log"]

    asyncio.run(run_case())


@pytest.mark.parametrize("stop_fails", [False, True])
def test_dataset_recorder_discard_pauses_until_reset(stop_fails) -> None:
    async def run_case() -> None:
        recorder = object.__new__(DatasetRecorderService)
        calls: list[str] = []
        recorder._session_active = True
        recorder._recording = True
        recorder._reset_pending = False
        recorder._samplers_paused = False
        recorder._last_saved_episode = None
        recorder._episode_index = 0
        recorder._lock = asyncio.Lock()
        recorder.telemetry = SimpleNamespace(recording=True, frame_count=8)
        recorder._native_writer_active = lambda: False
        recorder._begin_episode_locked = lambda: pytest.fail("discard should wait for reset before beginning")
        recorder.status = lambda: {"recording": recorder._recording}
        recorder.logs = SimpleNamespace(warning=lambda *_args: calls.append("log"))

        async def drain() -> None:
            assert calls == ["stop:recording"]
            calls.append("drain")

        async def start(_source: str) -> None:
            pytest.fail("discard should not restart teleop")

        async def stop(source: str) -> None:
            with pytest.raises(RuntimeError, match="still stopping teleop"):
                recorder.require_discard_complete()
            with pytest.raises(RuntimeError, match="already in progress"):
                await recorder.discard_episode()
            assert recorder._reset_pending is False
            assert recorder._gripper_sampler_paused is True
            assert recorder._samplers_paused is False
            calls.append(f"stop:{source}")
            if stop_fails:
                raise RuntimeError("stop unconfirmed")

        recorder._drain_recording_queues = drain
        recorder.teleop = SimpleNamespace(start=start, stop=stop)

        if stop_fails:
            with pytest.raises(RuntimeError, match="stop unconfirmed"):
                await recorder.discard_episode()
            assert recorder._reset_pending is False
            assert calls == ["stop:recording"]
            recorder.require_discard_complete()
            return
        result = await recorder.discard_episode()

        assert result["recording"] is False
        assert recorder._recording is False
        assert recorder._reset_pending is True
        assert recorder._samplers_paused is True
        assert recorder.telemetry.recording is False
        assert calls == ["stop:recording", "drain", "log"]
        recorder.require_discard_complete()

    asyncio.run(run_case())


def test_dataset_recorder_save_drains_queued_assembly_before_closing_episode() -> None:
    async def run_case() -> None:
        recorder = object.__new__(DatasetRecorderService)
        calls: list[str] = []
        recorder._session_active = True
        recorder._recording = True
        recorder._episode_index = 2
        recorder._episode_generation = 3
        recorder._queued_episode_frames = 4
        recorder._reset_pending = False
        recorder._samplers_paused = False
        recorder._last_saved_episode = None
        recorder._lock = asyncio.Lock()
        recorder.telemetry = SimpleNamespace(recording=True, episode_count=2)
        recorder._native_writer_active = lambda: False
        recorder.status = lambda: {"recording": recorder._recording}
        recorder.logs = SimpleNamespace(info=lambda *_args: calls.append("log"))

        queued_job = FrameAssemblyJob(2, 3, 3, 10.0, 1 / 30)
        next_job = FrameAssemblyJob(2, 3, 4, 10.0 + 1 / 30, 1 / 30)

        async def drain() -> None:
            calls.append("drain")
            assert recorder._frame_job_belongs_to_current_episode_locked(queued_job) is True
            assert recorder._is_current_frame_job_locked(next_job) is False

        def finalize(*, status: str, deleted: bool) -> dict[str, object]:
            calls.append(f"finalize:{status}:{deleted}")
            return {"id": "episode_000002", "episodeIndex": 2}

        async def stop(source: str) -> None:
            calls.append(f"stop:{source}")

        recorder._drain_recording_queues = drain
        recorder._finalize_episode_locked = finalize
        recorder.teleop = SimpleNamespace(stop=stop, status=lambda: {})

        result = await recorder.save_episode()

        assert result["episode"]["id"] == "episode_000002"
        assert recorder._recording is False
        assert recorder._reset_pending is True
        assert recorder._samplers_paused is True
        assert recorder.telemetry.recording is False
        assert calls == ["stop:recording", "drain", "finalize:review:False", "log"]

    asyncio.run(run_case())


def test_dataset_recorder_save_persists_episode_metadata_off_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run_case() -> None:
        recorder = object.__new__(DatasetRecorderService)
        to_thread_calls: list[str] = []
        recorder._session_active = True
        recorder._recording = True
        recorder._accepting_frame_jobs = True
        recorder._episode_index = 0
        recorder._reset_pending = False
        recorder._samplers_paused = False
        recorder._lock = asyncio.Lock()
        recorder.telemetry = SimpleNamespace(recording=True, episode_count=0)
        recorder._native_writer_active = lambda: False
        recorder.logs = SimpleNamespace(info=lambda *_args: None)

        async def fake_to_thread(func: object, *args: object, **kwargs: object) -> object:
            to_thread_calls.append(getattr(func, "__name__", type(func).__name__))
            return func(*args, **kwargs)  # type: ignore[operator]

        async def drain() -> None:
            return None

        def finalize_episode(*, status: str, deleted: bool) -> dict[str, object]:
            assert status == "review"
            assert deleted is False
            return {"id": "episode_000000", "episodeIndex": 0}

        async def stop(source: str) -> None:
            assert source == "recording"

        def record_status() -> dict[str, object]:
            return {"recording": recorder._recording}

        monkeypatch.setattr(dataset_recorder_module.asyncio, "to_thread", fake_to_thread)
        recorder._drain_recording_queues = drain
        recorder._finalize_episode_locked = finalize_episode
        recorder.teleop = SimpleNamespace(stop=stop, status=lambda: {})
        recorder.status = record_status

        result = await recorder.save_episode()

        assert result["episode"]["id"] == "episode_000000"
        assert to_thread_calls == ["finalize_episode", "record_status"]

    asyncio.run(run_case())


def test_dataset_recorder_save_stops_recording_teleop_before_drain() -> None:
    async def run_case() -> None:
        recorder = object.__new__(DatasetRecorderService)
        live_status = {"nativeStatus": {"gripperTargets": [7.0, 2.22857]}}
        calls: list[str] = []
        recorder._session_active = True
        recorder._recording = True
        recorder._accepting_frame_jobs = True
        recorder._episode_index = 0
        recorder._reset_pending = False
        recorder._samplers_paused = False
        recorder._lock = asyncio.Lock()
        recorder.telemetry = SimpleNamespace(recording=True, episode_count=0)
        recorder._native_writer_active = lambda: False
        recorder.logs = SimpleNamespace(info=lambda *_args: calls.append("log"))

        async def drain() -> None:
            calls.append("drain")
            assert recorder._source_sampler_paused("gripper") is False
            assert recorder._latest_native_gripper_targets({}) == (7.0, 2.22857)

        def finalize_episode(*, status: str, deleted: bool) -> dict[str, object]:
            calls.append(f"finalize:{status}:{deleted}")
            return {"id": "episode_000000", "episodeIndex": 0}

        async def stop(source: str) -> None:
            assert recorder._source_sampler_paused("gripper") is False
            assert recorder._samplers_paused is False
            calls.append(f"stop:{source}")
            live_status["nativeStatus"]["gripperTargets"][1] = 1.02

        def record_status() -> dict[str, object]:
            return {"recording": recorder._recording}

        recorder._drain_recording_queues = drain
        recorder._finalize_episode_locked = finalize_episode
        recorder.teleop = SimpleNamespace(stop=stop, status=lambda: live_status)
        recorder.status = record_status

        await recorder.save_episode()

        assert calls[:2] == ["stop:recording", "drain"]
        assert recorder._gripper_sampler_paused is True

    asyncio.run(run_case())


def test_dataset_recorder_discard_marks_saved_episode_off_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run_case() -> None:
        recorder = object.__new__(DatasetRecorderService)
        to_thread_calls: list[str] = []
        saved_episode = {"id": "episode_000001", "episodeIndex": 1}
        recorder._session_active = True
        recorder._recording = False
        recorder._last_saved_episode = saved_episode
        recorder._episode_index = 2
        recorder._reset_pending = False
        recorder._samplers_paused = False
        recorder._lock = asyncio.Lock()
        recorder.telemetry = SimpleNamespace(recording=False, episode_count=2)
        recorder.logs = SimpleNamespace(warning=lambda *_args: None)

        async def fake_to_thread(func: object, *args: object, **kwargs: object) -> object:
            to_thread_calls.append(getattr(func, "__name__", type(func).__name__))
            return func(*args, **kwargs)  # type: ignore[operator]

        def mark_saved_episode_deleted(episode: dict[str, object]) -> None:
            assert episode is saved_episode

        async def stop(source: str) -> None:
            assert source == "recording"
            assert recorder._gripper_sampler_paused is True

        def record_status() -> dict[str, object]:
            return {"recording": recorder._recording}

        monkeypatch.setattr(dataset_recorder_module.asyncio, "to_thread", fake_to_thread)
        recorder._mark_saved_episode_deleted_locked = mark_saved_episode_deleted
        recorder.teleop = SimpleNamespace(stop=stop, status=lambda: {})
        recorder.status = record_status

        result = await recorder.discard_episode()

        assert result["recording"] is False
        assert recorder._episode_index == 2
        assert recorder.telemetry.episode_count == 2
        assert recorder._last_saved_episode is None
        assert to_thread_calls == ["mark_saved_episode_deleted", "record_status"]

    asyncio.run(run_case())


def test_dataset_recorder_save_failure_stops_recording_source() -> None:
    async def run_case() -> None:
        recorder = object.__new__(DatasetRecorderService)
        calls: list[str] = []
        recorder._session_active = True
        recorder._recording = True
        recorder._accepting_frame_jobs = True
        recorder._reset_pending = False
        recorder._samplers_paused = False
        recorder._lock = asyncio.Lock()
        recorder.telemetry = SimpleNamespace(recording=True, episode_count=0)
        recorder._native_writer_active = lambda: True

        async def drain() -> None:
            calls.append("drain")

        async def save_native() -> None:
            calls.append("save_native")
            raise DatasetSaveError("native LeRobot save_episode failed: invalid mp4")

        async def stop(source: str) -> None:
            calls.append(f"stop:{source}")

        async def clear_native() -> None:
            calls.append("clear_native")

        recorder._drain_recording_queues = drain
        recorder._save_native_episode = save_native
        recorder._clear_native_episode_buffer = clear_native
        recorder.teleop = SimpleNamespace(stop=stop, status=lambda: {})

        with pytest.raises(DatasetSaveError, match="invalid mp4"):
            await recorder.save_episode()

        assert recorder._recording is False
        assert recorder._accepting_frame_jobs is False
        assert recorder._reset_pending is True
        assert recorder._samplers_paused is True
        assert recorder.telemetry.recording is False
        assert calls == ["stop:recording", "drain", "save_native", "clear_native", "stop:recording"]

    asyncio.run(run_case())


def test_save_native_episode_reports_dataset_save_error() -> None:
    async def run_case() -> None:
        recorder = object.__new__(DatasetRecorderService)
        recorder._native_error = None

        async def writer_command(kind: str) -> None:
            assert kind == "save_episode"
            raise RuntimeError("invalid video container")

        recorder._native_writer_command = writer_command

        with pytest.raises(DatasetSaveError, match="native LeRobot save_episode failed: invalid video container"):
            await recorder._save_native_episode()

        assert recorder._native_error == "invalid video container"

    asyncio.run(run_case())


def test_cleanup_native_tmp_dirs_removes_orphan_streaming_videos(tmp_path: Path) -> None:
    recorder = object.__new__(DatasetRecorderService)
    dataset_dir = tmp_path / "dataset"
    orphan_dir = dataset_dir / "tmpabc123"
    keep_dir = dataset_dir / "tmp-not-lerobot"
    orphan_dir.mkdir(parents=True)
    keep_dir.mkdir(parents=True)
    (orphan_dir / "observation.images.global_streaming.mp4").write_bytes(b"partial")
    (keep_dir / "note.txt").write_text("keep", encoding="utf-8")

    recorder._cleanup_native_tmp_dirs(dataset_dir)

    assert not orphan_dir.exists()
    assert keep_dir.exists()


def test_dataset_recorder_skip_reset_starts_after_discarded_episode_waiting() -> None:
    async def run_case() -> None:
        recorder = object.__new__(DatasetRecorderService)
        recorder.safety = MotionSafetyGate()
        calls: list[str] = []
        recorder._session_active = True
        recorder._recording = False
        recorder._reset_pending = True
        recorder._reset_required_sides = {"left"}
        recorder._reset_returned_sides = {"left"}
        recorder._last_saved_episode = None
        recorder._episode_index = 0
        recorder._gripper_sampler_paused = True
        recorder._lock = asyncio.Lock()
        recorder.telemetry = SimpleNamespace(recording=False, frame_count=8)
        recorder.logs = SimpleNamespace(info=lambda *_args: calls.append("log"))
        recorder.status = lambda: {"recording": recorder._recording}

        def begin_episode(**_kwargs: object) -> None:
            calls.append("begin")
            recorder._recording = True
            recorder._gripper_sampler_paused = False

        async def start(source: str, *, pre_home: bool = True, prepare_only: bool = False) -> None:
            assert prepare_only is True
            calls.append(f"start:{source}:{pre_home}")

        async def release() -> None:
            assert recorder.telemetry.recording is False
            calls.append("release")

        async def warmup() -> None:
            calls.append("warmup")

        async def arm(_config: dict[str, object], _safety_token: object) -> None:
            calls.append("arm")
            recorder.telemetry.recording = False

        recorder._begin_episode_locked = begin_episode
        recorder.teleop = SimpleNamespace(start=start, release_recording=release)
        recorder._arm_episode_after_feedback = arm
        recorder._wait_for_episode_warmup = warmup

        result = await recorder.skip_reset()

        assert result["recording"] is True
        assert recorder._reset_pending is False
        assert recorder.telemetry.recording is True
        assert recorder._gripper_sampler_paused is False
        assert recorder.telemetry.frame_count == 0
        assert calls == ["begin", "start:recording:False", "arm", "warmup", "release", "log"]

    asyncio.run(run_case())


def test_dataset_recorder_skip_reset_transition_uses_single_lock() -> None:
    source = (Path(__file__).resolve().parents[1] / "services" / "dataset_recorder.py").read_text(encoding="utf-8")
    body = source.split("async def skip_reset", 1)[1].split("async def finish_session", 1)[0]
    before_teleop_start = body.split('.start("recording", pre_home=False)', 1)[0]

    assert before_teleop_start.count("async with self._lock:") == 1
    assert body.index("if not self._reset_ready_locked():") < body.index("self._begin_episode_locked(")
    assert body.index("self._begin_episode_locked(") < body.index(
        '.start("recording", pre_home=False)'
    )


def test_dataset_recorder_skip_reset_rolls_back_when_teleop_start_fails() -> None:
    async def run_case() -> None:
        recorder = object.__new__(DatasetRecorderService)
        recorder.safety = MotionSafetyGate()
        calls: list[str] = []
        saved_episode = {"id": "episode_000000"}
        recorder._session_active = True
        recorder._recording = False
        recorder._reset_pending = True
        recorder._reset_required_sides = {"left"}
        recorder._reset_returned_sides = {"left"}
        recorder._last_saved_episode = saved_episode
        recorder._episode_index = 1
        recorder._lock = asyncio.Lock()
        recorder._samplers_paused = True
        recorder._gripper_sampler_paused = True
        recorder.telemetry = SimpleNamespace(recording=False, frame_count=12)
        recorder.logs = SimpleNamespace(
            info=lambda *_args: calls.append("log"),
            warning=lambda *_args: calls.append("warn"),
        )

        def begin_episode(**_kwargs: object) -> None:
            calls.append("begin")
            recorder._recording = True
            recorder._samplers_paused = False
            recorder._gripper_sampler_paused = False

        async def start(source: str, *, pre_home: bool = True, prepare_only: bool = False) -> None:
            assert prepare_only is True
            calls.append(f"start:{source}:{pre_home}")
            raise RuntimeError("teleop start failed")

        async def stop(source: str) -> None:
            calls.append(f"stop:{source}")

        recorder._begin_episode_locked = begin_episode
        recorder.teleop = SimpleNamespace(start=start, stop=stop)
        recorder._wait_for_episode_warmup = lambda: pytest.fail("warmup should not run after teleop start failure")
        recorder.status = lambda: {
            "recording": recorder._recording,
            "resetPending": recorder._reset_pending,
            "resetReady": recorder._reset_ready_locked(),
        }

        with pytest.raises(RuntimeError, match="teleop start failed"):
            await recorder.skip_reset()

        assert recorder._recording is False
        assert recorder._reset_pending is True
        assert recorder._reset_required_sides == {"left"}
        assert recorder._reset_returned_sides == {"left"}
        assert recorder._last_saved_episode is saved_episode
        assert recorder._samplers_paused is True
        assert recorder._gripper_sampler_paused is True
        assert recorder.telemetry.recording is False
        assert recorder.telemetry.frame_count == 0
        assert calls == ["begin", "start:recording:False", "stop:recording"]

    asyncio.run(run_case())


def test_dataset_recorder_rolls_back_when_start_session_fails_after_activation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run_case() -> None:
        config = default_config()
        config["hal"]["mode"] = "mock"
        config["storage"]["datasetRoot"] = str(tmp_path / "datasets")

        class FailingTeleop:
            def __init__(self) -> None:
                self.stop_calls: list[str] = []

            async def start(self, source: str, *, pre_home: bool = True) -> None:
                assert source == "recording"
                assert pre_home is False
                raise RuntimeError("teleop start failed")

            async def stop(self, source: str) -> None:
                self.stop_calls.append(source)

            def status(self) -> dict[str, object]:
                return {}

        teleop = FailingTeleop()
        recorder = DatasetRecorderService(
            SimpleNamespace(get_config=lambda: config),
            SimpleNamespace(),
            SimpleNamespace(),
            SimpleNamespace(recording=False, episode_count=0, frame_count=0),
            SimpleNamespace(info=lambda *_args: None, warning=lambda *_args: None, error=lambda *_args: None),
            teleop,
        )
        monkeypatch.setattr(recorder, "_try_begin_native_dataset", lambda _config: asyncio.sleep(0, result=True))
        monkeypatch.setattr(recorder, "_write_appstation_info", lambda *_args: None)
        monkeypatch.setattr(recorder, "_next_episode_index", lambda _dataset_dir: 0)
        monkeypatch.setattr(recorder, "_native_writer_active", lambda: True)
        monkeypatch.setattr(recorder, "_start_sampler_tasks_locked", lambda: None)
        monkeypatch.setattr(recorder, "_record_loop", lambda: asyncio.sleep(0))
        monkeypatch.setattr(recorder, "_frame_assembler_loop", lambda: asyncio.sleep(0))

        try:
            with pytest.raises(RuntimeError, match="teleop start failed"):
                await recorder.start_session("unit", "task")

            assert recorder.status()["active"] is False
            assert recorder.status()["recording"] is False
            assert recorder.telemetry.recording is False
            assert teleop.stop_calls == ["recording"]
        finally:
            await recorder.finish_session()

    asyncio.run(run_case())


def test_dataset_recorder_starts_recording_teleop_without_pre_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run_case() -> None:
        config = default_config()
        config["hal"]["mode"] = "mock"
        config["storage"]["datasetRoot"] = str(tmp_path / "datasets")

        class CapturingTeleop:
            def __init__(self) -> None:
                self.start_calls: list[tuple[str, bool]] = []
                self.stop_calls: list[str] = []

            async def start(
                self,
                source: str = "recording",
                home_side: str | None = None,
                *,
                pre_home: bool = True,
            ) -> dict[str, object]:
                assert home_side is None
                self.start_calls.append((source, pre_home))
                return {}

            async def stop(self, source: str) -> None:
                self.stop_calls.append(source)

            def status(self) -> dict[str, object]:
                return {}

        teleop = CapturingTeleop()
        recorder = DatasetRecorderService(
            SimpleNamespace(get_config=lambda: config),
            SimpleNamespace(),
            SimpleNamespace(),
            SimpleNamespace(recording=False, episode_count=0, frame_count=0),
            SimpleNamespace(info=lambda *_args: None, warning=lambda *_args: None, error=lambda *_args: None),
            teleop,
        )
        monkeypatch.setattr(recorder, "_try_begin_native_dataset", lambda _config: asyncio.sleep(0, result=True))
        monkeypatch.setattr(recorder, "_write_appstation_info", lambda *_args: None)
        monkeypatch.setattr(recorder, "_next_episode_index", lambda _dataset_dir: 0)
        monkeypatch.setattr(recorder, "_native_writer_active", lambda: True)
        monkeypatch.setattr(recorder, "_start_sampler_tasks_locked", lambda: None)
        monkeypatch.setattr(recorder, "_record_loop", lambda: asyncio.sleep(0))
        monkeypatch.setattr(recorder, "_frame_assembler_loop", lambda: asyncio.sleep(0))
        monkeypatch.setattr(recorder, "_wait_for_episode_warmup", lambda: asyncio.sleep(0))

        try:
            await recorder.start_session("unit", "task")

            assert teleop.start_calls == [("recording", False)]
        finally:
            await recorder.finish_session()

    asyncio.run(run_case())


def test_dataset_recorder_does_not_start_frames_before_feedback_is_ready(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run_case() -> None:
        config = default_config()
        config["hal"]["mode"] = "mock"
        config["storage"]["datasetRoot"] = str(tmp_path / "datasets")
        feedback_ready_at = 0.0

        class Teleop:
            async def start(self, source: str, *, pre_home: bool = True) -> None:
                assert source == "recording"
                assert pre_home is False
                assert recorder._loop_task is None
                assert recorder._accepting_frame_jobs is False

            async def stop(self, source: str) -> None:
                assert source == "recording"

            def status(self) -> dict[str, object]:
                return {}

        recorder = DatasetRecorderService(
            SimpleNamespace(get_config=lambda: config),
            SimpleNamespace(),
            SimpleNamespace(),
            SimpleNamespace(recording=False, episode_count=0, frame_count=0),
            SimpleNamespace(info=lambda *_args: None, warning=lambda *_args: None, error=lambda *_args: None),
            Teleop(),
        )

        async def wait_for_feedback(_config: dict[str, object]) -> None:
            nonlocal feedback_ready_at
            assert recorder._loop_task is None
            await asyncio.sleep(0.02)
            feedback_ready_at = time.monotonic()

        monkeypatch.setattr(recorder, "_try_begin_native_dataset", lambda _config: asyncio.sleep(0, result=True))
        monkeypatch.setattr(recorder, "_write_appstation_info", lambda *_args: None)
        monkeypatch.setattr(recorder, "_next_episode_index", lambda _dataset_dir: 0)
        monkeypatch.setattr(recorder, "_native_writer_active", lambda: True)
        monkeypatch.setattr(recorder, "_start_sampler_tasks_locked", lambda: None)
        monkeypatch.setattr(recorder, "_record_loop", lambda: asyncio.sleep(0))
        monkeypatch.setattr(recorder, "_frame_assembler_loop", lambda: asyncio.sleep(0))
        monkeypatch.setattr(recorder, "_wait_for_fresh_native_gripper_feedback", wait_for_feedback)
        monkeypatch.setattr(recorder, "_wait_for_episode_warmup", lambda: asyncio.sleep(0))

        try:
            await recorder.start_session("unit", "task")
            assert recorder._record_target_timestamp_s(0) >= feedback_ready_at
            assert recorder._accepting_frame_jobs is True
        finally:
            await recorder.finish_session()

    asyncio.run(run_case())


def test_dataset_recorder_uses_native_gripper_feedback_without_legacy_engine_field() -> None:
    recorder = object.__new__(DatasetRecorderService)
    config = default_config()
    config["hal"]["mode"] = "real"
    config["teleop"].pop("engine", None)
    assert recorder._using_real_hal_native_teleop(config) is True
    config["hal"]["mode"] = "mock"
    assert recorder._using_real_hal_native_teleop(config) is False


def test_dataset_recorder_waits_for_both_real_feedback_sources_before_first_frame() -> None:
    async def run_case() -> None:
        recorder = object.__new__(DatasetRecorderService)
        recorder.safety = MotionSafetyGate()
        recorder._lock = asyncio.Lock()
        recorder._recording = True
        recorder._participation = {"arms": ["right"], "grippers": ["right"]}
        recorder._sample_buffers = {source: TimedRingBuffer() for source in ("hal", "gripper")}
        recorder._sampler_start_monotonic_s = time.monotonic() - 0.1
        recorder.telemetry = SimpleNamespace(recording=False)
        recorder._wait_for_fresh_native_gripper_feedback = lambda _config: asyncio.sleep(0)
        recorder._wait_for_episode_warmup = lambda: asyncio.sleep(0)
        recorder._wait_for_record_start_ready = lambda *_args: asyncio.sleep(0)

        async def clock_pair(_config: dict[str, object]) -> tuple[float, float]:
            now = time.monotonic()
            return now, now

        recorder._episode_clock_pair = clock_pair
        config = default_config()
        config["hal"]["mode"] = "real"
        task = asyncio.create_task(recorder._arm_episode_after_feedback(config, recorder.safety.capture()))
        await asyncio.sleep(0.04)
        assert task.done() is False
        expires = time.time() * 1000 + 1000
        recorder._sample_buffers["hal"].append(TimedSample(
            "hal", time.monotonic(), {"positions": [0.] * 12, "pulses": [0.] * 12},
            valid_until_unix_ms=expires,
        ))
        await asyncio.sleep(0.04)
        assert task.done() is False
        feedback_ready_at = time.monotonic()
        recorder._sample_buffers["gripper"].append(TimedSample(
            "gripper", feedback_ready_at, [0., 20.], valid_until_unix_ms=expires,
        ))
        await asyncio.wait_for(task, 0.5)
        assert recorder._episode_start_monotonic_s >= feedback_ready_at
        assert recorder._accepting_frame_jobs is True
        assert recorder.telemetry.recording is False

    asyncio.run(run_case())


def test_dataset_recorder_rejects_concurrent_start_while_native_dataset_opens(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run_case() -> None:
        config = default_config()
        config["hal"]["mode"] = "mock"
        config["storage"]["datasetRoot"] = str(tmp_path / "datasets")

        class CapturingTeleop:
            async def start(
                self,
                source: str = "recording",
                home_side: str | None = None,
                *,
                pre_home: bool = True,
            ) -> dict[str, object]:
                _ = (source, home_side, pre_home)
                return {}

            async def stop(self, source: str) -> None:
                _ = source

            def status(self) -> dict[str, object]:
                return {}

        class FakeWriterThread:
            def __init__(self, _recorder: object, _queue: object) -> None:
                self.alive = False

            def start(self) -> None:
                self.alive = True

            def join(self, timeout: float | None = None) -> None:
                _ = timeout
                self.alive = False

            def is_alive(self) -> bool:
                return self.alive

            def submit(self, _kind: str) -> Future[object]:
                future: Future[object] = Future()
                future.set_result(None)
                return future

        recorder = DatasetRecorderService(
            SimpleNamespace(get_config=lambda: config),
            SimpleNamespace(),
            SimpleNamespace(),
            SimpleNamespace(recording=False, episode_count=0, frame_count=0),
            SimpleNamespace(info=lambda *_args: None, warning=lambda *_args: None, error=lambda *_args: None),
            CapturingTeleop(),
        )
        monkeypatch.setattr(dataset_recorder_module, "LeRobotWriterThread", FakeWriterThread)
        monkeypatch.setattr(recorder, "_write_appstation_info", lambda *_args: None)
        monkeypatch.setattr(recorder, "_next_episode_index", lambda _dataset_dir: 0)
        monkeypatch.setattr(recorder, "_native_writer_active", lambda: False)
        monkeypatch.setattr(recorder, "_start_sampler_tasks_locked", lambda: None)
        monkeypatch.setattr(recorder, "_record_loop", lambda: asyncio.sleep(0))
        monkeypatch.setattr(recorder, "_frame_assembler_loop", lambda: asyncio.sleep(0))
        monkeypatch.setattr(recorder, "_wait_for_episode_warmup", lambda: asyncio.sleep(0))
        monkeypatch.setattr(recorder, "_stop_assembler_task", lambda: asyncio.sleep(0))
        monkeypatch.setattr(recorder, "_stop_sampler_tasks", lambda: asyncio.sleep(0))
        monkeypatch.setattr(recorder, "_finalize_native_dataset", lambda: asyncio.sleep(0))
        monkeypatch.setattr(recorder, "_stop_writer_task", lambda: asyncio.sleep(0))

        native_entered = asyncio.Event()
        native_release = asyncio.Event()
        native_attempts = 0

        async def begin_native(_config: dict[str, object]) -> bool:
            nonlocal native_attempts
            native_attempts += 1
            if native_attempts == 1:
                native_entered.set()
                await native_release.wait()
            return True

        monkeypatch.setattr(recorder, "_try_begin_native_dataset", begin_native)

        first = asyncio.create_task(recorder.start_session("unit-a", "task"))
        await native_entered.wait()
        try:
            with pytest.raises(RuntimeError, match="motion operation already in progress"):
                await recorder.start_session("unit-b", "task")
        finally:
            native_release.set()
            with contextlib.suppress(BaseException):
                await first
            await recorder.finish_session()

        assert native_attempts == 1

    asyncio.run(run_case())


def test_dataset_recorder_start_session_runs_blocking_setup_off_event_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run_case() -> None:
        config = default_config()
        config["hal"]["mode"] = "mock"
        config["storage"]["datasetRoot"] = str(tmp_path / "datasets")
        to_thread_calls: list[str] = []

        class FakeSettings:
            def get_config(self) -> dict[str, object]:
                return config

        class CapturingTeleop:
            async def start(
                self,
                source: str = "recording",
                home_side: str | None = None,
                *,
                pre_home: bool = True,
            ) -> dict[str, object]:
                _ = (source, home_side, pre_home)
                return {}

            async def stop(self, source: str) -> None:
                _ = source

            def status(self) -> dict[str, object]:
                return {}

        class FakeWriterThread:
            def __init__(self, _recorder: object, _queue: object) -> None:
                self.alive = False

            def start(self) -> None:
                self.alive = True

            def join(self, timeout: float | None = None) -> None:
                _ = timeout
                self.alive = False

            def is_alive(self) -> bool:
                return self.alive

            def submit(self, _kind: str) -> Future[object]:
                future: Future[object] = Future()
                future.set_result(None)
                return future

        async def fake_to_thread(func: object, *args: object, **kwargs: object) -> object:
            to_thread_calls.append(getattr(func, "__name__", type(func).__name__))
            return func(*args, **kwargs)  # type: ignore[operator]

        recorder = DatasetRecorderService(
            FakeSettings(),
            SimpleNamespace(),
            SimpleNamespace(),
            SimpleNamespace(recording=False, episode_count=0, frame_count=0),
            SimpleNamespace(info=lambda *_args: None, warning=lambda *_args: None, error=lambda *_args: None),
            CapturingTeleop(),
        )
        monkeypatch.setattr(dataset_recorder_module, "LeRobotWriterThread", FakeWriterThread)
        monkeypatch.setattr(dataset_recorder_module.asyncio, "to_thread", fake_to_thread)
        monkeypatch.setattr(recorder, "_try_begin_native_dataset", lambda _config: asyncio.sleep(0, result=True))
        monkeypatch.setattr(recorder, "_write_appstation_info", lambda *_args: None)
        monkeypatch.setattr(recorder, "_next_episode_index", lambda _dataset_dir: 0)
        monkeypatch.setattr(recorder, "_native_writer_active", lambda: True)
        monkeypatch.setattr(recorder, "_start_sampler_tasks_locked", lambda: None)
        monkeypatch.setattr(recorder, "_record_loop", lambda: asyncio.sleep(0))
        monkeypatch.setattr(recorder, "_frame_assembler_loop", lambda: asyncio.sleep(0))
        monkeypatch.setattr(recorder, "_wait_for_episode_warmup", lambda: asyncio.sleep(0))
        monkeypatch.setattr(recorder, "_stop_assembler_task", lambda: asyncio.sleep(0))
        monkeypatch.setattr(recorder, "_stop_sampler_tasks", lambda: asyncio.sleep(0))
        monkeypatch.setattr(recorder, "_finalize_native_dataset", lambda: asyncio.sleep(0))
        monkeypatch.setattr(recorder, "_stop_writer_task", lambda: asyncio.sleep(0))

        try:
            await recorder.start_session("unit", "task")
        finally:
            await recorder.finish_session()

        assert to_thread_calls[:5] == ["get_config", "mkdir", "_dataset_resume_error", "<lambda>", "<lambda>"]

    asyncio.run(run_case())


def test_timed_ring_buffer_nearest_respects_skew_and_prunes() -> None:
    buffer = TimedRingBuffer(retention_s=1.0, maxlen=3)
    buffer.append(TimedSample("hal", 10.0, {"value": 10}))
    buffer.append(TimedSample("hal", 10.5, {"value": 11}))
    buffer.append(TimedSample("hal", 11.4, {"value": 12}))
    buffer.append(TimedSample("hal", 12.0, {"value": 13}))

    assert len(buffer) == 2
    assert buffer.nearest(11.95, 0.1).value == {"value": 13}
    assert buffer.nearest(11.0, 0.1) is None


def test_timed_ring_buffer_reports_settled_sample() -> None:
    buffer = TimedRingBuffer(retention_s=1.0, maxlen=4)
    buffer.append(TimedSample("hal", 10.0, {"value": 10}))
    buffer.append(TimedSample("hal", 10.5, {"value": 11}))

    assert buffer.has_at_or_after(10.25) is True
    assert buffer.has_at_or_after(10.75) is False


def test_dataset_recorder_collect_frame_uses_timed_buffers() -> None:
    source = (Path(__file__).resolve().parents[1] / "services" / "dataset_recorder.py").read_text(encoding="utf-8")

    assert "class TimedRingBuffer" in source
    assert "self._sampler_threads" in source
    assert "Thread(" in source
    assert "self._start_sampler_tasks_locked()" in source
    assert 'recorder._aligned_sample("hal", target_monotonic_s)' in source
    assert 'recorder._aligned_sample("force", target_monotonic_s)' in source
    assert "CAMERA_SOURCE_KEYS" in source


@pytest.mark.parametrize("source", ["hal", "omega", "force"])
def test_dataset_sampler_reuses_event_loop_and_closes_it_on_stop(source, monkeypatch) -> None:
    recorder = object.__new__(DatasetRecorderService)
    recorder._origin_move_lock = Lock()
    recorder._origin_move_closed = True
    loops = []
    recorder._session_active = True
    recorder._sampler_stop_event = Event()
    recorder._sampler_start_monotonic_s = time.monotonic()
    recorder._recording_config_snapshot = {"hal": {"mode": "real"}}
    recorder._source_sample_indices = {}
    recorder._sample_buffers = {}
    recorder.logs = SimpleNamespace(warning=lambda *_args: None)
    recorder._source_sample_rate_hz = lambda *_args: 100.0
    monkeypatch.setenv("APPSTATION_HAL_MODE", "real")

    async def read_state():
        loops.append(asyncio.get_running_loop())
        if len(loops) == 3:
            recorder._sampler_stop_event.set()
        return {"sides": {"left": {"healthy": True}, "right": {"healthy": True}}}

    async def timed_source(name, awaitable, target, **_kwargs):
        return TimedSample(name, target, await awaitable)

    recorder.hal = SimpleNamespace(motion_state=read_state, omega_state=read_state, force_state=read_state)
    recorder._timed_source = timed_source
    thread = Thread(target=recorder._sample_source_loop, args=(source,), daemon=True)
    thread.start()
    try:
        thread.join(2.0)
        assert not thread.is_alive()
        assert len(loops) == 3
        assert all(loop is loops[0] for loop in loops)
        assert loops[0].is_closed()
        assert len(recorder._sample_buffers[source]) == 3
    finally:
        recorder._sampler_stop_event.set()
        thread.join(1.0)


def test_dataset_sampler_pauses_hardware_sampling_between_episodes() -> None:
    recorder = object.__new__(DatasetRecorderService)
    sampled = Event()
    recorder._session_active = True
    recorder._recording = False
    recorder._samplers_paused = True
    recorder._sampler_stop_event = Event()
    recorder._sampler_start_monotonic_s = time.monotonic() - 0.1
    recorder._recording_config_snapshot = {"force": {"sampleHz": 100}}
    recorder._source_sample_indices = {"force": 0}
    recorder._sample_buffers = {"force": TimedRingBuffer()}
    recorder.logs = SimpleNamespace(warning=lambda *_args: None)
    recorder._source_sample_rate_hz = lambda _source, _config: 100.0

    def sample_once(source: str, _config: dict[str, object], target_s: float, **_kwargs) -> TimedSample:
        sampled.set()
        return TimedSample(source, target_s, {"ok": True})

    recorder._sample_source_once_sync = sample_once

    thread = Thread(target=recorder._sample_source_loop, args=("force",), daemon=True)
    thread.start()
    try:
        assert sampled.wait(0.05) is False
        recorder._samplers_paused = False
        assert sampled.wait(0.3) is True
    finally:
        recorder._sampler_stop_event.set()
        recorder._session_active = False
        thread.join(1.0)


def test_gripper_sampler_reports_errors_before_initial_epoch() -> None:
    recorder = object.__new__(DatasetRecorderService)
    warnings: list[str] = []
    recorder._session_active = True
    recorder._samplers_paused = False
    recorder._gripper_sampler_paused = False
    recorder._sampler_stop_event = Event()
    recorder._sampler_start_monotonic_s = time.monotonic()

    def broken_config() -> dict[str, object]:
        raise RuntimeError("recording config unavailable")

    def warn(_tag: str, message: str) -> None:
        warnings.append(message)
        recorder._sampler_stop_event.set()

    recorder._recording_config = broken_config
    recorder.logs = SimpleNamespace(warning=warn)
    thread = Thread(target=recorder._sample_source_loop, args=("gripper",), daemon=True)
    thread.start()
    thread.join(1.0)

    assert not thread.is_alive()
    assert warnings == ["gripper sampler recovered: recording config unavailable"]


def test_gripper_sampler_ignores_inflight_expiry_after_episode_stop() -> None:
    recorder = object.__new__(DatasetRecorderService)
    entered, release, reported = Event(), Event(), Event()
    warnings: list[str] = []
    calls: list[str] = []
    recorder._session_active = True
    recorder._samplers_paused = False
    recorder._gripper_sampler_paused = False
    recorder._sampler_stop_event = Event()
    recorder._sampler_start_monotonic_s = time.monotonic() - 0.1
    recorder._recording_config_snapshot = {"hal": {"mode": "real"}}
    recorder._source_sample_indices = {"gripper": 0}
    recorder._sample_buffers = {"gripper": TimedRingBuffer()}
    recorder._source_sample_rate_hz = lambda _source, _config: 100.0

    def warn(_tag: str, message: str) -> None:
        warnings.append(message)
        reported.set()

    def sample_once(_source: str, _config: dict[str, object], _target_s: float, **_kwargs) -> TimedSample:
        calls.append("read")
        entered.set()
        release.wait(1.0)
        raise RuntimeError("feedback expired")

    recorder.logs = SimpleNamespace(warning=warn)
    recorder._sample_source_once_sync = sample_once
    thread = Thread(target=recorder._sample_source_loop, args=("gripper",), daemon=True)
    thread.start()
    try:
        assert entered.wait(1.0)
        recorder._gripper_sampler_paused = True
        release.set()
        assert reported.wait(0.2) is False
        assert calls == ["read"]
        recorder._gripper_sampler_paused = False
        assert reported.wait(1.0)
        assert warnings == ["gripper sampler recovered: feedback expired"]
    finally:
        recorder._sampler_stop_event.set()
        recorder._session_active = False
        release.set()
        thread.join(1.0)


def test_dataset_recorder_record_loop_delegates_frame_assembly() -> None:
    source = (Path(__file__).resolve().parents[1] / "services" / "dataset_recorder.py").read_text(encoding="utf-8")
    record_loop_start = source.index("    async def _record_loop")
    assembler_loop_start = source.index("    async def _frame_assembler_loop", record_loop_start)
    collect_frame_start = source.index("    async def _collect_frame", assembler_loop_start)
    record_loop_source = source[record_loop_start:assembler_loop_start]
    assembler_loop_source = source[assembler_loop_start:collect_frame_start]

    assert "FrameAssemblyJob(" in record_loop_source
    assert "_enqueue_assembly_job(job)" in record_loop_source
    assert "_collect_frame(" not in record_loop_source
    assert "_collect_frame(" in assembler_loop_source
    assert "_enqueue_pending_frame(pending, job)" in assembler_loop_source


def test_dataset_recorder_enqueue_assembly_job_guards_episode_generation() -> None:
    async def run_case() -> None:
        recorder = object.__new__(DatasetRecorderService)
        recorder._lock = asyncio.Lock()
        recorder._recording = True
        recorder._episode_index = 2
        recorder._episode_generation = 3
        recorder._queued_episode_frames = 0
        recorder._last_telemetry_frame_update_s = 0.0
        recorder._assembly_queue = asyncio.Queue(maxsize=2)
        recorder.telemetry = SimpleNamespace(frame_count=0, recording=True)
        recorder._episode_late_frames = 0
        recorder._source_warnings = []
        recorder._native_error = ""

        stale = FrameAssemblyJob(2, 2, 0, 10.0, 1 / 30)
        current = FrameAssemblyJob(2, 3, 0, 10.0, 1 / 30)

        assert await recorder._enqueue_assembly_job(stale) is False
        assert recorder._assembly_queue.qsize() == 0
        assert await recorder._enqueue_assembly_job(current) is True
        assert recorder._queued_episode_frames == 1
        assert recorder._assembly_queue.get_nowait() == current

    asyncio.run(run_case())


def test_dataset_recorder_alignment_time_uses_warmup_plus_dataset_timestamp() -> None:
    recorder = object.__new__(DatasetRecorderService)
    recorder._record_fps_hz = 30
    recorder._sampler_start_monotonic_s = 100.0
    recorder._episode_start_monotonic_s = 100.5

    assert recorder._record_target_timestamp_s(0) == pytest.approx(100.5)
    assert recorder._record_target_timestamp_s(15) == pytest.approx(101.0)


@pytest.mark.parametrize("sample_age_ms", [0, 150, 400])
def test_episode_clock_pair_does_not_treat_cached_read_age_as_clock_offset(monkeypatch, sample_age_ms) -> None:
    recorder = object.__new__(DatasetRecorderService)
    recorder._real_hardware_mode = lambda config: True
    monkeypatch.setattr(dataset_recorder_module, "time", SimpleNamespace(monotonic=lambda: 1000., time=lambda: 2000.))

    async def motion_state():
        return {
            "timestamp_ms": 2_000_000 - sample_age_ms,
            "monotonic_s": 456. - sample_age_ms / 1000.,
        }

    recorder.hal = SimpleNamespace(motion_state=motion_state)
    sample_now, schedule_now = asyncio.run(recorder._episode_clock_pair({}))
    assert sample_now == pytest.approx(456.)
    assert schedule_now == 1000.


def test_dataset_recorder_begin_episode_uses_hal_clock_for_targets_and_python_clock_for_schedule() -> None:
    recorder = object.__new__(DatasetRecorderService)
    recorder.settings = SimpleNamespace(get_config=default_config)
    recorder._recording_config_snapshot = default_config()
    recorder._episode_generation = 0
    recorder._record_fps_hz = 30
    recorder._force_sample_hz = 200.0
    recorder._native_total_frames_cached = 12
    recorder._native_writer_active = lambda: True

    recorder._begin_episode_locked(sample_clock_now_s=456.0, schedule_now_s=1000.0)

    sample_start = 456.0 + dataset_recorder_module.SAMPLER_START_LEAD_S
    schedule_start = 1000.0 + dataset_recorder_module.SAMPLER_START_LEAD_S
    assert recorder._sampler_start_monotonic_s == pytest.approx(sample_start)
    assert recorder._sampler_schedule_start_s == pytest.approx(schedule_start)
    assert recorder._record_target_timestamp_s(0) == pytest.approx(
        sample_start + dataset_recorder_module.RECORDER_HARDWARE_WARMUP_S
    )
    assert recorder._record_schedule_timestamp_s(0) == pytest.approx(
        schedule_start + dataset_recorder_module.RECORDER_HARDWARE_WARMUP_S
    )


def test_dataset_recorder_frame_assembly_uses_default_alignment_delay() -> None:
    recorder = object.__new__(DatasetRecorderService)

    assert recorder._alignment_delay_s({"storage": {}}) == pytest.approx(0.1)
    assert recorder._frame_assembly_due_s(10.0, {"storage": {}}) == pytest.approx(10.1)


def test_dataset_recorder_waits_for_critical_source_settle_until_timeout() -> None:
    recorder = object.__new__(DatasetRecorderService)
    recorder._sample_buffers = {"hal": TimedRingBuffer()}
    recorder._source_warnings = []

    missing = asyncio.run(
        recorder._wait_for_critical_sources(
            {"storage": {"settleTimeoutMs": 0}},
            10.0,
            sources=("hal",),
        )
    )

    assert missing == {"hal"}
    assert recorder._source_warnings == ["hal settle timeout"]


def test_dataset_recorder_sample_buffer_covers_warmup_delay_jitter_and_lookback() -> None:
    recorder = object.__new__(DatasetRecorderService)
    recorder._record_fps_hz = 30

    retention = recorder._sample_buffer_retention_s(
        {
            "storage": {
                "recordFps": 30,
                "maxConsumerLatencyS": 2.0,
                "maxSampleJitterS": 0.2,
                "sampleLookbackWindowS": 0.3,
            }
        }
    )

    assert retention == pytest.approx(3.0)


def test_sample_history_is_bounded_by_assembly_not_encoded_write_backlog() -> None:
    recorder = object.__new__(DatasetRecorderService)
    recorder._record_fps_hz = 30
    recorder._force_sample_hz = 200
    config = default_config()
    config["storage"]["recordFps"] = 30
    config["cameras"]["fps"] = 30
    buffers = recorder._new_sample_buffers(config)
    expected = (
        dataset_recorder_module.ASSEMBLY_QUEUE_MAX_FRAMES / 30
        + dataset_recorder_module.WRITE_QUEUE_PUT_TIMEOUT_S
        + dataset_recorder_module.ASSEMBLY_QUEUE_PUT_TIMEOUT_S
        + dataset_recorder_module.RECORDER_HARDWARE_WARMUP_S
        + dataset_recorder_module.MAX_SAMPLE_JITTER_S
        + dataset_recorder_module.SAMPLE_LOOKBACK_WINDOW_S
    )
    assert buffers["camera_global"].retention_s == pytest.approx(expected)
    # 模拟长录制：采样历史在窗口填满后保持恒定，并保留组帧积压所需的旧帧。
    sizes = []
    for index in range(90 * 30):
        for source in ("camera_global", "camera_wrist_left", "camera_wrist_right"):
            buffers[source].append(TimedSample(source, index / 30, index))
        if index in (30 * 30 - 1, 60 * 30 - 1, 90 * 30 - 1):
            sizes.append(len(buffers["camera_global"]))
    assert max(sizes) - min(sizes) <= 1
    assert max(sizes) <= round(expected * 30) + 1
    target = 89.0 - dataset_recorder_module.ASSEMBLY_QUEUE_MAX_FRAMES / 30
    assert buffers["camera_global"].nearest(target, 0.001).value == round(target * 30)
    assert buffers["camera_global"].nearest(40.0, 0.001) is None


def test_dataset_recorder_source_sample_time_uses_source_frequency() -> None:
    recorder = object.__new__(DatasetRecorderService)
    recorder._record_fps_hz = 30
    recorder._force_sample_hz = 200.0

    assert recorder._source_sample_timestamp_s("force", 50, {"force": {"sampleHz": 200}}) == pytest.approx(0.25)
    assert recorder._source_sample_timestamp_s("camera_global", 10, {"cameras": {"fps": 25}}) == pytest.approx(0.4)
    assert recorder._source_sample_timestamp_s("hal", 100, {"motion": {"motionThreadHz": 1000}}) == pytest.approx(0.1)
    assert recorder._source_sample_timestamp_s(
        "omega",
        10,
        {"teleop": {"omegaSampleHz": 100}},
    ) == pytest.approx(0.1)


def test_dataset_recorder_uses_50ms_hal_timeout() -> None:
    recorder = object.__new__(DatasetRecorderService)

    assert recorder._source_timeout_s("hal") == pytest.approx(0.050)


def test_dataset_recorder_timed_source_records_timeout_drop() -> None:
    async def slow_source() -> dict[str, object]:
        await asyncio.sleep(0.08)
        return {}

    recorder = object.__new__(DatasetRecorderService)
    recorder._drop_counts = {"hal": 0}
    recorder._source_skews_ms = {"hal": []}
    recorder._source_elapsed_ms = {"hal": []}
    recorder._source_fail_streaks = {"hal": 0}
    recorder._source_warnings = []

    sample = asyncio.run(recorder._timed_source("hal", slow_source(), 2.5))

    assert sample.ok is False
    assert sample.monotonic_s == pytest.approx(2.5)
    assert sample.message == "hal timeout"
    assert recorder._drop_counts["hal"] == 1
    assert recorder._source_fail_streaks["hal"] == 1


def test_dataset_recorder_training_quality_tracks_active_side_and_gripper_protocol() -> None:
    recorder = object.__new__(DatasetRecorderService)
    recorder._episode_frames = 0
    recorder._record_fps_hz = 30
    recorder._max_force_left = 0.0
    recorder._max_force_right = 0.0
    recorder._reset_training_quality_tracking()

    for frame_index in range(60):
        state = [0.0] * 14
        action = [0.0] * 14
        state[7] = 100.0 + frame_index * 200.0
        action[7] = 100.0 + frame_index * 200.0
        state[6] = action[6] = 12.0
        state[13] = 26.0
        action[13] = 26.0 if frame_index < 30 else 1.02
        recorder._mark_frame_written({
            "observation.state": state,
            "action": action,
            "observation.force_left": [0.0] * 6,
            "observation.force_right": [0.0] * 6,
        })

    summary = recorder._training_quality_summary()

    assert summary["activeDatasetSides"] == ["right"]
    right = summary["sides"]["right"]
    assert right["hardwareSide"] == "left"
    assert right["startTranslationNormUm"] == 100.0
    assert right["startStateGripperMm"] == 26.0
    assert right["startActionGripperMm"] == 26.0
    assert right["firstSecondMinActionGripperMm"] == 26.0
    assert right["actionGripperMinMm"] == 1.02
    assert right["maxTranslationRangeUm"] == 11800.0


def _quality_episode_for_assessment(*, frames: int = 600, late: int = 20, right_start_action: float = 26.0) -> dict[str, object]:
    return {
        "frames": frames,
        "lateFrames": late,
        "cameraDrops": {"global": 2, "wrist_left": 2, "wrist_right": 2},
        "cameraMinFps": {"global": 29.8, "wrist_left": 29.8, "wrist_right": 29.8},
        "cameraWorkerFallbacks": [],
        "maxSkewMs": 100.0,
        "maxForceLeft": 0.1,
        "maxForceRight": 1.0,
        "warnings": ["force stale: 150", "max skew: 100.0ms"],
        "trainingQuality": {
            "activeDatasetSides": ["right"],
            "sides": {
                "right": {
                    "hardwareSide": "left",
                    "startTranslationNormUm": 120.0,
                    "startStateGripperMm": 26.0,
                    "startActionGripperMm": right_start_action,
                    "firstSecondMinActionGripperMm": 26.0,
                    "endStateGripperMm": 26.0,
                    "endActionGripperMm": 26.0,
                }
            },
        },
    }


def test_dataset_recorder_quality_assessment_accepts_clean_current_baseline() -> None:
    recorder = object.__new__(DatasetRecorderService)

    assessment = recorder._quality_assessment(_quality_episode_for_assessment())

    assert assessment["recommendation"] == "accept"
    assert assessment["lateRate"] == pytest.approx(20 / 600, abs=1e-6)
    assert assessment["reasons"] == []


def test_dataset_recorder_quality_assessment_reviews_local_camera_anomaly() -> None:
    recorder = object.__new__(DatasetRecorderService)
    episode = _quality_episode_for_assessment(frames=623, late=29)
    episode["cameraDrops"] = {"global": 13, "wrist_left": 5, "wrist_right": 8}

    assessment = recorder._quality_assessment(episode)

    assert assessment["recommendation"] == "review"
    assert any(reason["code"] == "camera_global" for reason in assessment["reasons"])


@pytest.mark.parametrize(
    ("frames", "late", "start_action", "expected_code"),
    [
        (664, 159, 26.0, "late_frames"),
        (661, 9, 21.263, "start_gripper_action"),
    ],
)
def test_dataset_recorder_quality_assessment_recommends_rerecord_for_known_bad_patterns(
    frames: int,
    late: int,
    start_action: float,
    expected_code: str,
) -> None:
    recorder = object.__new__(DatasetRecorderService)

    assessment = recorder._quality_assessment(
        _quality_episode_for_assessment(frames=frames, late=late, right_start_action=start_action)
    )

    assert assessment["recommendation"] == "rerecord"
    assert any(reason["code"] == expected_code for reason in assessment["reasons"])


def test_dataset_recorder_quality_warnings_summarize_source_latency() -> None:
    recorder = object.__new__(DatasetRecorderService)
    recorder._episode_late_frames = 0
    recorder._tick_skews_ms = []
    recorder._source_warnings = [
        "force skew 10.868ms",
        "force skew 13.509ms",
        "camera_global skew 40.0ms",
        "camera_global skew 42.0ms",
        "force failed: USB transfer failed",
    ]
    recorder._late_source_frames = {"force": 2, "camera_global": 2}
    recorder._source_skews_ms = {
        "force": [5.0, 10.868, 13.509],
        "camera_global": [30.0, 40.0, 42.0],
    }
    recorder._stale_counts = {"force": 0, "camera_global": 0}
    recorder._cache_counts = {"force": 0, "camera_global": 0}
    recorder._camera_drops = {"global": 0, "wrist_left": 0, "wrist_right": 0}

    warnings = recorder._quality_warnings()

    assert "force latency summary: samples=3 warnings=2 avg=9.792ms max=13.509ms" in warnings
    assert "camera_global latency summary: samples=3 warnings=2 avg=37.333ms max=42.0ms" in warnings
    assert "force failed: USB transfer failed" in warnings
    assert all("force skew" not in warning for warning in warnings)
    assert all("camera_global skew" not in warning for warning in warnings)


def test_dataset_recorder_quality_warnings_include_camera_fps_and_worker_fallback() -> None:
    recorder = object.__new__(DatasetRecorderService)
    recorder._episode_late_frames = 0
    recorder._tick_skews_ms = []
    recorder._source_warnings = []
    recorder._late_source_frames = {}
    recorder._source_skews_ms = {}
    recorder._stale_counts = {}
    recorder._cache_counts = {}
    recorder._camera_drops = {"global": 0, "wrist_left": 0, "wrist_right": 0}
    recorder._camera_min_fps = {"global": 29.8, "wrist_left": 24.1, "wrist_right": 19.7}
    recorder._camera_worker_fallbacks = {"wrist_right"}

    warnings = recorder._quality_warnings()

    assert "wrist_left camera low fps: 24.1Hz" in warnings
    assert "wrist_right camera low fps: 19.7Hz" in warnings
    assert "wrist_right camera worker fallback" in warnings


def test_dataset_recorder_source_timestamp_uses_assigned_sample_time() -> None:
    recorder = object.__new__(DatasetRecorderService)

    assert recorder._source_sample_monotonic({"dds_stamp_monotonic_ms": 1, "monotonic_s": 2.0}, 42.0) == 2.0


def test_dataset_recorder_source_timestamp_prefers_dds_steady_clock_time() -> None:
    recorder = object.__new__(DatasetRecorderService)

    assert recorder._source_sample_monotonic(
        {"dds_stamp_monotonic_ms": 456000, "received_monotonic_ms": 100250},
        42.0,
    ) == pytest.approx(456.0)
    assert recorder._source_sample_monotonic({"monotonicMs": 100250}, 42.0) == pytest.approx(100.25)
    assert recorder._source_sample_monotonic(SimpleNamespace(sample_monotonic_s=100.5), 42.0) == pytest.approx(100.5)
    assert recorder._source_sample_monotonic({"monotonic_s": 2.0}, 42.0) == pytest.approx(2.0)


def test_dataset_recorder_camera_frame_returns_capture_timestamp(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeCameras:
        def snapshot_frame_with_timestamp(self, _config: dict[str, object], _camera: str) -> tuple[str, float]:
            return ("rgb-frame", 125.25)

    class FakeHardware:
        cameras = FakeCameras()

    recorder = object.__new__(DatasetRecorderService)
    recorder.hardware = FakeHardware()
    monkeypatch.setattr(recorder, "_coerce_rgb_frame", lambda frame, _camera: frame)

    frame, sampled_at = recorder._camera_recording_frame_with_time({}, "global")

    assert frame == "rgb-frame"
    assert sampled_at == pytest.approx(125.25)


def test_dataset_recorder_gripper_source_uses_assigned_sample_time() -> None:
    class FakeTelemetry:
        def __init__(self) -> None:
            self.gripper_positions = [-1.0, -1.0]
            self.gripper_samples: dict[str, dict[str, object]] = {}
            self._last_gripper_sample_at = 0.0

        def refresh_gripper_positions(self, _config: dict[str, object], now: float) -> None:
            sample_at = now - 0.01
            sample_ms = int(sample_at * 1000)
            self.gripper_positions = [4.0, 5.0]
            self._last_gripper_sample_at = sample_at
            self.gripper_samples = {
                "left": {
                    "ok": True,
                    "positionMm": 4.0,
                    "readMs": 1.5,
                    "sampleHz": 30.0,
                    "tsMs": 1000,
                    "monotonicMs": sample_ms,
                    "message": "left ok",
                },
                "right": {
                    "ok": True,
                    "positionMm": 5.0,
                    "readMs": 1.7,
                    "sampleHz": 30.0,
                    "tsMs": 1001,
                    "monotonicMs": sample_ms,
                    "message": "right ok",
                },
            }

    recorder = object.__new__(DatasetRecorderService)
    recorder.telemetry = FakeTelemetry()
    recorder._drop_counts = {"gripper": 0}
    recorder._late_source_frames = {}
    recorder._source_skews_ms = {"gripper": []}
    recorder._source_elapsed_ms = {"gripper": []}
    recorder._source_fail_streaks = {"gripper": 0}
    recorder._source_warnings = []
    config = {"hal": {"mode": "real"}, "gripper": {"sampleHz": 30, "sampleStaleMs": 500}}

    sample = recorder._gripper_source_sync(config, 3.5)

    assert sample.ok is True
    assert sample.value == [4.0, 5.0]
    assert sample.monotonic_s > 3.5


def test_dataset_recorder_native_gripper_prefers_direct_monotonic_measurement_time() -> None:
    recorder = object.__new__(DatasetRecorderService)
    recorder._participation = None
    native_status = {
        "dds_stamp_monotonic_ms": 500000.0,
        "grippers": {
            "left": {"positionMm": 12.0, "positionSampleMonotonicMs": 499920.0},
            "right": {"positionMm": 13.0, "positionSampleMonotonicMs": 499930.0},
        },
    }

    sample = recorder._latest_native_gripper_sample({}, native_status=native_status)

    assert sample is not None
    positions, sampled_at = sample
    assert positions == (12.0, 13.0)
    assert sampled_at == pytest.approx(499.92)


def test_native_preflight_does_not_import_lerobot_record_script() -> None:
    source = (Path(__file__).resolve().parents[1] / "services" / "dataset_recorder.py").read_text(encoding="utf-8")

    assert "lerobot.scripts.lerobot_record" not in source
    assert "lerobot.datasets.lerobot_dataset" in source


def test_native_preflight_keeps_event_loop_responsive(monkeypatch) -> None:
    async def run_case() -> None:
        recorder = object.__new__(DatasetRecorderService)
        heartbeat = Event()
        observed = []

        def preflight() -> str:
            observed.append(heartbeat.wait(0.3))
            return "missing test dependency"

        monkeypatch.setattr(recorder, "_native_recording_requested", lambda: True)
        monkeypatch.setattr(recorder, "_native_preflight", preflight)
        asyncio.get_running_loop().call_later(0.02, heartbeat.set)
        assert not await recorder._try_begin_native_dataset({})
        assert observed == [True], "依赖预检阻塞了心跳事件循环"
        assert recorder._native_error == "missing test dependency"

    asyncio.run(run_case())


def test_dataset_recorder_falls_back_when_native_lerobot_unavailable(monkeypatch) -> None:
    recorder = object.__new__(DatasetRecorderService)
    monkeypatch.setattr(recorder, "_native_imports", lambda: None)

    assert recorder._native_preflight() == "lerobot[dataset] is not installed in backend runtime"


def test_dataset_recorder_samples_current_force_without_window(monkeypatch) -> None:
    class FakeForce:
        def __init__(self) -> None:
            self.sample_calls = 0
            self.window_calls = 0

        def sample(self, _config: dict[str, object]) -> object:
            self.sample_calls += 1
            return {"ok": True, "left": [1.0] * 6, "right": [2.0] * 6}

        def sample_window(self, _config: dict[str, object], _samples: int) -> object:
            self.window_calls += 1
            return {"ok": True, "left": [0.0] * 6, "right": [0.0] * 6}

    class FakeHardware:
        def __init__(self) -> None:
            self.force = FakeForce()

    recorder = object.__new__(DatasetRecorderService)
    recorder.hardware = FakeHardware()
    monkeypatch.setenv("APPSTATION_HAL_MODE", "real")

    result = recorder._sample_force_source_sync(
        {"hal": {"mode": "real"}, "force": {"source": "nidaq"}},
        1.0,
    )

    assert result.value == {"ok": True, "left": [1.0] * 6, "right": [2.0] * 6}
    assert recorder.hardware.force.sample_calls == 1
    assert recorder.hardware.force.window_calls == 0


def test_dataset_recorder_samples_hkvl_force_from_hal_without_nidaq(monkeypatch) -> None:
    class FakeHal:
        async def force_state(self) -> dict[str, object]:
            return {
                "source": "hkvl_serial",
                "left": [1.0] * 6,
                "right": [2.0] * 6,
                "monotonic_s": 2.5,
                "sides": {
                    "left": {"healthy": True},
                    "right": {"healthy": True},
                },
            }

    class ForbiddenForce:
        def sample(self, _config: dict[str, object]) -> object:
            raise AssertionError("HKVL recording must not sample NI-DAQ")

    recorder = object.__new__(DatasetRecorderService)
    recorder.hal = FakeHal()
    recorder.hardware = SimpleNamespace(force=ForbiddenForce())
    recorder._latest_force_state = {}
    monkeypatch.setenv("APPSTATION_HAL_MODE", "real")

    result = recorder._sample_force_source_sync(
        {"hal": {"mode": "real"}, "force": {"source": "hkvl_serial"}},
        2.0,
    )

    assert result.ok is True
    assert result.monotonic_s == 2.5
    assert result.value["left"] == [1.0] * 6
    assert recorder._latest_force_state["right"] == [2.0] * 6


def test_dataset_recorder_appstation_info_records_hkvl_configuration_and_tare(
    tmp_path: Path,
) -> None:
    recorder = object.__new__(DatasetRecorderService)
    recorder._dataset_name = "unit"
    recorder._native_use_videos = False
    recorder._record_fps_hz = 30
    recorder._force_sample_hz = 200.0
    recorder._latest_force_state = {
        "sides": {
            "left": {
                "axisSign": [-1.0, 1.0, -1.0, 1.0, -1.0, -1.0],
                "tareBias": [-0.1, 0.2, -0.3, 0.4, -0.5, -0.6],
                "sensorTareBias": [0.1, 0.2, 0.3, 0.4, 0.5, 0.6],
            },
            "right": {
                "axisSign": [-1.0, -1.0, -1.0, 1.0, 1.0, 1.0],
                "tareBias": [-0.2, -0.2, -0.2, 0.2, 0.2, 0.2],
                "sensorTareBias": [0.2] * 6,
            },
        },
        "calibration": {
            "state": "ready",
            "progress": 100,
            "completedAtUnixMs": 1770000000000,
            "sides": {
                "left": {
                    "preMean": [1.0] * 6,
                    "prePeakToPeak": [0.01] * 6,
                    "residualMean": [0.001] * 6,
                },
                "right": {
                    "preMean": [2.0] * 6,
                    "prePeakToPeak": [0.02] * 6,
                    "residualMean": [0.002] * 6,
                },
            },
        },
        "compliance": {
            "enabled": True,
            "left": {
                "requestedUm": [1.0, -2.0],
                "actualUm": [0.8, -1.5],
                "cumulativeOffsetUm": [5.0, -4.0],
                "clipReason": ["motion_limit", ""],
            },
        },
    }
    config = default_config()
    config["force"]["source"] = "hkvl_serial"
    dataset_dir = tmp_path / "dataset"

    recorder._write_appstation_info(dataset_dir, config)

    payload = json.loads(
        (dataset_dir / "meta" / "appstation_info.json").read_text(encoding="utf-8")
    )
    force = payload["hardware"]["force"]
    assert force["source"] == "hkvl_serial"
    assert force["serial"]["leftPort"] == "COM15"
    assert force["serial"]["rightPort"] == "COM14"
    assert force["protocol"] == "hkvl_active_v1"
    assert force["axisSign"]["left"] == [-1.0, 1.0, -1.0, 1.0, -1.0, -1.0]
    assert force["axisSign"]["right"] == [-1.0, -1.0, -1.0, 1.0, 1.0, 1.0]
    assert force["tareBias"]["left"] == [-0.1, 0.2, -0.3, 0.4, -0.5, -0.6]
    assert force["tareBias"]["right"] == [-0.2, -0.2, -0.2, 0.2, 0.2, 0.2]
    assert force["sensorTareBias"]["left"] == [0.1, 0.2, 0.3, 0.4, 0.5, 0.6]
    assert force["sensorTareBias"]["right"] == [0.2] * 6
    assert force["calibration"]["state"] == "ready"
    assert force["calibration"]["completedAtUnixMs"] == 1770000000000
    assert force["calibration"]["sides"]["left"]["residualMean"] == [0.001] * 6
    assert force["compliance"] == config["force"]["compliance"]
    assert force["runtimeCompliance"]["left"]["actualUm"] == [0.8, -1.5]
    assert force["runtimeCompliance"]["left"]["clipReason"] == ["motion_limit", ""]


def test_dataset_recorder_composes_14d_state_and_absolute_action() -> None:
    class FakeTeleop:
        def status(self, _config: dict[str, object] | None = None) -> dict[str, object]:
            return {
                "lastAction": {
                    "ts": int(time.time() * 1000),
                    "deltaVector": [10.0, 0.0, 0.0, 0.5, 0.0, 0.0, -20.0, 0.0, 0.0, 0.0, 0.0, -0.1],
                }
            }

    recorder = object.__new__(DatasetRecorderService)
    recorder.teleop = FakeTeleop()
    state = recorder._compose_observation_state(
        [1, 2, 3, 0.1, 0.2, 0.3, 7, 8, 9, 0.4, 0.5, 0.6],
        [4.5, 5.5],
    )

    assert state == [7, 8, 9, 400.0, 500.0, 600.0, 5.5, 1, 2, 3, 100.0, 200.0, 300.0, 4.5]
    assert recorder._latest_action_vector(
        state,
        {"hal": {"mode": "mock"}, "gripper": {"targetLeftMm": 6.0, "targetRightMm": 7.0}},
    ) == [-13, 8, 9, 400.0, 500.0, 500.0, 7.0, 11, 2, 3, 600.0, 200.0, 300.0, 6.0]


def test_dataset_recorder_action_status_reuses_frozen_recording_config() -> None:
    recorder = object.__new__(DatasetRecorderService)
    config = {"hal": {"mode": "real"}}
    calls: list[dict[str, object]] = []
    recorder._recording_config_snapshot = config
    recorder.settings = SimpleNamespace(get_config=lambda: pytest.fail("config.json reloaded during frame assembly"))
    recorder.teleop = SimpleNamespace(status=lambda passed_config: calls.append(passed_config) or {"nativeStatus": {}})

    assert recorder._recording_action_status() == {"nativeStatus": {}}
    assert calls == [config]


def test_dataset_recorder_uses_native_gripper_targets_for_action() -> None:
    class FakeTeleop:
        def status(self, _config: dict[str, object] | None = None) -> dict[str, object]:
            return {
                "lastAction": {
                    "ts": int(time.time() * 1000),
                    "deltaVector": [0.0] * 12,
                },
                "nativeStatus": {
                    "gripperTargets": [8.0, 9.0],
                },
            }

    recorder = object.__new__(DatasetRecorderService)
    recorder.teleop = FakeTeleop()

    assert recorder._latest_action_vector(
        [0.0] * 14,
        {"gripper": {"targetLeftMm": 1.0, "targetRightMm": 2.0}},
    )[6::7] == [9.0, 8.0]


def test_dataset_recorder_real_hal_native_action_ignores_config_targets_when_native_targets_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeTeleop:
        def status(self, _config: dict[str, object] | None = None) -> dict[str, object]:
            return {
                "lastAction": {
                    "ts": int(time.time() * 1000),
                    "deltaVector": [0.0] * 12,
                },
                "nativeStatus": {},
            }

    recorder = object.__new__(DatasetRecorderService)
    recorder.teleop = FakeTeleop()
    monkeypatch.delenv("APPSTATION_HAL_MODE", raising=False)

    state = [0.0] * 14
    state[6] = 12.3373
    state[13] = 25.1843

    assert recorder._latest_action_vector(
        state,
        {
            "hal": {"mode": "real"},
            "teleop": {"engine": "hal_native"},
            "gripper": {"targetLeftMm": 13.0, "targetRightMm": 13.0},
        },
    )[6::7] == pytest.approx([12.3373, 25.1843])


def test_dataset_recorder_uses_native_gripper_positions_for_observation() -> None:
    class FakeTeleop:
        def status(self) -> dict[str, object]:
            return {
                "nativeStatus": {
                    "grippers": {
                        "left": {"positionMm": 3.25, "targetMm": 8.0},
                        "right": {"positionMm": 4.5, "targetMm": 9.0},
                    },
                },
            }

    recorder = object.__new__(DatasetRecorderService)
    recorder.teleop = FakeTeleop()
    recorder._drop_counts = {"gripper": 0}
    recorder._late_source_frames = {}
    recorder._source_skews_ms = {"gripper": []}
    recorder._source_elapsed_ms = {"gripper": []}
    recorder._source_fail_streaks = {"gripper": 0}
    recorder._source_warnings = []

    sample = recorder._gripper_source_sync(
        {"hal": {"mode": "real"}, "teleop": {"engine": "hal_native"}},
        10.0,
    )

    assert sample.ok is True
    assert sample.value == [3.25, 4.5]


def test_dataset_recorder_native_gripper_positions_use_native_status_steady_clock() -> None:
    class FakeTeleop:
        def status(self) -> dict[str, object]:
            return {
                "nativeStatus": {
                    "dds_stamp_monotonic_ms": 456000,
                    "grippers": {
                        "left": {"positionMm": 3.25, "targetMm": 8.0},
                        "right": {"positionMm": 4.5, "targetMm": 9.0},
                    },
                },
            }

    recorder = object.__new__(DatasetRecorderService)
    recorder.teleop = FakeTeleop()

    sample = recorder._gripper_source_sync(
        {"hal": {"mode": "real"}, "teleop": {"engine": "hal_native"}},
        456.0,
        record_quality=False,
    )

    assert sample.ok is True
    assert sample.monotonic_s == pytest.approx(456.0)
    assert sample.value == [3.25, 4.5]


def test_dataset_recorder_real_hal_native_gripper_observation_reuses_native_position_when_status_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeTeleop:
        def __init__(self) -> None:
            self.calls = 0

        def status(self) -> dict[str, object]:
            self.calls += 1
            if self.calls == 1:
                return {
                    "nativeStatus": {
                        "dds_stamp_monotonic_ms": 10000,
                        "grippers": {
                            "left": {"positionMm": 12.3373},
                            "right": {"positionMm": 25.1843},
                        },
                    },
                }
            return {"nativeStatus": {}}

    class FakeTelemetry:
        def __init__(self) -> None:
            self.gripper_positions = [13.0, 13.0]
            self._last_gripper_sample_at = time.monotonic()

        def refresh_gripper_positions(self, _config: dict[str, object], now: float) -> None:
            self.gripper_positions = [13.0, 13.0]
            self._last_gripper_sample_at = now

    recorder = object.__new__(DatasetRecorderService)
    recorder.teleop = FakeTeleop()
    recorder.telemetry = FakeTelemetry()
    monkeypatch.delenv("APPSTATION_HAL_MODE", raising=False)
    config = {"hal": {"mode": "real"}, "teleop": {"engine": "hal_native"}}

    first = recorder._gripper_source_sync(config, 10.0, record_quality=False)
    second = recorder._gripper_source_sync(config, 10.1, record_quality=False)

    assert first.value == [12.3373, 25.1843]
    assert second.value == [12.3373, 25.1843]
    assert second.ok is False
    assert second.stale is True


def test_dataset_recorder_action_vector_uses_last_action_before_target() -> None:
    class FakeTeleop:
        def status(self, _config: dict[str, object] | None = None) -> dict[str, object]:
            return {
                "lastAction": {
                    "ts": int(time.time() * 1000),
                    "monotonic_s": 10.2,
                    "deltaVector": [99.0] * 12,
                },
                "actionHistory": [
                    {
                        "ts": int(time.time() * 1000),
                        "monotonic_s": 9.9,
                        "deltaVector": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                    },
                    {
                        "ts": int(time.time() * 1000),
                        "monotonic_s": 10.2,
                        "deltaVector": [99.0] * 12,
                    },
                ],
            }

    recorder = object.__new__(DatasetRecorderService)
    recorder.teleop = FakeTeleop()

    assert recorder._latest_action_vector([0.0] * 14, {}, 10.0) == [
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        1.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
    ]


def test_dataset_recorder_action_vector_uses_hal_steady_clock_over_host_monotonic() -> None:
    class FakeTeleop:
        def status(self, _config: dict[str, object] | None = None) -> dict[str, object]:
            return {
                "lastAction": {
                    "ts": int(time.time() * 1000),
                    "host_monotonic_s": 456.0,
                    "monotonicMs": 9900,
                    "monotonic_s": 9.9,
                    "deltaVector": [2.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                },
                "actionHistory": [
                    {
                        "ts": int(time.time() * 1000),
                        "host_monotonic_s": 456.0,
                        "monotonicMs": 9900,
                        "monotonic_s": 9.9,
                        "deltaVector": [2.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                    }
                ],
            }

    recorder = object.__new__(DatasetRecorderService)
    recorder.teleop = FakeTeleop()

    assert recorder._latest_action_vector([0.0] * 14, {}, 10.0) == [
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        2.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
    ]


def test_dataset_recorder_action_vector_combines_latest_action_per_side() -> None:
    class FakeTeleop:
        def status(self, _config: dict[str, object] | None = None) -> dict[str, object]:
            return {
                "lastAction": {
                    "ts": int(time.time() * 1000),
                    "monotonic_s": 10.2,
                    "side": "left",
                    "deltaVector": [99.0] * 12,
                },
                "actionHistory": [
                    {
                        "ts": int(time.time() * 1000),
                        "monotonic_s": 9.90,
                        "side": "right",
                        "deltaVector": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 10.0, 0.0, 0.0, 0.25, 0.0, 0.0],
                    },
                    {
                        "ts": int(time.time() * 1000),
                        "monotonic_s": 9.95,
                        "side": "left",
                        "deltaVector": [5.0, 0.0, 0.0, 0.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                    },
                ],
            }

    recorder = object.__new__(DatasetRecorderService)
    recorder.teleop = FakeTeleop()

    assert recorder._latest_action_vector([0.0] * 14, {}, 10.0) == [
        10.0,
        0.0,
        0.0,
        250.0,
        0.0,
        0.0,
        0.0,
        5.0,
        0.0,
        0.0,
        500.0,
        0.0,
        0.0,
        0.0,
    ]


def test_dataset_recorder_applies_work_origin_pulse_conversion() -> None:
    recorder = object.__new__(DatasetRecorderService)
    origin = {
        "leftValid": True,
        "rightValid": False,
        "leftPulse": [100.0, -200.0, 300.0, 0.0, 0.0, 0.0],
        "rightPulse": [0.0] * 6,
    }
    pulses = [
        -8900.0,
        -10200.0,
        -9700.0,
        1666.666667,
        2500.0,
        3333.333333,
        10.0,
        20.0,
        30.0,
        40.0,
        50.0,
        60.0,
    ]

    relative = recorder._recording_motion_positions({"motion": {"origin": origin}}, [42.0] * 12, pulses)

    assert relative[:4] == [1800.0, -2000.0, 1000.0, 1.0]
    assert relative[6] == 42.0


def test_frame_assembler_swaps_all_left_right_numeric_channels_but_not_cameras() -> None:
    class FakeTeleop:
        def status(self, _config: dict[str, object] | None = None) -> dict[str, object]:
            return {
                "lastAction": {
                    "monotonic_s": 10.0,
                    "deltaVector": [10.0, 0.0, 0.0, 0.5, 0.0, 0.0, -20.0, 0.0, 0.0, 0.0, 0.0, -0.1],
                }
            }

    recorder = object.__new__(DatasetRecorderService)
    recorder.teleop = FakeTeleop()
    recorder.telemetry = SimpleNamespace(
        motion_positions=[0.0] * 12,
        force_left=[0.0] * 6,
        force_right=[0.0] * 6,
        gripper_positions=[0.0, 0.0],
    )
    recorder._last_motion_pulses = [0.0] * 12
    recorder._record_fps_hz = 30
    recorder._episode_index = 0
    recorder._recording_motion_positions = lambda _config, positions, _pulses: list(positions)
    recorder._force_values_from_sample = lambda _sample: (
        [31.0, 32.0, 33.0, 34.0, 35.0, 36.0],
        [41.0, 42.0, 43.0, 44.0, 45.0, 46.0],
    )

    def aligned_sample(source: str, target_s: float) -> TimedSample:
        if source == "hal":
            return TimedSample(
                source,
                target_s,
                {
                    "positions": [1, 2, 3, 0.1, 0.2, 0.3, 7, 8, 9, 0.4, 0.5, 0.6],
                    "pulses": [float(value) for value in range(101, 113)],
                },
            )
        if source == "force":
            return TimedSample(source, target_s, object())
        if source == "gripper":
            return TimedSample(source, target_s, [4.5, 5.5])
        if source.startswith("camera_"):
            return TimedSample(source, target_s, f"image-{source}")
        return TimedSample(source, target_s, None)

    recorder._aligned_sample = aligned_sample

    frame = FrameAssembler(recorder).assemble(
        {
            "hal": {"mode": "simulation"},
            "gripper": {"targetLeftMm": 6.0, "targetRightMm": 7.0},
        },
        10.0,
        0,
    )

    assert frame["observation.state"] == [
        7,
        8,
        9,
        400.0,
        500.0,
        600.0,
        5.5,
        1,
        2,
        3,
        100.0,
        200.0,
        300.0,
        4.5,
    ]
    assert frame["action"] == [
        -13,
        8,
        9,
        400.0,
        500.0,
        500.0,
        7.0,
        11,
        2,
        3,
        600.0,
        200.0,
        300.0,
        6.0,
    ]
    assert frame["observation.pulses"] == [
        107.0,
        108.0,
        109.0,
        110.0,
        111.0,
        112.0,
        101.0,
        102.0,
        103.0,
        104.0,
        105.0,
        106.0,
    ]
    assert frame["observation.force_left"] == [41.0, 42.0, 43.0, 44.0, 45.0, 46.0]
    assert frame["observation.force_right"] == [31.0, 32.0, 33.0, 34.0, 35.0, 36.0]
    assert frame["images"] == {
        "observation.images.global": "image-camera_global",
        "observation.images.wrist_left": "image-camera_wrist_left",
        "observation.images.wrist_right": "image-camera_wrist_right",
    }
