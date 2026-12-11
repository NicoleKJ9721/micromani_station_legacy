# 阅读导航 03｜后端契约与配置
# 职责：生成结构化事件、操作编号与配置哈希；维护内存日志和会话日志文件。
# 先看：now_ms → monotonic_ms → default_session_id → stable_config_hash。
# 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。

from __future__ import annotations

import atexit
import hashlib
import json
import queue
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from backend.core.schemas import LogChannel, LogEntry, LogLevel

LOG_SCHEMA_VERSION = "e2e-diagnostics-v1"


def now_ms() -> int:
    return int(time.time() * 1000)


def monotonic_ms() -> int:
    return int(time.monotonic() * 1000)


def default_session_id() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def stable_config_hash(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:12]


def _format_log_value(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return f"{value:g}" if isinstance(value, float) else str(value)
    if isinstance(value, str):
        if value == "":
            return '""'
        if any(ch.isspace() for ch in value) or '"' in value or "\\" in value:
            return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
        return value
    if isinstance(value, Mapping):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return "[" + ",".join(_format_log_value(item) for item in value) + "]"
    return _format_log_value(str(value))


class LogService:
    def __init__(
        self,
        max_entries: int = 5000,
        *,
        clock_ms: Callable[[], int] = now_ms,
        monotonic_ms: Callable[[], int] = monotonic_ms,
        session_id: str | None = None,
        emit_startup: bool = True,
        log_file_path: str | Path | None = None,
        max_log_files: int = 50,
        max_log_total_bytes: int = 256 * 1024 * 1024,
    ) -> None:
        self._lock = threading.Lock()
        self._max_entries = max_entries
        self._entries: deque[LogEntry] = deque(maxlen=max_entries)
        self._cursor = 0
        self._clock_ms = clock_ms
        self._monotonic_ms = monotonic_ms
        self.session_id = session_id or default_session_id()
        self._log_file_path = Path(log_file_path) if log_file_path is not None else None
        # 写盘交给后台线程：事件循环和采集线程只入队，避免一次慢 I/O 卡住录制组帧。
        self._file_queue: queue.Queue[str] = queue.Queue()
        self._file_thread: threading.Thread | None = None
        if self._log_file_path is not None:
            self._log_file_path.parent.mkdir(parents=True, exist_ok=True)
            self._log_file_path.touch(exist_ok=True)
            self._prune_log_files(max_log_files, max_log_total_bytes)
            self._file_thread = threading.Thread(target=self._file_writer, name="log-file-writer", daemon=True)
            self._file_thread.start()
            atexit.register(self.flush)
        self._op_counters: defaultdict[str, int] = defaultdict(int)
        self._last_rate_log_ms: dict[str, int] = {}
        if emit_startup:
            self.info("[BACKEND]", "Hardware backend initialized")

    def _prune_log_files(self, max_log_files: int, max_log_total_bytes: int) -> None:
        if self._log_file_path is None or (max_log_files <= 0 and max_log_total_bytes <= 0):
            return
        log_dir = self._log_file_path.parent
        current = self._log_file_path.resolve()
        # 当前会话日志始终保留并计入文件数上限，其余旧日志按纳秒修改时间由新到旧裁剪。
        all_files = [path for path in log_dir.glob("appstation-m0-*.log") if path.is_file()]
        current_files = [path for path in all_files if path.resolve() == current]
        other_files = sorted(
            (path for path in all_files if path.resolve() != current),
            key=lambda path: path.stat().st_mtime_ns,
            reverse=True,
        )
        other_limit = max(0, max_log_files - len(current_files)) if max_log_files > 0 else len(other_files)
        kept: list[Path] = list(current_files)
        for index, path in enumerate(other_files):
            if max_log_files > 0 and index >= other_limit:
                try:
                    path.unlink()
                except OSError:
                    pass
                continue
            kept.append(path)
        if max_log_total_bytes <= 0:
            return
        total_bytes = sum(path.stat().st_size for path in kept if path.exists())
        for path in reversed(kept):
            if total_bytes <= max_log_total_bytes:
                break
            if path.resolve() == current:
                continue
            try:
                size = path.stat().st_size
                path.unlink()
                total_bytes -= size
            except OSError:
                pass

    def append(self, channel: LogChannel, level: LogLevel, msg: str) -> LogEntry:
        with self._lock:
            self._cursor += 1
            entry = LogEntry(id=self._cursor, ts=self._clock_ms(), channel=channel, level=level, msg=msg)
            self._entries.append(entry)
            if self._log_file_path is not None:
                self._file_queue.put(f"{entry.ts} {entry.channel} {entry.level} {entry.msg}\n")
            return entry

    def _file_writer(self) -> None:
        """后台线程：文件保持打开，按批写入并刷新；写失败时下一批重新打开。"""
        assert self._log_file_path is not None
        handle = None
        while True:
            batch = [self._file_queue.get()]
            while True:
                try:
                    batch.append(self._file_queue.get_nowait())
                except queue.Empty:
                    break
            try:
                if handle is None:
                    handle = self._log_file_path.open("a", encoding="utf-8")
                handle.write("".join(batch))
                handle.flush()
            except OSError:
                if handle is not None:
                    try:
                        handle.close()
                    except OSError:
                        pass
                handle = None
            finally:
                for _ in batch:
                    self._file_queue.task_done()

    def flush(self, timeout_s: float = 2.0) -> bool:
        """等待已入队的日志写入文件；返回是否在时限内写完。"""
        deadline = time.monotonic() + timeout_s
        while self._file_queue.unfinished_tasks:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.002)
        return True

    def event(
        self,
        log_channel: LogChannel,
        level: LogLevel,
        event: str,
        *,
        component: str,
        op_id: str | None = None,
        rate_key: str | None = None,
        rate_ms: int | None = None,
        **fields: Any,
    ) -> LogEntry | None:
        with self._lock:
            mono = self._monotonic_ms()
            if rate_key is not None and rate_ms is not None:
                last = self._last_rate_log_ms.get(rate_key)
                if last is not None and mono - last < rate_ms:
                    return None
                self._last_rate_log_ms[rate_key] = mono
            seq = self._cursor + 1
            base_fields: dict[str, Any] = {
                "component": component,
                "event": event,
                "seq": seq,
                "monoMs": mono,
                "session_id": self.session_id,
                "op_id": op_id or "-",
            }
            base_fields.update(fields)
            message = " ".join(f"{key}={_format_log_value(value)}" for key, value in base_fields.items())
            self._cursor = seq
            entry = LogEntry(id=self._cursor, ts=self._clock_ms(), channel=log_channel, level=level, msg=message)
            self._entries.append(entry)
            if self._log_file_path is not None:
                self._file_queue.put(f"{entry.ts} {entry.channel} {entry.level} {entry.msg}\n")
            return entry

    def new_op_id(self, prefix: str) -> str:
        with self._lock:
            self._op_counters[prefix] += 1
            return f"{prefix}_{self._op_counters[prefix]}"

    def info(self, channel: LogChannel, msg: str) -> LogEntry:
        return self.append(channel, "INFO", msg)

    def debug(self, channel: LogChannel, msg: str) -> LogEntry:
        return self.append(channel, "DEBUG", msg)

    def warning(self, channel: LogChannel, msg: str) -> LogEntry:
        return self.append(channel, "WARNING", msg)

    def error(self, channel: LogChannel, msg: str) -> LogEntry:
        return self.append(channel, "ERROR", msg)

    def entries_after(self, last_id: int) -> list[LogEntry]:
        with self._lock:
            return [entry for entry in self._entries if entry.id > last_id]

    def list_entries(self) -> list[LogEntry]:
        with self._lock:
            return list(self._entries)


@dataclass
class _PollingFailure:
    channel: LogChannel
    message: str
    last_report_ms: int
    repeats: int = 0
    total: int = 1


class PollingErrorLog:
    """仅合并轮询重复错误，保留首次、内容变更、重复次数及恢复记录。"""

    def __init__(self, logs: LogService, *, interval_ms: int = 5000) -> None:
        self._logs = logs
        self._interval_ms = interval_ms
        self._failures: dict[str, _PollingFailure] = {}

    def failed(self, key: str, channel: LogChannel, message: str) -> None:
        now = self._logs._monotonic_ms()
        previous = self._failures.get(key)
        if previous is None or (previous.channel, previous.message) != (channel, message):
            if previous is not None:
                self._flush(previous)
            self._logs.error(channel, message)
            self._failures[key] = _PollingFailure(channel, message, now)
            return
        previous.repeats += 1
        previous.total += 1
        if now - previous.last_report_ms >= self._interval_ms:
            self._flush(previous)
            previous.last_report_ms = now

    def recovered(self, key: str) -> None:
        previous = self._failures.pop(key, None)
        if previous is not None:
            self._flush(previous)
            self._logs.info(previous.channel, f"{key} recovered; failures={previous.total}")

    def flush(self) -> None:
        for failure in self._failures.values():
            self._flush(failure)

    def _flush(self, failure: _PollingFailure) -> None:
        if failure.repeats:
            self._logs.error(
                failure.channel,
                f"{failure.message} [repeated={failure.repeats} total={failure.total}]",
            )
            failure.repeats = 0
