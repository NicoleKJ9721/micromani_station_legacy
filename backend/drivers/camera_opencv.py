# 阅读导航 04｜后端业务与采集
# 职责：管理相机身份绑定、OpenCV 采集、编码与最新帧缓存；可使用子进程隔离阻塞驱动。
# 先看：CameraProbeResult → CameraFrameSnapshot → OpenCVCameraDriver。
# 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。

"""OpenCV camera access with process isolation for fragile capture backends.

Several Windows camera drivers can block or crash inside OpenCV. The driver
keeps the public snapshot API synchronous while optionally moving capture into
a child process and caching recent frames for the recorder.
"""

from __future__ import annotations

import base64
import json
import os
import queue
import re
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from importlib import import_module
from threading import Event, Lock, Thread, current_thread
from typing import Any, cast

from backend.core.camera_rectification import LensGeometry, lens_geometry
from backend.core.camera_roles import (
    MICROSCOPE_FPS,
    MICROSCOPE_ROI_KEY,
    MICROSCOPE_SIZE,
    active_camera_keys,
    extract_microscope_roi,
    microscope_capture_fps,
    microscope_mode_matches,
    microscope_roi_geometry,
)
from backend.core.schemas import CameraTelemetry, ConnectionState

# CAMERA_CAPTURE_SIZES: dict[str, tuple[int, int]] = {
#     "global": (1920, 1080),
#     "wrist_left": (1920, 1080),
#     "wrist_right": (1920, 1080),
# }

# 三路相机默认采集分辨率
CAMERA_CAPTURE_SIZES: dict[str, tuple[int, int]] = {
    "global": (640, 480),
    "wrist_left": (640, 480),
    "wrist_right": (640, 480),
    "microscope": MICROSCOPE_SIZE,
}

CAMERA_IDENTITY_KEYS = {
    "global": "globalIdentity",
    "wrist_left": "wristLeftIdentity",
    "wrist_right": "wristRightIdentity",
    "microscope": "microscopeIdentity",
}
CAMERA_DESCRIPTOR_KEYS = {
    "global": "global",
    "wrist_left": "wristLeft",
    "wrist_right": "wristRight",
}
CAMERA_INDEX_FALLBACKS = {
    "global": -1,
    "wrist_left": 0,
    "wrist_right": 2,
}
IDENTITY_CACHE_TTL_S = 30.0
IDENTITY_TOKEN_PATTERN = re.compile(r"[^a-z0-9]+")
CAMERA_STALE_FRAME_SEC = 2.0
CAMERA_INITIAL_FRAME_GRACE_SEC = 1.5
CAMERA_FRAME_WAIT_SEC = 1.5
CAMERA_FPS_WINDOW_SEC = 1.0
CAMERA_RELEASE_JOIN_SEC = 2.0
CAMERA_SHM_WORKER_OPEN_SEC = 8.0
SHM_POLL_IDLE_S = 0.004
SHM_POLL_AFTER_FRAME_S = 0.020
CAMERA_CAPTURE_FOURCC = "YUYV"
CAMERA_TUNING_DEFAULTS: dict[str, dict[str, float | bool]] = {
    "global": {
        "autoExposure": True,
        "exposure": -5.5,
        "gain": 0.0,
        "autoWhiteBalance": True,
    },
    "wrist_left": {
        "autoExposure": True,
        "exposure": -6.0,
        "gain": 0.0,
        "autoWhiteBalance": True,
    },
    "wrist_right": {
        "autoExposure": True,
        "exposure": -6.0,
        "gain": 0.0,
        "autoWhiteBalance": True,
    },
    "microscope": {
        "autoExposure": True,
        "exposure": -6.0,
        "gain": 0.0,
        "autoWhiteBalance": True,
    },
}

DIRECTSHOW_CAMERA_ENUM_SCRIPT = r"""
$code = @'
using System;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
using System.Text;

public static class AppstationDirectShowCameraEnum
{
    [ComImport, Guid("29840822-5B84-11D0-BD3B-00A0C911CE86"),
     InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface ICreateDevEnum
    {
        int CreateClassEnumerator(
            [In] ref Guid pType,
            out IEnumMoniker ppEnumMoniker,
            int dwFlags);
    }

    [ComImport, Guid("55272A00-42CB-11CE-8135-00AA004BB851"),
     InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IPropertyBag
    {
        [PreserveSig]
        int Read(
            [MarshalAs(UnmanagedType.LPWStr)] string pszPropName,
            ref object pVar,
            IntPtr pErrorLog);

        [PreserveSig]
        int Write(
            [MarshalAs(UnmanagedType.LPWStr)] string pszPropName,
            ref object pVar);
    }

    public static string List()
    {
        var sb = new StringBuilder();
        Guid systemDeviceEnum = new Guid("62BE5D10-60EB-11D0-BD3B-00A0C911CE86");
        Guid videoInputDevice = new Guid("860BB310-5D01-11D0-BD3B-00A0C911CE86");
        Type type = Type.GetTypeFromCLSID(systemDeviceEnum);
        var devEnum = (ICreateDevEnum)Activator.CreateInstance(type);
        IEnumMoniker enumMoniker;
        int hr = devEnum.CreateClassEnumerator(ref videoInputDevice, out enumMoniker, 0);
        if (hr != 0 || enumMoniker == null) return "NO_DEVICES hr=" + hr;

        IMoniker[] monikers = new IMoniker[1];
        IntPtr fetched = Marshal.AllocCoTaskMem(4);
        int index = 0;
        try
        {
            while (enumMoniker.Next(1, monikers, fetched) == 0)
            {
                string friendly = ReadBag(monikers[0], "FriendlyName");
                string devicePath = ReadBag(monikers[0], "DevicePath");
                string displayName = "";
                try
                {
                    IBindCtx ctx;
                    CreateBindCtx(0, out ctx);
                    monikers[0].GetDisplayName(ctx, null, out displayName);
                }
                catch { }

                sb.AppendLine("INDEX=" + index);
                sb.AppendLine("FriendlyName=" + friendly);
                sb.AppendLine("DevicePath=" + devicePath);
                sb.AppendLine("DisplayName=" + displayName);
                sb.AppendLine();
                Marshal.ReleaseComObject(monikers[0]);
                index++;
            }
        }
        finally
        {
            Marshal.FreeCoTaskMem(fetched);
            Marshal.ReleaseComObject(enumMoniker);
            Marshal.ReleaseComObject(devEnum);
        }
        return sb.ToString();
    }

    [ComImport, Guid("28F54685-06FD-11D2-B27A-00A0C9223196"),
     InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IKsControl
    {
        [PreserveSig]
        int KsProperty(IntPtr property, int propertySize, IntPtr data, int dataSize, out int returned);
        [PreserveSig]
        int KsMethod(IntPtr property, int propertySize, IntPtr data, int dataSize, out int returned);
        [PreserveSig]
        int KsEvent(IntPtr property, int propertySize, IntPtr data, int dataSize, out int returned);
    }

    public static string SetFixedFrameRate(string devicePath)
    {
        var type = Type.GetTypeFromCLSID(new Guid("62BE5D10-60EB-11D0-BD3B-00A0C911CE86"));
        var devEnum = (ICreateDevEnum)Activator.CreateInstance(type);
        IEnumMoniker enumerator = null;
        try
        {
            Guid category = new Guid("860BB310-5D01-11D0-BD3B-00A0C911CE86");
            if (devEnum.CreateClassEnumerator(ref category, out enumerator, 0) != 0)
                throw new InvalidOperationException("Camera enumeration failed");
            var monikers = new IMoniker[1];
            while (enumerator.Next(1, monikers, IntPtr.Zero) == 0)
            {
                try
                {
                    if (!String.Equals(ReadBag(monikers[0], "DevicePath"), devicePath,
                                       StringComparison.OrdinalIgnoreCase)) continue;
                    object filter;
                    Guid iid = new Guid("56A86895-0AD4-11CE-B03A-0020AF0BA770");
                    monikers[0].BindToObject(null, null, ref iid, out filter);
                    try
                    {
                        var control = (IKsControl)filter;
                        EnableAutoExposure(control);
                        return DisableLowLightCompensation(control);
                    }
                    finally { Marshal.ReleaseComObject(filter); }
                }
                finally { Marshal.ReleaseComObject(monikers[0]); }
            }
            throw new InvalidOperationException("Camera device path not found");
        }
        finally
        {
            if (enumerator != null) Marshal.ReleaseComObject(enumerator);
            Marshal.ReleaseComObject(devEnum);
        }
    }

    static void EnableAutoExposure(IKsControl control)
    {
        // 自动曝光优先级属性仅在曝光已为 Auto 时有效。
        IntPtr data = Marshal.AllocCoTaskMem(40);
        try
        {
            for (int i = 0; i < 40; i += 4) Marshal.WriteInt32(data, i, 0);
            ControlHeader(data, 4, 1); // KSPROPERTY_CAMERACONTROL_EXPOSURE, GET
            int returned;
            Marshal.ThrowExceptionForHR(control.KsProperty(data, 40, data, 40, out returned));
            if ((Marshal.ReadInt32(data, 28) & 1) == 0)
            {
                ControlHeader(data, 4, 2);
                Marshal.WriteInt32(data, 28, 1); // KSPROPERTY_CAMERACONTROL_FLAGS_AUTO
                Marshal.ThrowExceptionForHR(control.KsProperty(data, 40, data, 40, out returned));
            }
        }
        finally { Marshal.FreeCoTaskMem(data); }
    }

    static string DisableLowLightCompensation(IKsControl control)
    {
        // KSPROPERTY_CAMERACONTROL_S is 40 bytes with 8-byte alignment on Windows.
        IntPtr data = Marshal.AllocCoTaskMem(40);
        try
        {
            for (int i = 0; i < 40; i += 4) Marshal.WriteInt32(data, i, 0);
            ControlHeader(data, 19, 1);
            int returned;
            Marshal.ThrowExceptionForHR(control.KsProperty(data, 40, data, 40, out returned));
            int before = Marshal.ReadInt32(data, 24);
            if (before != 0)
            {
                ControlHeader(data, 19, 2);
                Marshal.WriteInt32(data, 24, 0);
                Marshal.WriteInt32(data, 28, 2); // KSPROPERTY_CAMERACONTROL_FLAGS_MANUAL
                Marshal.ThrowExceptionForHR(control.KsProperty(data, 40, data, 40, out returned));
            }
            // Get may overwrite the property header, so rebuild it for each call.
            ControlHeader(data, 19, 1);
            Marshal.ThrowExceptionForHR(control.KsProperty(data, 40, data, 40, out returned));
            if (Marshal.ReadInt32(data, 24) != 0)
                throw new InvalidOperationException("Low-light compensation remained enabled");
            return "fixed_frame_rate=1 previous_priority=" + before;
        }
        finally { Marshal.FreeCoTaskMem(data); }
    }

    static void ControlHeader(IntPtr data, int property, int operation)
    {
        Marshal.StructureToPtr(new Guid("C6E13370-30AC-11D0-A18C-00A0C9118956"), data, false);
        Marshal.WriteInt32(data, 16, property);
        Marshal.WriteInt32(data, 20, operation);
    }

    static string ReadBag(IMoniker moniker, string name)
    {
        object bagObj;
        Guid bagId = typeof(IPropertyBag).GUID;
        try
        {
            moniker.BindToStorage(null, null, ref bagId, out bagObj);
            var bag = (IPropertyBag)bagObj;
            object value = null;
            int hr = bag.Read(name, ref value, IntPtr.Zero);
            Marshal.ReleaseComObject(bag);
            if (hr == 0 && value != null) return value.ToString();
        }
        catch { }
        return "";
    }

    [DllImport("ole32.dll")]
    static extern int CreateBindCtx(int reserved, out IBindCtx ppbc);
}
'@
Add-Type -TypeDefinition $code -Language CSharp
$listing = [AppstationDirectShowCameraEnum]::List()
foreach ($line in ($listing -split "\r?\n")) {
    Write-Output $line
    if (-not $line.StartsWith("DevicePath=")) { continue }
    $devicePath = $line.Substring("DevicePath=".Length)
    if ([string]::IsNullOrWhiteSpace($devicePath)) { continue }
    try {
        $instanceId = if ($devicePath.StartsWith('\\?\')) { $devicePath.Substring(4) } else { $devicePath }
        $instanceId = ($instanceId -split '#\{', 2)[0]
        $instanceId = $instanceId -replace '#', '\'
        $parentProperty = Get-PnpDeviceProperty `
            -InstanceId $instanceId `
            -KeyName 'DEVPKEY_Device_Parent' `
            -ErrorAction Stop
        $parentId = $parentProperty.Data
        Write-Output ("ParentId=" + $parentId)
        $locationProperty = Get-PnpDeviceProperty `
            -InstanceId $parentId `
            -KeyName 'DEVPKEY_Device_LocationPaths' `
            -ErrorAction Stop
        $locationPath = $locationProperty.Data | Select-Object -First 1
        Write-Output ("LocationPath=" + $locationPath)
    }
    catch { }
}
"""


def _identity_token(value: str) -> str:
    return IDENTITY_TOKEN_PATTERN.sub("", value.lower())


def _identity_matches(expected: str, identity: dict[str, str]) -> bool:
    expected_token = _identity_token(expected)
    if not expected_token:
        return False
    haystack = _identity_token(
        " ".join(
            [
                identity.get("name", ""),
                identity.get("devicePath", ""),
                identity.get("displayName", ""),
                identity.get("parentId", ""),
                identity.get("locationPath", ""),
            ]
        )
    )
    return expected_token in haystack

@dataclass
class CameraProbeResult:
    ok: bool
    message: str
    cameras: list[CameraTelemetry]


@dataclass(frozen=True)
class CameraFrameSnapshot:
    frame: Any
    monotonic_s: float


@dataclass
class _ProcessCameraCapture:
    process: Any
    status_queue: queue.Queue[dict[str, Any]]
    command_queue: Any
    prop_ids: dict[str, int]
    backend_label: str = ""
    status: dict[str, Any] = field(default_factory=dict)

    is_process_capture = True

    def isOpened(self) -> bool:
        return self.is_alive() and bool(self.status.get("opened", False))

    def is_alive(self) -> bool:
        if hasattr(self.process, "is_alive"):
            return bool(self.process.is_alive())
        if hasattr(self.process, "poll"):
            return self.process.poll() is None
        return False

    def exitcode(self) -> int | None:
        if hasattr(self.process, "exitcode"):
            return cast(int | None, self.process.exitcode)
        if hasattr(self.process, "poll"):
            return cast(int | None, self.process.poll())
        return None

    def get(self, prop: int) -> float:
        if prop == self.prop_ids.get("width"):
            return float(self.status.get("actualWidth") or 0)
        if prop == self.prop_ids.get("height"):
            return float(self.status.get("actualHeight") or 0)
        if prop == self.prop_ids.get("fps"):
            return float(self.status.get("actualFps") or self.status.get("fps") or 0)
        return 0.0

    def release(self) -> None:
        try:
            if hasattr(self.command_queue, "put"):
                self.command_queue.put({"type": "stop"})
            else:
                self.command_queue.write("stop\n")
                self.command_queue.flush()
        except Exception:
            pass
        if hasattr(self.process, "join"):
            self.process.join(1.0)
        elif hasattr(self.process, "wait"):
            try:
                self.process.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        if self.is_alive():
            self.process.terminate()
            if hasattr(self.process, "join"):
                self.process.join(1.0)
            elif hasattr(self.process, "wait"):
                try:
                    self.process.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
        for stream in (
            getattr(self.process, "stdin", None),
            getattr(self.process, "stdout", None),
            getattr(self.process, "stderr", None),
        ):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

    def apply_status(self, status: dict[str, Any]) -> None:
        self.status.update(status)
        backend = status.get("backend")
        if backend:
            self.backend_label = str(backend)


@dataclass
class _ShmCameraCapture:
    """独立进程采集 + 共享内存原始帧（APPSTATION_CAMERA_CAPTURE_MODE=shm）。"""

    process: Any
    shm: Any
    reader: Any
    prop_ids: dict[str, int]
    backend_label: str = ""
    status: dict[str, Any] = field(default_factory=dict)

    is_process_capture = True

    def isOpened(self) -> bool:
        return self.is_alive() and bool(self.status.get("opened", False))

    def is_alive(self) -> bool:
        return self.process.poll() is None

    def exitcode(self) -> int | None:
        return cast(int | None, self.process.poll())

    def get(self, prop: int) -> float:
        if prop == self.prop_ids.get("width"):
            return float(self.status.get("actualWidth") or 0)
        if prop == self.prop_ids.get("height"):
            return float(self.status.get("actualHeight") or 0)
        if prop == self.prop_ids.get("fps"):
            return float(self.status.get("actualFps") or self.status.get("fps") or 0)
        return 0.0

    def release(self) -> None:
        try:
            if self.reader is not None:
                self.reader.request_stop()
        except Exception:
            pass
        try:
            self.process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        self.reader = None
        try:
            self.shm.close()
        except Exception:
            pass
        try:
            self.shm.unlink()
        except Exception:
            pass

    def apply_status(self, status: dict[str, Any]) -> None:
        self.status.update(status)
        backend = status.get("backend")
        if backend:
            self.backend_label = str(backend)


def _backend_candidates(cv2: Any) -> list[tuple[int, str]]:
    """Return Windows OpenCV capture backends in the order we should try them.

    The final deployment computer can expose the same cameras differently
    across OpenCV builds and Windows camera stacks. MSMF is fast when it works,
    but on this machine it currently fails to open every index; DSHOW opens the
    UVC cameras at 30fps. Keep the env override for diagnostics, then fallback
    automatically so one bad backend does not blank all previews.
    """
    known = {
        "dshow": (getattr(cv2, "CAP_DSHOW", 0), "CAP_DSHOW"),
        "msmf": (getattr(cv2, "CAP_MSMF", 0), "CAP_MSMF"),
        "any": (getattr(cv2, "CAP_ANY", 0), "CAP_ANY"),
    }
    override = os.environ.get("APPSTATION_CAMERA_BACKEND", "").strip().lower()
    ordered: list[tuple[int, str]] = []
    if override in known:
        ordered.append(known[override])
    for key in ("dshow", "any", "msmf"):
        candidate = known[key]
        if candidate not in ordered:
            ordered.append(candidate)
    return ordered


def _camera_release_join_sec() -> float:
    raw = os.environ.get("APPSTATION_CAMERA_RELEASE_JOIN_SEC", "").strip()
    if not raw:
        return CAMERA_RELEASE_JOIN_SEC
    try:
        return max(0.1, float(raw))
    except ValueError:
        return CAMERA_RELEASE_JOIN_SEC


def _co_initialize_for_capture_thread() -> object | None:
    if os.name != "nt":
        return None
    try:
        import ctypes

        hr = ctypes.windll.ole32.CoInitializeEx(None, 0)
    except Exception:
        return None
    return True if hr in (0, 1) else None


def _co_uninitialize_for_capture_thread(token: object | None) -> None:
    if token is None:
        return
    try:
        import ctypes

        ctypes.windll.ole32.CoUninitialize()
    except Exception:
        return


class OpenCVCameraDriver:
    """Probe, configure, and sample the configured camera set."""

    def __init__(self, logs: Any | None = None) -> None:
        self._logs = logs
        self._microscope_index = -1
        self._probe_cache_key: tuple[object, ...] | None = None
        self._last_probe = 0.0
        self._cached: CameraProbeResult | None = None
        self._capture_lock = Lock()
        self._resolved_lock = Lock()
        self._captures: dict[int, Any] = {}
        self._capture_sizes: dict[int, tuple[int, int, float]] = {}
        self._capture_opened_at: dict[int, float] = {}
        self._capture_roles: dict[int, str] = {}
        self._capture_backend_labels: dict[int, str] = {}
        self._stale_indices: set[int] = set()
        self._latest_jpegs: dict[int, bytes] = {}
        self._jpeg_sources: dict[int, tuple[bytes, Any]] = {}
        self._corrected_previews: dict[str, tuple[LensGeometry, bytes, bytes]] = {}
        self._resized_previews: dict[tuple[str, int, tuple[int, ...]], tuple[int, bytes]] = {}
        self._latest_sequences: dict[int, int] = {}
        self._raw_sequences: dict[int, int] = {}
        self._latest_at: dict[int, float] = {}
        self._latest_fps: dict[int, float] = {}
        self._frame_timestamps: dict[int, deque[float]] = {}
        self._latest_mean: dict[int, list[float]] = {}
        self._jpeg_events: dict[int, Event] = {}
        self._reader_threads: dict[int, Thread] = {}
        self._reader_stops: dict[int, Event] = {}
        self._encode_threads: dict[int, Thread] = {}
        self._encode_stops: dict[int, Event] = {}
        self._latest_frames: dict[int, Any] = {}
        self._frame_locks: dict[int, Lock] = {}
        self._frame_events: dict[int, Event] = {}
        self._last_camera_runtime_log_ms: dict[int, int] = {}
        self._last_mapping_log: dict[str, dict[str, Any]] = {}
        self._resolved_cache_key: tuple[object, ...] | None = None
        self._resolved_cache_at = 0.0
        self._resolved_cache: dict[str, int] | None = None
        self._identity_cache_at = 0.0
        self._identity_cache: dict[int, dict[str, str]] | None = None
        self._backend_label: str = ""

    def _log(self, level: str, message: str) -> None:
        if self._logs is None:
            return
        try:
            if level == "warning":
                self._logs.warning("[CAMERA]", message)
            elif level == "error":
                self._logs.error("[CAMERA]", message)
            else:
                self._logs.info("[CAMERA]", message)
        except Exception:
            pass

    def _event(self, level: str, event: str, **fields: Any) -> None:
        if self._logs is None:
            return
        level_name = "ERROR" if level == "error" else "WARNING" if level == "warning" else "DEBUG" if level == "debug" else "INFO"
        try:
            self._logs.event("[CAMERA]", level_name, event, component="CAMERA", **fields)
        except Exception:
            pass

    def probe(self, config: dict[str, Any]) -> CameraProbeResult:
        now = time.monotonic()
        roles = active_camera_keys(config)
        cams = config.get("cameras", {}) if isinstance(config.get("cameras"), dict) else {}
        cache_key = (
            roles,
            str(cams.get("globalIdentity", "")),
            str(cams.get("wristLeftIdentity", "")),
            str(cams.get("wristRightIdentity", "")),
            str(cams.get("microscopeIdentity", "")),
            cams.get("fps", 30),
            microscope_capture_fps(config),
        )
        if self._cached is not None and now - self._last_probe < 5.0 and self._probe_cache_key == cache_key:
            return self._cached
        self._probe_cache_key = cache_key
        self._last_probe = now
        try:
            cv2 = import_module("cv2")
        except Exception as exc:
            return self._store(False, f"OpenCV import failed: {exc}", self._offline_cameras("error", config))

        cameras: list[CameraTelemetry] = []
        errors: list[str] = []
        fps_config = float(config["cameras"].get("fps", 30))
        resolved = self._resolved_indices(cv2, config, fps_config)
        definitions = [
            ("global", "Global Camera", resolved["global"]),
            ("wrist_left", "Left Wrist Camera", resolved["wrist_left"]),
            ("wrist_right", "Right Wrist Camera", resolved["wrist_right"]),
        ]
        if "microscope" in resolved:
            definitions.append(("microscope", "显微相机", resolved["microscope"]))
        for key, label, index in definitions:
            width, height = self._capture_size(config, key)
            with self._capture_lock:
                capture = self._get_capture(cv2, index, width, height, fps_config, key, config)
                if capture is None:
                    errors.append(f"{label} index {index} open failed")
                    cameras.append(
                        CameraTelemetry(
                            key=key,  # type: ignore[arg-type]
                            label=label,
                            fps=0,
                            timestampSkewMs=0,
                            frameAgeMs=9999,
                            health="error",
                            backend=None,
                            workerActive=None,
                        )
                    )
                    continue
                fps = self._latest_fps.get(index)
                if key == "microscope":
                    fps = fps or 0.0
                elif fps is None or fps <= 0:
                    fps = float(capture.get(getattr(cv2, "CAP_PROP_FPS", 5)) or fps_config)
                latest_at = self._latest_at.get(index)
                frame_age = 0 if latest_at is None else round((time.monotonic() - latest_at) * 1000)
                has_frame = index in self._latest_jpegs
                backend_label = self._capture_backend_labels.get(index)
                worker_active = bool(getattr(capture, "is_process_capture", False))
            cameras.append(
                CameraTelemetry(
                    key=key,  # type: ignore[arg-type]
                    label=label,
                    fps=round(float(fps), 1),
                    timestampSkewMs=0,
                    frameAgeMs=frame_age,
                    health="ok" if has_frame else "checking",
                    backend=backend_label,
                    workerActive=worker_active,
                )
            )
        message = "; ".join(errors) if errors else f"OpenCV {self._backend_label} cameras available"
        return self._store(not errors, message, cameras)

    def _preview_jpeg(self, cv2: Any, config: dict[str, Any], camera: str, index: int, jpeg: bytes) -> bytes:
        geometry = lens_geometry(config, camera)
        if geometry is None:
            return jpeg
        previous = self._corrected_previews.get(camera)
        if previous and previous[0] == geometry and previous[1] is jpeg:
            return previous[2]
        source = self._jpeg_sources.get(index)
        if source and source[0] is jpeg:
            bgr = source[1]
        else:
            np = import_module("numpy")
            bgr = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
            if bgr is None:
                raise RuntimeError(f"{camera} JPEG 解码失败")
        quality = int(os.environ.get("APPSTATION_JPEG_QUALITY", "78"))
        ok, result = cv2.imencode(".jpg", geometry.rectify(bgr), [cv2.IMWRITE_JPEG_QUALITY, quality])
        if not ok:
            raise RuntimeError(f"{camera} 去畸变预览编码失败")
        corrected = result.tobytes()
        self._corrected_previews[camera] = geometry, jpeg, corrected
        return corrected

    def _encode_derived_preview(
        self,
        cv2: Any,
        config: dict[str, Any],
        camera: str,
        index: int,
        *,
        raw: bool = False,
        width: int | None = None,
    ) -> bytes | None:
        """按需生成显微 ROI 或指定宽度 `?w=` 缩放预览 JPEG，并按 (camera, width, roi, seq) 缓存。"""
        is_roi = camera == MICROSCOPE_ROI_KEY
        target_w = int(width) if width is not None and width > 0 else 0
        if target_w > 0:
            target_w = min(max(target_w, 160), 3840)
        if not is_roi and target_w == 0:
            return None

        raw_seq = self._raw_sequences.get(index, self._latest_sequences.get(index, -1))
        roi_key = microscope_roi_geometry(config) if is_roi else ()
        cache_key = (camera, target_w, roi_key)
        cached_hit = self._resized_previews.get(cache_key)
        if cached_hit is not None and cached_hit[0] == raw_seq and raw_seq >= 0:
            return cached_hit[1]

        frame_lock = self._frame_locks.get(index)
        bgr = None
        if frame_lock is not None:
            with frame_lock:
                frame = self._latest_frames.get(index)
                if frame is not None and hasattr(frame, "copy"):
                    bgr = frame.copy()
        else:
            frame = self._latest_frames.get(index)
            if frame is not None and hasattr(frame, "copy"):
                bgr = frame.copy()
        if bgr is None:
            cached_jpg = self._latest_jpegs.get(index)
            if cached_jpg is None:
                return None
            np = import_module("numpy")
            bgr = cv2.imdecode(np.frombuffer(cached_jpg, np.uint8), cv2.IMREAD_COLOR)
            if bgr is None:
                return None

        if is_roi:
            bgr = extract_microscope_roi(bgr, config)
        elif not raw and camera != "microscope":
            geometry = lens_geometry(config, camera)
            if geometry is not None:
                bgr = geometry.rectify(bgr)

        if target_w > 0 and hasattr(bgr, "shape") and bgr.shape[1] > target_w:
            target_h = max(2, int(round(bgr.shape[0] * target_w / bgr.shape[1])))
            bgr = cv2.resize(bgr, (target_w, target_h), interpolation=cv2.INTER_AREA)

        quality = int(os.environ.get("APPSTATION_JPEG_QUALITY", "78"))
        ok, buf = cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
        if not ok:
            return None
        out = buf.tobytes()
        if raw_seq >= 0:
            self._resized_previews[cache_key] = (raw_seq, out)
        return out

    def snapshot(
        self,
        config: dict[str, Any],
        camera: str,
        *,
        raw: bool = False,
        width: int | None = None,
    ) -> bytes:
        try:
            cv2 = import_module("cv2")
        except Exception as exc:
            raise RuntimeError(f"OpenCV import failed: {exc}") from exc

        physical_camera = "microscope" if camera == MICROSCOPE_ROI_KEY else camera
        fps_config = float(config["cameras"].get("fps", 30))
        resolved = self._resolved_indices(cv2, config, fps_config)
        if physical_camera not in resolved:
            raise RuntimeError(f"unknown camera: {camera}")
        index = resolved[physical_camera]
        cap_w, cap_h = self._capture_size(config, physical_camera)
        with self._capture_lock:
            capture = self._get_capture(cv2, index, cap_w, cap_h, fps_config, physical_camera, config)
            if capture is None:
                raise RuntimeError(f"{camera} index {index} open failed")
        deadline = time.monotonic() + CAMERA_FRAME_WAIT_SEC
        while time.monotonic() < deadline:
            if camera == MICROSCOPE_ROI_KEY or (width is not None and width > 0):
                derived = self._encode_derived_preview(cv2, config, camera, index, raw=raw, width=width)
                if derived is not None:
                    return derived
            else:
                cached = self._latest_jpegs.get(index)
                if cached is not None:
                    return cached if raw else self._preview_jpeg(cv2, config, camera, index, cached)
            event = self._frame_events.get(index) if camera == MICROSCOPE_ROI_KEY else self._jpeg_events.get(index)
            if event is None:
                time.sleep(0.01)
                continue
            event.wait(timeout=0.05)
        raise RuntimeError(f"{camera} index {index} frame read failed")

    def snapshot_frame(self, config: dict[str, Any], camera: str) -> Any:
        return self.snapshot_frame_with_timestamp(config, camera).frame

    def snapshot_frame_with_timestamp(self, config: dict[str, Any], camera: str) -> CameraFrameSnapshot:
        try:
            cv2 = import_module("cv2")
        except Exception as exc:
            raise RuntimeError(f"OpenCV import failed: {exc}") from exc

        physical_camera = "microscope" if camera == MICROSCOPE_ROI_KEY else camera
        fps_config = float(config["cameras"].get("fps", 30))
        resolved = self._resolved_indices(cv2, config, fps_config)
        if physical_camera not in resolved:
            raise RuntimeError(f"unknown camera: {camera}")
        index = resolved[physical_camera]
        width, height = self._capture_size(config, physical_camera)
        with self._capture_lock:
            capture = self._get_capture(cv2, index, width, height, fps_config, physical_camera, config)
            if capture is None:
                raise RuntimeError(f"{camera} index {index} open failed")
        deadline = time.monotonic() + CAMERA_FRAME_WAIT_SEC
        while time.monotonic() < deadline:
            frame_lock = self._frame_locks.get(index)
            if frame_lock is not None:
                with frame_lock:
                    frame = self._latest_frames.get(index)
                    latest_at = self._latest_at.get(index)
                    cached = self._latest_jpegs.get(index)
                    if frame is not None and hasattr(frame, "copy"):
                        frame = frame.copy()
            else:
                frame = None
                latest_at = None
                cached = None
            if frame is not None or cached is not None:
                if frame is not None:
                    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                else:
                    rgb = self._decode_jpeg_to_rgb_frame(cv2, cast(bytes, cached))
                if camera == MICROSCOPE_ROI_KEY:
                    rgb = extract_microscope_roi(rgb, config)
                else:
                    geometry = lens_geometry(config, camera)
                    if geometry is not None:
                        rgb = geometry.rectify(rgb)
                return CameraFrameSnapshot(rgb, float(latest_at or time.monotonic()))
            event = self._frame_events.get(index)
            if event is None:
                time.sleep(0.01)
                continue
            event.wait(timeout=0.05)
        raise RuntimeError(f"{camera} index {index} frame read failed")

    def wait_for_frame(
        self,
        config: dict[str, Any],
        camera: str,
        last_sequence: int = -1,
        timeout: float = CAMERA_FRAME_WAIT_SEC,
        *,
        width: int | None = None,
    ) -> tuple[int, bytes]:
        try:
            cv2 = import_module("cv2")
        except Exception as exc:
            raise RuntimeError(f"OpenCV import failed: {exc}") from exc

        physical_camera = "microscope" if camera == MICROSCOPE_ROI_KEY else camera
        fps_config = float(config["cameras"].get("fps", 30))
        resolved = self._resolved_indices(cv2, config, fps_config)
        if physical_camera not in resolved:
            raise RuntimeError(f"unknown camera: {camera}")
        index = resolved[physical_camera]
        cap_w, cap_h = self._capture_size(config, physical_camera)
        with self._capture_lock:
            capture = self._get_capture(cv2, index, cap_w, cap_h, fps_config, physical_camera, config)
            if capture is None:
                raise RuntimeError(f"{camera} index {index} open failed")

        want_derived = camera == MICROSCOPE_ROI_KEY or (width is not None and width > 0)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            sequence = (
                self._raw_sequences.get(index, self._latest_sequences.get(index, -1))
                if want_derived
                else self._latest_sequences.get(index, -1)
            )
            if sequence != last_sequence and sequence >= 0:
                if want_derived:
                    derived = self._encode_derived_preview(cv2, config, camera, index, width=width)
                    if derived is not None:
                        return sequence, derived
                else:
                    cached = self._latest_jpegs.get(index)
                    if cached is not None:
                        return sequence, self._preview_jpeg(cv2, config, camera, index, cached)
            time.sleep(min(0.005, max(0.0, deadline - time.monotonic())))
        if want_derived:
            sequence = self._raw_sequences.get(index, self._latest_sequences.get(index, -1))
            derived = self._encode_derived_preview(cv2, config, camera, index, width=width)
            if derived is not None:
                return sequence, derived
        cached = self._latest_jpegs.get(index)
        sequence = self._latest_sequences.get(index, -1)
        if cached is not None:
            return sequence, self._preview_jpeg(cv2, config, camera, index, cached)
        raise RuntimeError(f"{camera} index {index} frame read failed")

    def apply_tuning(self, config: dict[str, Any], camera: str) -> dict[str, Any]:
        if camera not in CAMERA_TUNING_DEFAULTS:
            raise RuntimeError(f"unknown camera: {camera}")
        try:
            cv2 = import_module("cv2")
        except Exception as exc:
            raise RuntimeError(f"OpenCV import failed: {exc}") from exc

        fps_config = float(config["cameras"].get("fps", 30))
        resolved = self._resolved_indices(cv2, config, fps_config)
        index = resolved[camera]
        width, height = self._capture_size(config, camera)
        profile = self._camera_tuning(config, camera)
        with self._capture_lock:
            current = self._captures.get(index)
            if getattr(current, "is_process_capture", False):
                self._drop_capture(index)
            capture = self._get_capture(cv2, index, width, height, fps_config, camera, config)
            if capture is None:
                raise RuntimeError(f"{camera} index {index} open failed")
            actual: dict[str, float | None]
            if getattr(capture, "is_process_capture", False):
                actual = {
                    "autoExposure": None,
                    "exposure": None,
                    "gain": None,
                    "autoWhiteBalance": None,
                }
            else:
                actual = self._apply_tuning(cv2, capture, profile)
                if capture is current and camera in {"wrist_left", "wrist_right"} and profile["autoExposure"]:
                    # 已打开的 direct capture 不经过重开分支，也需同步关闭低光降帧。
                    self._disable_low_light_compensation(index)
            self._clear_probe_cache()
        self._log("info", f"{camera} tuning applied on index {index}: {profile}")
        return {
            "camera": camera,
            "index": index,
            "profile": profile,
            "actual": actual,
        }

    def reconnect(self, config: dict[str, Any], camera: str | None = None) -> CameraProbeResult:
        if camera is not None and camera not in active_camera_keys(config):
            return self._store(False, f"unknown camera: {camera}", self._offline_cameras("error", config))
        try:
            cv2 = import_module("cv2")
        except Exception as exc:
            return self._store(False, f"OpenCV import failed: {exc}", self._offline_cameras("error", config))

        if camera is None:
            with self._capture_lock:
                indices = set(self._captures)
        else:
            fps_config = float(config["cameras"].get("fps", 30))
            resolved = self._resolved_indices(cv2, config, fps_config)
            indices = {resolved.get(camera, -1)}

        with self._capture_lock:
            for index in indices:
                self._drop_capture(index)
            self._clear_probe_cache()
        return self.probe(config)

    def close_all(self) -> None:
        with self._capture_lock:
            indices = set(self._captures) | set(self._reader_threads) | set(self._encode_threads)
            for index in list(indices):
                self._drop_capture(index)
            self._clear_probe_cache()

    def microscope_candidates(self, config: dict[str, Any]) -> list[dict[str, str]]:
        """仅枚举稳定的设备身份，不打开视频流。"""
        self._identity_cache = None
        devices = self._camera_identities_by_index()
        cameras = config["cameras"]
        result = []
        for index, device in devices.items():
            if self._is_directshow_software_source(device):
                continue
            if any(
                _identity_matches(str(cameras.get(CAMERA_IDENTITY_KEYS[role], "")), device)
                if cameras.get(CAMERA_IDENTITY_KEYS[role])
                else self._parse_index(str(cameras.get(key, "")), -1) == index
                for role, key in CAMERA_DESCRIPTOR_KEYS.items()
            ):
                continue
            parent = device.get("parentId", "")
            serial = parent.rsplit("\\", 1)[-1]
            identity = parent if serial and "&" not in serial else device.get("locationPath", "")
            if identity and sum(_identity_matches(identity, entry) for entry in devices.values()) == 1:
                result.append({"identity": identity, "name": device.get("name") or "USB Camera"})
        return result

    def wrist_candidates(self, config: dict[str, Any]) -> list[dict[str, Any]]:
        self._identity_cache = None
        identities = self._camera_identities_by_index()
        global_identity = str(config["cameras"].get("globalIdentity", "")).strip()
        if not global_identity:
            raise ValueError("请先设置全局相机身份，再识别腕部相机")
        global_matches = [
            device for device in identities.values()
            if not self._is_directshow_software_source(device) and _identity_matches(global_identity, device)
        ]
        if len(global_matches) != 1:
            raise ValueError("无法唯一确认全局相机，请检查全局相机连接和身份配置后重新扫描")
        devices = []
        for index, device in identities.items():
            if self._is_directshow_software_source(device) or not device.get("devicePath"):
                continue
            if _identity_matches(global_identity, device):
                continue
            microscope_identity = str(config["cameras"].get("microscopeIdentity", "")).strip()
            if microscope_identity and _identity_matches(microscope_identity, device):
                continue
            parent = device.get("parentId", "")
            serial = parent.rsplit("\\", 1)[-1]
            identity = parent if parent and serial and "&" not in serial else device.get("locationPath", "")
            if not identity:
                continue
            devices.append({
                "index": index, "devicePath": device["devicePath"], "identity": identity,
                "name": device.get("name", "USB Camera"),
            })
        return devices

    def identify_wrists(self, config: dict[str, Any]) -> list[dict[str, Any]]:
        devices = self.wrist_candidates(config)
        for device in devices:
            with self._capture_lock:
                already_open = device["index"] in self._captures
            preview_config = {**config, "cameras": {
                **config["cameras"], "lensIntrinsics": {}, "wristLeftIdentity": device["devicePath"], "wristRightIdentity": "",
                "wristRight": "index -1",
            }}
            try:
                jpeg = self.snapshot(preview_config, "wrist_left")
                device["preview"] = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
            except RuntimeError as exc:
                device["error"] = str(exc)
            finally:
                if not already_open:
                    with self._capture_lock:
                        self._drop_capture(device["index"])
        return devices

    def wrist_binding(self, config: dict[str, Any], left: str, right: str) -> dict[str, Any]:
        devices = {device["devicePath"]: device for device in self.wrist_candidates(config)}
        if (
            left == right or left not in devices or right not in devices
            or devices[left]["identity"] == devices[right]["identity"]
        ):
            raise ValueError("请选择两台不同且仍在线的相机；设备变化后请重新扫描")
        cameras = dict(config["cameras"])
        for key, path in (("wristLeft", left), ("wristRight", right)):
            cameras[key] = f"IMX335 / index {devices[path]['index']}"
            cameras[f"{key}Identity"] = devices[path]["identity"]
        return cameras

    def enumerate_devices(self, config: dict[str, Any], max_index: int = 3) -> list[dict[str, Any]]:
        try:
            cv2 = import_module("cv2")
        except Exception as exc:
            return [{"error": f"OpenCV import failed: {exc}"}]
        fps_config = float(config["cameras"].get("fps", 30))
        configured = self._resolved_indices(cv2, config, fps_config, max_index=max_index)
        devices: list[dict[str, Any]] = []
        for index in self._candidate_camera_indices(max_index):
            started = time.perf_counter()
            roles = [role for role, role_index in configured.items() if role_index == index]
            probe_role = roles[0] if roles else "global"
            width, height = self._capture_size(config, probe_role)
            with self._capture_lock:
                capture = self._get_capture(cv2, index, width, height, fps_config, probe_role, config)
                opened = capture is not None
                read = index in self._latest_jpegs
                mean_bgr = self._latest_mean.get(index)
                fps = self._latest_fps.get(index, 0.0)
                actual_width = 0.0
                actual_height = 0.0
                if capture is not None:
                    fps = fps or float(capture.get(getattr(cv2, "CAP_PROP_FPS", 5)) or 0)
                    actual_width = float(capture.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
                    actual_height = float(capture.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
                latest_at = self._latest_at.get(index)
                frame_age_ms = None if latest_at is None else round((time.monotonic() - latest_at) * 1000)
            devices.append(
                {
                    "index": index,
                    "opened": opened,
                    "read": bool(read),
                    "fps": round(float(fps), 1),
                    "width": actual_width,
                    "height": actual_height,
                    "mean_bgr": mean_bgr,
                    "configuredAs": roles,
                    "frameAgeMs": frame_age_ms,
                    "elapsedMs": round((time.perf_counter() - started) * 1000, 1),
                }
            )
        return devices

    def _store(self, ok: bool, message: str, cameras: list[CameraTelemetry]) -> CameraProbeResult:
        self._cached = CameraProbeResult(ok=ok, message=message, cameras=cameras)
        self._last_probe = time.monotonic()
        return self._cached

    def _clear_probe_cache(self) -> None:
        self._cached = None
        self._last_probe = 0.0
        self._identity_cache = None
        self._resolved_cache_key = None
        self._resolved_cache_at = 0.0
        self._resolved_cache = None

    def _offline_cameras(self, health: ConnectionState, config: dict[str, Any]) -> list[CameraTelemetry]:
        return [
            CameraTelemetry(
                key="global",
                label="Global Camera",
                fps=0,
                timestampSkewMs=0,
                frameAgeMs=9999,
                health=health,
            ),
            CameraTelemetry(
                key="wrist_left",
                label="Left Wrist Camera",
                fps=0,
                timestampSkewMs=0,
                frameAgeMs=9999,
                health=health,
            ),
            CameraTelemetry(
                key="wrist_right",
                label="Right Wrist Camera",
                fps=0,
                timestampSkewMs=0,
                frameAgeMs=9999,
                health=health,
            ),
        ] + ([CameraTelemetry(key="microscope", label="显微相机", fps=0, timestampSkewMs=0,
                              frameAgeMs=9999, health=health)] if "microscope" in active_camera_keys(config) else [])

    def _parse_index(self, descriptor: str, fallback: int) -> int:
        for token in descriptor.replace("/", " ").split():
            if token.lstrip("-").isdigit():
                return int(token)
        return fallback

    def _candidate_camera_indices(self, max_index: int) -> list[int]:
        identities = self._camera_identities_by_index()
        if not identities:
            return list(range(max_index))
        return [
            index
            for index, identity in sorted(identities.items())
            if 0 <= index < max_index and not self._is_directshow_software_source(identity)
        ]

    def _is_directshow_software_source(self, identity: dict[str, str]) -> bool:
        descriptor = " ".join([identity.get("devicePath", ""), identity.get("displayName", "")]).lower()
        return "@device:sw:" in descriptor

    def _resolved_indices(
        self,
        cv2: Any,
        config: dict[str, Any],
        fps: float,
        *,
        max_index: int = 10,
    ) -> dict[str, int]:
        with self._resolved_lock:
            return self._resolved_indices_locked(cv2, config, fps, max_index=max_index)

    def _resolved_indices_locked(
        self,
        cv2: Any,
        config: dict[str, Any],
        fps: float,
        *,
        max_index: int,
    ) -> dict[str, int]:
        cameras = config["cameras"]
        roles = active_camera_keys(config)
        cache_key = (
            roles,
            *(str(cameras.get(key, "index -1")) for key in CAMERA_DESCRIPTOR_KEYS.values()),
            *(str(cameras.get(key, "")) for key in CAMERA_IDENTITY_KEYS.values()),
            str(cameras.get("globalResolution", cameras.get("previewResolution", "native"))),
            str(cameras.get("wristLeftResolution", cameras.get("previewResolution", "native"))),
            str(cameras.get("wristRightResolution", cameras.get("previewResolution", "native"))),
            fps,
            max_index,
        )
        now = time.monotonic()
        if (
            self._resolved_cache_key == cache_key
            and self._resolved_cache is not None
            # 成功绑定保留到配置变更或显式重连，避免定时枚举持锁阻塞预览和录制。
            # 尚未找到的设备仍按原有间隔重试，不用其他相机替代绑定身份。
            and (
                all(index >= 0 for index in self._resolved_cache.values())
                or now - self._resolved_cache_at < 30
            )
        ):
            return dict(self._resolved_cache)
        resolved = {
            role: self._parse_index(
                str(cameras.get(config_key, f"index {CAMERA_INDEX_FALLBACKS[role]}")),
                CAMERA_INDEX_FALLBACKS[role],
            )
            for role, config_key in CAMERA_DESCRIPTOR_KEYS.items()
        }
        identity_resolved = self._resolve_indices_by_identity(cameras)
        for role, identity_key in CAMERA_IDENTITY_KEYS.items():
            if role in roles and str(cameras.get(identity_key, "")).strip():
                resolved[role] = identity_resolved.get(role, -1)
        resolved = self._remap_software_sources(resolved, max_index)
        wrist_indices = {resolved["wrist_left"], resolved["wrist_right"]}
        global_has_identity = bool(str(cameras.get(CAMERA_IDENTITY_KEYS["global"], "")).strip())
        if resolved.get("microscope", -1) >= 0:
            wrist_indices.add(resolved["microscope"])
        if not global_has_identity and (resolved["global"] < 0 or resolved["global"] in wrist_indices):
            readable = self._discover_readable_indices(cv2, *CAMERA_CAPTURE_SIZES["global"], fps, max_index)
            remaining = [index for index in readable if index not in wrist_indices]
            if remaining:
                resolved["global"] = remaining[0]
        if "microscope" in roles:
            microscope = resolved.get("microscope", -1)
            if microscope in (resolved[key] for key in roles if key != "microscope"):
                microscope = -1
            resolved["microscope"] = microscope
        next_index = resolved.get("microscope", -1)
        if self._microscope_index >= 0 and self._microscope_index != next_index:
            with self._capture_lock:
                self._drop_capture(self._microscope_index)
        self._microscope_index = next_index
        self._resolved_cache_key = cache_key
        self._resolved_cache_at = now
        self._resolved_cache = dict(resolved)
        config_hash = ""
        try:
            from backend.core.logging import stable_config_hash

            config_hash = stable_config_hash(config)
        except Exception:
            config_hash = ""
        identities = self._camera_identities_by_index()
        for role, resolved_index in resolved.items():
            identity = identities.get(resolved_index, {})
            fields = dict(
                role=role,
                logicalIndex=role,
                preferredIndex=str(cameras.get(CAMERA_DESCRIPTOR_KEYS.get(role, "microscopeIdentity"), "")),
                resolvedIndex=resolved_index,
                deviceName=identity.get("name", ""),
                devicePath=identity.get("devicePath", ""),
                backend=self._backend_label or "unopened",
                configPath="runtime/config.json",
                configHash=config_hash,
            )
            # 未找到设备时会周期性重新解析；只记录映射本身的变化。
            identity_fields = {key: value for key, value in fields.items() if key != "configHash"}
            if self._last_mapping_log.get(role) != identity_fields:
                self._event("info", "camera_mapping", **fields)
                self._last_mapping_log[role] = identity_fields
        return resolved

    def _resolve_indices_by_identity(self, cameras: dict[str, Any]) -> dict[str, int]:
        configured = {
            role: str(cameras.get(config_key, "")).strip()
            for role, config_key in CAMERA_IDENTITY_KEYS.items()
            if role != "microscope" or cameras.get("microscopeEnabled")
        }
        if not any(configured.values()):
            return {}

        identities = self._camera_identities_by_index()
        resolved: dict[str, int] = {}
        used_indices: set[int] = set()
        for role, expected in configured.items():
            if not expected:
                continue
            if role == "microscope" and sum(_identity_matches(expected, device) for device in identities.values()) != 1:
                continue
            for index, identity in identities.items():
                if index in used_indices:
                    continue
                if self._is_directshow_software_source(identity):
                    continue
                if _identity_matches(expected, identity):
                    resolved[role] = index
                    used_indices.add(index)
                    break
        return resolved

    def _remap_software_sources(self, resolved: dict[str, int], max_index: int) -> dict[str, int]:
        identities = self._camera_identities_by_index()
        if not identities:
            return resolved

        next_resolved = dict(resolved)
        available = self._candidate_camera_indices(max_index)
        for role in ("global", "wrist_left", "wrist_right"):
            index = next_resolved.get(role, -1)
            if not self._is_directshow_software_source(identities.get(index, {})):
                continue
            used = {
                other_index
                for other_role, other_index in next_resolved.items()
                if other_role != role and other_index >= 0
            }
            replacement = next((candidate for candidate in available if candidate not in used), -1)
            next_resolved[role] = replacement
        return next_resolved

    def _camera_identities_by_index(self) -> dict[int, dict[str, str]]:
        if os.name != "nt":
            return {}
        now = time.monotonic()
        if self._identity_cache is not None and now - self._identity_cache_at < IDENTITY_CACHE_TTL_S:
            return {index: dict(value) for index, value in self._identity_cache.items()}
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            completed = subprocess.run(
                ["powershell", "-NoProfile", "-Command", DIRECTSHOW_CAMERA_ENUM_SCRIPT],
                capture_output=True,
                check=False,
                creationflags=creationflags,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            return {}
        if completed.returncode != 0:
            return {}
        identities = self._parse_directshow_identity_output(completed.stdout)
        self._identity_cache = identities
        self._identity_cache_at = now
        return {index: dict(value) for index, value in identities.items()}

    def _parse_directshow_identity_output(self, output: str) -> dict[int, dict[str, str]]:
        identities: dict[int, dict[str, str]] = {}
        current_index: int | None = None
        current: dict[str, str] = {}

        def store_current() -> None:
            if current_index is None:
                return
            identities[current_index] = {
                "name": current.get("FriendlyName", ""),
                "devicePath": current.get("DevicePath", ""),
                "displayName": current.get("DisplayName", ""),
                "parentId": current.get("ParentId", ""),
                "locationPath": current.get("LocationPath", ""),
            }

        for line in output.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("INDEX="):
                store_current()
                current = {}
                try:
                    current_index = int(stripped.split("=", 1)[1])
                except ValueError:
                    current_index = None
                continue
            if "=" in stripped:
                key, value = stripped.split("=", 1)
                current[key] = value
        store_current()
        return identities

    def _discover_readable_indices(self, cv2: Any, width: int, height: int, fps: float, max_index: int) -> list[int]:
        readable: list[int] = []
        for index in self._candidate_camera_indices(max_index):
            with self._capture_lock:
                capture = self._get_capture(cv2, index, width, height, fps)
            if capture is None:
                continue
            deadline = time.monotonic() + 0.2
            while index not in self._latest_jpegs and time.monotonic() < deadline:
                time.sleep(0.02)
            if index in self._latest_jpegs:
                readable.append(index)
        return readable

    def _get_capture(
        self,
        cv2: Any,
        index: int,
        width: int,
        height: int,
        fps: float,
        camera: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> Any | None:
        if index < 0:
            return None
        if camera == "microscope":
            fps = float(microscope_capture_fps(config))
        capture = self._captures.get(index)
        if capture is not None and self._capture_usable(capture, index, (width, height, fps)):
            return capture
        if capture is not None:
            self._log("warning", f"camera index {index} reopening; stale or mismatched capture")
        if not self._drop_capture(index):
            return None

        capture = None
        backend_label = ""
        worker_fallback = False
        profile = self._camera_tuning(config, camera) if config is not None and camera in CAMERA_TUNING_DEFAULTS else None
        if camera in {"wrist_left", "wrist_right"} and profile and profile["autoExposure"]:
            self._disable_low_light_compensation(index)
        backend_candidates = _backend_candidates(cv2)
        if self._shm_capture_enabled(cv2, backend_candidates):
            shm_capture = self._start_shm_capture(cv2, index, width, height, fps, camera, profile, backend_candidates)
            if shm_capture is not None:
                backend_label = shm_capture.backend_label or backend_candidates[0][1]
                self._backend_label = backend_label
                self._captures[index] = shm_capture
                self._capture_sizes[index] = (width, height, fps)
                self._capture_opened_at[index] = time.monotonic()
                if camera is not None:
                    self._capture_roles[index] = camera
                self._capture_backend_labels[index] = f"{backend_label} shm-worker"
                self._stale_indices.discard(index)
                self._frame_locks[index] = Lock()
                self._frame_events[index] = Event()
                self._jpeg_events[index] = Event()
                self._start_shm_reader(index, shm_capture)
                self._start_encoder(cv2, index)
                self._log(
                    "info",
                    f"{camera or 'camera'} opened index {index} via {backend_label} shm-worker {width}x{height}@{fps:g}",
                )
                return shm_capture
            worker_fallback = True
            self._event(
                "warning",
                "camera_worker_unavailable",
                role=camera or "unknown",
                logicalIndex=camera or "unknown",
                device=index,
                backendTried=[label for _, label in backend_candidates],
                requested={"width": width, "height": height, "fps": fps},
                deviceName="",
                deviceClass="opencv-shm-worker",
                ownerHint="shared-memory camera worker failed; falling back to in-process OpenCV capture",
                configPath="runtime/config.json",
            )
        if self._process_capture_enabled(cv2, backend_candidates):
            capture = self._start_process_capture(cv2, index, width, height, fps, camera, profile, backend_candidates)
            if capture is None:
                worker_fallback = True
                self._event(
                    "warning",
                    "camera_worker_unavailable",
                    role=camera or "unknown",
                    logicalIndex=camera or "unknown",
                    device=index,
                    backendTried=[label for _, label in backend_candidates],
                    requested={"width": width, "height": height, "fps": fps},
                    deviceName="",
                    deviceClass="opencv-worker",
                    ownerHint="isolated camera worker failed; falling back to in-process OpenCV capture",
                    configPath="runtime/config.json",
                )
            else:
                backend_label = getattr(capture, "backend_label", "") or backend_candidates[0][1]
                self._backend_label = backend_label
                self._captures[index] = capture
                self._capture_sizes[index] = (width, height, fps)
                self._capture_opened_at[index] = time.monotonic()
                if camera is not None:
                    self._capture_roles[index] = camera
                self._capture_backend_labels[index] = f"{backend_label} worker"
                self._stale_indices.discard(index)
                self._frame_locks[index] = Lock()
                self._frame_events[index] = Event()
                self._jpeg_events[index] = Event()
                if isinstance(capture, _ProcessCameraCapture):
                    self._start_process_reader(index, capture)
                self._log(
                    "info",
                    f"{camera or 'camera'} opened index {index} via {backend_label} worker {width}x{height}@{fps:g}",
                )
                return capture

        fourcc = "MJPG" if camera == "microscope" else CAMERA_CAPTURE_FOURCC
        attempt_no = 0
        for backend, label in backend_candidates:
            attempt_no += 1
            candidate = cv2.VideoCapture(index, backend)
            opened = bool(candidate.isOpened())
            if not opened:
                self._event(
                    "warning",
                    "camera_open_attempt",
                    role=camera or "unknown",
                    device=index,
                    backend=label,
                    attemptNo=attempt_no,
                    fourcc=fourcc,
                    width=width,
                    height=height,
                    fps=fps,
                    strict=False,
                    fallback=True,
                    openRet=False,
                    readRet="not_started",
                    actualFourcc="",
                    actualWidth=0,
                    actualHeight=0,
                    actualFps=0,
                    reason="open_failed",
                )
                candidate.release()
                continue
            self._configure_capture(cv2, candidate, width, height, fps, profile, fourcc=fourcc)
            if camera == "microscope" and not microscope_mode_matches(
                candidate.get(cv2.CAP_PROP_FRAME_WIDTH), candidate.get(cv2.CAP_PROP_FRAME_HEIGHT),
                candidate.get(cv2.CAP_PROP_FPS),
                expected_fps=fps,
            ):
                candidate.release()
                continue
            self._event(
                "info",
                "camera_open_attempt",
                role=camera or "unknown",
                device=index,
                backend=label,
                attemptNo=attempt_no,
                fourcc=fourcc,
                width=width,
                height=height,
                fps=fps,
                strict=False,
                fallback=label != backend_candidates[0][1],
                openRet=True,
                readRet="pending",
                actualFourcc="",
                actualWidth=self._safe_get(cv2, candidate, "CAP_PROP_FRAME_WIDTH") or 0,
                actualHeight=self._safe_get(cv2, candidate, "CAP_PROP_FRAME_HEIGHT") or 0,
                actualFps=self._safe_get(cv2, candidate, "CAP_PROP_FPS") or 0,
                reason="opened",
            )
            capture = candidate
            backend_label = label
            break
        if capture is None:
            self._event(
                "error",
                "camera_open_failure",
                role=camera or "unknown",
                logicalIndex=camera or "unknown",
                device=index,
                backendTried=[label for _, label in backend_candidates],
                requested={"width": width, "height": height, "fps": fps},
                deviceName="",
                deviceClass="opencv",
                ownerHint="camera may be disconnected, unsupported, or already opened by E2E/OpenCV/DirectShow",
                configPath="runtime/config.json",
            )
            return None
        self._backend_label = backend_label

        self._captures[index] = capture
        self._capture_sizes[index] = (width, height, fps)
        self._capture_opened_at[index] = time.monotonic()
        if camera is not None:
            self._capture_roles[index] = camera
        self._capture_backend_labels[index] = f"{backend_label} fallback" if worker_fallback else backend_label
        self._stale_indices.discard(index)
        self._frame_locks[index] = Lock()
        self._frame_events[index] = Event()
        self._jpeg_events[index] = Event()
        self._start_reader(cv2, index, capture)
        self._start_encoder(cv2, index)
        self._log("info", f"{camera or 'camera'} opened index {index} via {backend_label} {width}x{height}@{fps:g}")
        return capture

    def _disable_low_light_compensation(self, index: int) -> None:
        if sys.platform != "win32":
            return
        device_path = self._camera_identities_by_index().get(index, {}).get("devicePath", "")
        if not device_path:
            return
        # Reapply on every open: USB power cycles can restore variable frame rate.
        script = DIRECTSHOW_CAMERA_ENUM_SCRIPT.split("$listing =", 1)[0]
        script += "\n$ErrorActionPreference = 'Stop'\n"
        script += "[AppstationDirectShowCameraEnum]::SetFixedFrameRate('" + device_path.replace("'", "''") + "')"
        try:
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, text=True, timeout=8, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if result.returncode != 0 or "fixed_frame_rate=1" not in result.stdout:
                self._log("warning", f"camera index {index}: low-light compensation could not be disabled")
            else:
                self._log("info", f"camera index {index}: low-light compensation disabled; verify measured frame rate")
        except (OSError, subprocess.TimeoutExpired) as exc:
            self._log("warning", f"camera index {index}: fixed frame rate setup failed: {exc}")

    def _shm_capture_enabled(self, cv2: Any, backend_candidates: list[tuple[int, str]]) -> bool:
        mode = os.environ.get("APPSTATION_CAMERA_CAPTURE_MODE", "").strip().lower()
        # 默认启用共享内存模式；显式设为 thread/process 等其他值时退回对应模式。
        if mode not in {"", "shm", "shared-memory", "sharedmemory"}:
            return False
        if getattr(cv2, "__name__", "cv2") != "cv2":
            return False
        return any(label == "CAP_DSHOW" for _backend, label in backend_candidates)

    def _start_shm_capture(
        self,
        cv2: Any,
        index: int,
        width: int,
        height: int,
        fps: float,
        camera: str | None,
        profile: dict[str, float | bool] | None,
        backend_candidates: list[tuple[int, str]],
    ) -> _ShmCameraCapture | None:
        from multiprocessing import shared_memory

        from backend.workers.camera_shm_worker import ShmFrameReader, shm_size

        try:
            shm = shared_memory.SharedMemory(create=True, size=shm_size(width, height))
        except Exception as exc:
            self._log("warning", f"camera index {index}: shared memory unavailable: {exc}")
            return None
        startup = {
            "index": index,
            "width": width,
            "height": height,
            "fps": fps,
            "profile": profile,
            "fourcc": "MJPG" if camera == "microscope" else CAMERA_CAPTURE_FOURCC,
            "backendCandidates": backend_candidates,
            "parentPid": os.getpid(),
            "shmName": shm.name,
        }
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        stderr_target: Any = subprocess.DEVNULL
        try:
            log_dir = os.path.join(os.getcwd(), "backend", "runtime", "logs")
            os.makedirs(log_dir, exist_ok=True)
            stderr_target = open(os.path.join(log_dir, f"camera_shm_worker_{index}.err.log"), "ab")
        except Exception:
            stderr_target = subprocess.DEVNULL
        started_at = time.monotonic()
        try:
            process = subprocess.Popen(
                [sys.executable, "-m", "backend.workers.camera_shm_worker", json.dumps(startup, separators=(",", ":"))],
                cwd=os.getcwd(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=stderr_target,
                text=True,
                bufsize=1,
                creationflags=creation_flags,
            )
        except Exception as exc:
            self._log("warning", f"camera index {index}: shm worker start failed: {exc}")
            shm.close()
            shm.unlink()
            return None
        finally:
            if stderr_target is not subprocess.DEVNULL:
                stderr_target.close()
        prop_ids = {
            "width": int(getattr(cv2, "CAP_PROP_FRAME_WIDTH", -1)),
            "height": int(getattr(cv2, "CAP_PROP_FRAME_HEIGHT", -1)),
            "fps": int(getattr(cv2, "CAP_PROP_FPS", -1)),
        }
        capture = _ShmCameraCapture(process, shm, ShmFrameReader(shm.buf, width, height), prop_ids)
        opened = Event()
        failed = Event()
        role = camera or "unknown"
        last_stage = {"stage": "spawned"}

        def read_stdout() -> None:
            stdout = process.stdout
            if stdout is None:
                return
            try:
                for line in stdout:
                    try:
                        status = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if status.get("type") == "stage":
                        last_stage["stage"] = str(status.get("stage"))
                        self._log(
                            "info",
                            f"camera index {index} shm worker stage {status.get('stage')} "
                            f"+{(time.monotonic() - started_at) * 1000:.0f}ms",
                        )
                        continue
                    if status.get("type") == "gap":
                        self._event("warning", "camera_capture_gap", role=role, device=index,
                                    gapMs=status.get("gapMs"), sequence=status.get("sequence"))
                        continue
                    capture.apply_status(status)
                    if bool(status.get("opened")):
                        opened.set()
                    elif status.get("ok") is False:
                        self._log("warning", f"camera index {index} shm worker status: {status.get('message', '')}")
                        failed.set()
            finally:
                try:
                    stdout.close()
                except Exception:
                    pass

        Thread(target=read_stdout, name=f"camera-shm-stdout-{process.pid}", daemon=True).start()
        deadline = time.monotonic() + CAMERA_SHM_WORKER_OPEN_SEC
        while time.monotonic() < deadline and not opened.is_set() and not failed.is_set() and capture.is_alive():
            opened.wait(timeout=0.05)
        if opened.is_set() and capture.is_alive():
            return capture
        self._log(
            "warning",
            f"camera index {index} shm worker not opened after {(time.monotonic() - started_at) * 1000:.0f}ms "
            f"(alive={capture.is_alive()} failed={failed.is_set()} lastStage={last_stage['stage']})",
        )
        capture.release()
        return None

    def _start_shm_reader(self, index: int, capture: _ShmCameraCapture) -> None:
        if index in self._reader_threads:
            return
        stop = Event()
        self._reader_stops[index] = stop
        frame_lock = self._frame_locks[index]
        frame_event = self._frame_events[index]

        def read_loop() -> None:
            last_seq = 0
            try:
                while not stop.is_set():
                    reader = capture.reader
                    if reader is None:
                        break
                    got = reader.read_latest(last_seq)
                    if got is None:
                        if not capture.is_alive():
                            self._stale_indices.add(index)
                            self._log("warning", f"camera index {index} shm worker exited exitcode={capture.exitcode()}")
                            break
                        # 轮询过密会频繁抢 GIL，拖慢后端其他线程；4 ms 对 30 fps 相机足够。
                        time.sleep(SHM_POLL_IDLE_S)
                        continue
                    last_seq, frame, frame_time, _gap_ms = got
                    # 采集时刻来自工作进程读到帧的瞬间，不受本进程调度延迟影响。
                    self._record_frame_timestamp(index, frame_time)
                    with frame_lock:
                        self._latest_at[index] = frame_time
                        self._latest_frames[index] = frame
                        self._raw_sequences[index] = self._raw_sequences.get(index, 0) + 1
                    frame_event.set()
                    # 按当前相机采集周期动态休眠，避免写死 20 ms 限制 60 fps 或增加 30 fps 抖动。
                    cap_fps = self._capture_sizes.get(index, (0, 0, 30.0))[2]
                    post_sleep = min(0.012, 0.45 / max(float(cap_fps), 1.0))
                    time.sleep(post_sleep)
            finally:
                if self._reader_threads.get(index) is current_thread():
                    self._reader_threads.pop(index, None)
                    self._reader_stops.pop(index, None)

        thread = Thread(target=read_loop, name=f"camera-shm-reader-{index}", daemon=True)
        self._reader_threads[index] = thread
        thread.start()

    def _process_capture_enabled(self, cv2: Any, backend_candidates: list[tuple[int, str]]) -> bool:
        mode = os.environ.get("APPSTATION_CAMERA_CAPTURE_MODE", "").strip().lower()
        if mode in {"thread", "direct", "inprocess", "in-process", "0", "false", "off"}:
            return False
        if mode in {"process", "worker", "isolated", "1", "true", "on"}:
            requested = True
        else:
            requested = False
        if not requested:
            return False
        if getattr(cv2, "__name__", "cv2") != "cv2":
            return False
        return any(label == "CAP_DSHOW" for _backend, label in backend_candidates)

    def _start_process_capture(
        self,
        cv2: Any,
        index: int,
        width: int,
        height: int,
        fps: float,
        camera: str | None,
        profile: dict[str, float | bool] | None,
        backend_candidates: list[tuple[int, str]],
    ) -> _ProcessCameraCapture | None:
        status_queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=5)
        startup = {
            "index": index,
            "width": width,
            "height": height,
            "fps": fps,
            "profile": profile,
            "fourcc": "MJPG" if camera == "microscope" else CAMERA_CAPTURE_FOURCC,
            "backendCandidates": backend_candidates,
            "parentPid": os.getpid(),
        }
        startup_json = json.dumps(startup, separators=(",", ":"))
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        process = subprocess.Popen(
            [sys.executable, "-m", "backend.workers.camera_capture_worker", startup_json],
            cwd=os.getcwd(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            creationflags=creation_flags,
        )
        prop_ids = {
            "width": int(getattr(cv2, "CAP_PROP_FRAME_WIDTH", -1)),
            "height": int(getattr(cv2, "CAP_PROP_FRAME_HEIGHT", -1)),
            "fps": int(getattr(cv2, "CAP_PROP_FPS", -1)),
        }
        assert process.stdin is not None
        capture = _ProcessCameraCapture(process, status_queue, process.stdin, prop_ids)
        self._start_process_output_reader(capture)
        deadline = time.monotonic() + CAMERA_INITIAL_FRAME_GRACE_SEC
        while time.monotonic() < deadline:
            status = self._process_capture_status(capture, timeout=0.05)
            if status is not None:
                capture.apply_status(status)
                if bool(status.get("opened")):
                    return capture
                if not capture.is_alive():
                    break
            elif not capture.is_alive():
                break
        capture.release()
        return None

    def _start_process_output_reader(self, capture: _ProcessCameraCapture) -> None:
        stdout = getattr(capture.process, "stdout", None)
        if stdout is None:
            return

        def read_stdout() -> None:
            try:
                for line in stdout:
                    try:
                        status = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    jpeg_b64 = status.pop("jpegB64", None)
                    if isinstance(jpeg_b64, str):
                        try:
                            status["jpeg"] = base64.b64decode(jpeg_b64)
                        except Exception:
                            status.pop("jpeg", None)
                    self._queue_process_status(capture, status)
            finally:
                try:
                    stdout.close()
                except Exception:
                    pass

        Thread(
            target=read_stdout,
            name=f"camera-worker-stdout-{getattr(capture.process, 'pid', 0)}",
            daemon=True,
        ).start()

    def _queue_process_status(self, capture: _ProcessCameraCapture, status: dict[str, Any]) -> None:
        try:
            capture.status_queue.put_nowait(status)
        except queue.Full:
            try:
                capture.status_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                capture.status_queue.put_nowait(status)
            except queue.Full:
                pass

    def _process_capture_status(
        self,
        capture: _ProcessCameraCapture,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any] | None:
        try:
            if timeout is None:
                status = capture.status_queue.get_nowait()
            else:
                status = capture.status_queue.get(timeout=timeout)
        except queue.Empty:
            return None
        return status if isinstance(status, dict) else None

    def _capture_usable(self, capture: Any, index: int, size: tuple[int, int, float]) -> bool:
        if index in self._stale_indices:
            return False
        if not capture.isOpened() or self._capture_sizes.get(index) != size:
            return False
        reader = self._reader_threads.get(index)
        encoder = self._encode_threads.get(index)
        if getattr(capture, "is_process_capture", False):
            if reader is not None and not reader.is_alive():
                return False
            latest_at = self._latest_at.get(index)
            if latest_at is not None:
                return time.monotonic() - latest_at <= CAMERA_STALE_FRAME_SEC
            opened_at = self._capture_opened_at.get(index)
            return opened_at is None or time.monotonic() - opened_at <= CAMERA_INITIAL_FRAME_GRACE_SEC
        if reader is None or not reader.is_alive() or encoder is None or not encoder.is_alive():
            return False
        latest_at = self._latest_at.get(index)
        if latest_at is not None:
            return time.monotonic() - latest_at <= CAMERA_STALE_FRAME_SEC
        opened_at = self._capture_opened_at.get(index)
        return opened_at is None or time.monotonic() - opened_at <= CAMERA_INITIAL_FRAME_GRACE_SEC

    def _configure_capture(
        self,
        cv2: Any,
        capture: Any,
        width: int,
        height: int,
        fps: float,
        profile: dict[str, float | bool] | None = None,
        fourcc: str = CAMERA_CAPTURE_FOURCC,
    ) -> None:
        # The order matters on Windows: FOURCC must be set before width/height/fps.
        if hasattr(cv2, "CAP_PROP_FOURCC") and hasattr(cv2, "VideoWriter_fourcc"):
            try:
                capture.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*fourcc))
            except Exception:
                pass
        if hasattr(cv2, "CAP_PROP_BUFFERSIZE"):
            try:
                capture.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            except Exception:
                pass
        capture.set(cv2.CAP_PROP_FRAME_WIDTH, width)
        capture.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
        if hasattr(cv2, "CAP_PROP_FPS"):
            capture.set(cv2.CAP_PROP_FPS, fps)
        if profile is not None:
            self._apply_tuning(cv2, capture, profile)

    def _record_frame_timestamp(self, index: int, now: float) -> None:
        timestamps = self._frame_timestamps.setdefault(index, deque())
        timestamps.append(now)
        cutoff = now - CAMERA_FPS_WINDOW_SEC
        while len(timestamps) > 2 and timestamps[0] < cutoff:
            timestamps.popleft()
        if len(timestamps) < 2:
            return
        span = timestamps[-1] - timestamps[0]
        if span > 0:
            self._latest_fps[index] = (len(timestamps) - 1) / span
        role = self._capture_roles.get(index, "unknown")
        now_ms_value = int(now * 1000)
        last_log_ms = self._last_camera_runtime_log_ms.get(index, 0)
        if now_ms_value - last_log_ms < 1000:
            return
        self._last_camera_runtime_log_ms[index] = now_ms_value
        self._event(
            "debug",
            "camera_runtime",
            role=role,
            fps=round(self._latest_fps.get(index, 0.0), 1),
            frameCount=self._latest_sequences.get(index, 0),
            dropCount=0,
            consecutiveFailures=0,
            reopenCount=0,
            lastError="",
        )

    def _camera_tuning(self, config: dict[str, Any] | None, camera: str | None) -> dict[str, float | bool]:
        role = camera if camera in CAMERA_TUNING_DEFAULTS else "global"
        profile = dict(CAMERA_TUNING_DEFAULTS[role])
        if config is not None:
            raw_tuning = config.get("cameras", {}).get("tuning", {})
            if isinstance(raw_tuning, dict) and isinstance(raw_tuning.get(role), dict):
                profile.update(raw_tuning[role])
        profile["autoExposure"] = bool(profile.get("autoExposure", False))
        profile["exposure"] = self._clamp_float(
            profile.get("exposure"),
            -13.0,
            0.0,
            float(CAMERA_TUNING_DEFAULTS[role]["exposure"]),
        )
        profile["gain"] = self._clamp_float(
            profile.get("gain"),
            0.0,
            64.0,
            float(CAMERA_TUNING_DEFAULTS[role]["gain"]),
        )
        profile["autoWhiteBalance"] = bool(profile.get("autoWhiteBalance", False))
        return profile

    def _apply_tuning(self, cv2: Any, capture: Any, profile: dict[str, float | bool]) -> dict[str, float | None]:
        self._safe_set(cv2, capture, "CAP_PROP_AUTOFOCUS", 0.0)
        auto_exposure = bool(profile["autoExposure"])
        self._safe_set(cv2, capture, "CAP_PROP_AUTO_EXPOSURE", 0.75 if auto_exposure else 0.25)
        if not auto_exposure:
            self._safe_set(cv2, capture, "CAP_PROP_EXPOSURE", float(profile["exposure"]))
        self._safe_set(cv2, capture, "CAP_PROP_GAIN", float(profile["gain"]))
        self._safe_set(cv2, capture, "CAP_PROP_AUTO_WB", 1.0 if bool(profile["autoWhiteBalance"]) else 0.0)
        return {
            "autoExposure": self._safe_get(cv2, capture, "CAP_PROP_AUTO_EXPOSURE"),
            "exposure": self._safe_get(cv2, capture, "CAP_PROP_EXPOSURE"),
            "gain": self._safe_get(cv2, capture, "CAP_PROP_GAIN"),
            "autoWhiteBalance": self._safe_get(cv2, capture, "CAP_PROP_AUTO_WB"),
        }

    def _safe_set(self, cv2: Any, capture: Any, prop_name: str, value: float) -> None:
        if not hasattr(cv2, prop_name):
            return
        try:
            capture.set(getattr(cv2, prop_name), value)
        except Exception:
            return

    def _safe_get(self, cv2: Any, capture: Any, prop_name: str) -> float | None:
        if not hasattr(cv2, prop_name):
            return None
        try:
            return float(capture.get(getattr(cv2, prop_name)))
        except Exception:
            return None

    def _decode_jpeg_to_rgb_frame(self, cv2: Any, jpeg: bytes) -> Any:
        np = import_module("numpy")
        buffer = np.frombuffer(jpeg, dtype=np.uint8)
        frame = cv2.imdecode(buffer, cv2.IMREAD_COLOR)
        if frame is None:
            raise RuntimeError("JPEG decode failed")
        return cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)

    def _clamp_float(self, value: object, low: float, high: float, fallback: float) -> float:
        try:
            parsed = float(cast(Any, value))
        except (TypeError, ValueError):
            parsed = fallback
        return min(high, max(low, parsed))

    def _drop_capture(self, index: int) -> bool:
        for stops in (self._reader_stops, self._encode_stops):
            stop = stops.get(index)
            if stop is not None:
                stop.set()
        timeout_s = _camera_release_join_sec()
        reader = self._reader_threads.get(index)
        encoder = self._encode_threads.get(index)
        for thread in (reader, encoder):
            if thread is not None and thread.is_alive() and thread is not current_thread():
                thread.join(timeout=timeout_s)
        if reader is not None and reader.is_alive() and reader is not current_thread():
            self._stale_indices.add(index)
            self._log("warning", f"camera index {index} release deferred; reader thread did not stop")
            return False
        for stops, threads in (
            (self._reader_stops, self._reader_threads),
            (self._encode_stops, self._encode_threads),
        ):
            stop = stops.get(index)
            thread = threads.get(index)
            if stop is not None and (thread is None or not thread.is_alive() or thread is current_thread()):
                stops.pop(index, None)
            if thread is not None and (not thread.is_alive() or thread is current_thread()):
                threads.pop(index, None)
        capture = self._captures.pop(index, None)
        self._capture_sizes.pop(index, None)
        self._capture_opened_at.pop(index, None)
        role = self._capture_roles.pop(index, None)
        self._capture_backend_labels.pop(index, None)
        self._stale_indices.discard(index)
        self._latest_jpegs.pop(index, None)
        self._jpeg_sources.pop(index, None)
        self._latest_sequences.pop(index, None)
        self._raw_sequences.pop(index, None)
        if role:
            for cache_key in [key for key in self._resized_previews if key[0] in {role, MICROSCOPE_ROI_KEY}]:
                self._resized_previews.pop(cache_key, None)
        self._latest_at.pop(index, None)
        self._latest_fps.pop(index, None)
        self._last_camera_runtime_log_ms.pop(index, None)
        self._frame_timestamps.pop(index, None)
        self._latest_mean.pop(index, None)
        self._jpeg_events.pop(index, None)
        self._latest_frames.pop(index, None)
        self._frame_locks.pop(index, None)
        self._frame_events.pop(index, None)
        if capture is not None:
            capture.release()
        return True

    def _start_process_reader(self, index: int, capture: _ProcessCameraCapture) -> None:
        if index in self._reader_threads:
            return
        stop = Event()
        self._reader_stops[index] = stop

        def read_loop() -> None:
            try:
                while not stop.is_set():
                    status = self._process_capture_status(capture, timeout=0.1)
                    if status is None:
                        if not capture.is_alive():
                            self._stale_indices.add(index)
                            self._log(
                                "warning",
                                f"camera index {index} worker exited exitcode={capture.exitcode()}",
                            )
                            break
                        continue
                    capture.apply_status(status)
                    if not bool(status.get("opened", True)):
                        self._stale_indices.add(index)
                        self._log("warning", f"camera index {index} worker status: {status.get('message', '')}")
                        break
                    jpeg = status.get("jpeg")
                    if not isinstance(jpeg, bytes):
                        continue
                    monotonic_ms = status.get("monotonicMs")
                    try:
                        frame_time = float(cast(Any, monotonic_ms)) / 1000.0
                    except (TypeError, ValueError):
                        frame_time = time.monotonic()
                    self._record_frame_timestamp(index, frame_time)
                    # 画面与采集时间必须一起发布，录制不能把旧画面标成下一帧。
                    with self._frame_locks[index]:
                        self._latest_at[index] = frame_time
                        self._latest_jpegs[index] = jpeg
                    self._latest_sequences[index] = int(
                        status.get("sequence") or self._latest_sequences.get(index, 0) + 1
                    )
                    fps = status.get("fps")
                    if fps is not None:
                        try:
                            self._latest_fps[index] = float(fps)
                        except (TypeError, ValueError):
                            pass
                    event = self._jpeg_events.get(index)
                    if event is not None:
                        event.set()
                    frame_event = self._frame_events.get(index)
                    if frame_event is not None:
                        frame_event.set()
            finally:
                if self._reader_threads.get(index) is current_thread():
                    self._reader_threads.pop(index, None)
                    self._reader_stops.pop(index, None)

        thread = Thread(target=read_loop, name=f"camera-worker-reader-{index}", daemon=True)
        self._reader_threads[index] = thread
        thread.start()

    def _start_reader(self, cv2: Any, index: int, capture: Any) -> None:
        if index in self._reader_threads:
            return
        stop = Event()
        self._reader_stops[index] = stop
        frame_lock = self._frame_locks[index]
        frame_event = self._frame_events[index]

        def read_loop() -> None:
            consecutive_failures = 0
            com_token = _co_initialize_for_capture_thread()
            try:
                while not stop.is_set():
                    try:
                        ok, frame = capture.read()
                    except Exception:
                        ok, frame = False, None
                    if stop.is_set():
                        break
                    if ok and frame is not None:
                        consecutive_failures = 0
                        now = time.monotonic()
                        self._record_frame_timestamp(index, now)
                        with frame_lock:
                            self._latest_at[index] = now
                            self._latest_frames[index] = frame
                            self._raw_sequences[index] = self._raw_sequences.get(index, 0) + 1
                        frame_event.set()
                    else:
                        consecutive_failures += 1
                        if consecutive_failures > 10:
                            if consecutive_failures > 30:
                                self._latest_jpegs.pop(index, None)
                                self._latest_sequences.pop(index, None)
                                self._latest_at.pop(index, None)
                                self._latest_fps.pop(index, None)
                                self._stale_indices.add(index)
                                self._log("warning", f"camera index {index} reader stopped after read failures")
                                break
                            time.sleep(0.1)
                        else:
                            time.sleep(0.005)
            finally:
                _co_uninitialize_for_capture_thread(com_token)
                if self._reader_threads.get(index) is current_thread():
                    self._reader_threads.pop(index, None)
                    self._reader_stops.pop(index, None)

        thread = Thread(target=read_loop, name=f"camera-reader-{index}", daemon=True)
        self._reader_threads[index] = thread
        thread.start()

    def _start_encoder(self, cv2: Any, index: int) -> None:
        # 预览编码使用独立线程，采集与录制可以直接读取原始帧。
        if index in self._encode_threads:
            return
        stop = Event()
        self._encode_stops[index] = stop
        frame_lock = self._frame_locks[index]
        frame_event = self._frame_events[index]
        # 1/60 s only guards bursts: a 1/30 s gap against a ~30 fps camera skipped every frame that came a little
        # early and published only ~18 JPEG/s (11-04 measurement); now every camera frame is encoded.
        microscope = self._capture_roles.get(index) == "microscope"
        target_period = 0.0 if microscope else 1.0 / 60.0
        encode_quality = int(os.environ.get("APPSTATION_JPEG_QUALITY", "78"))

        def encode_loop() -> None:
            last_encoded_at = 0.0
            last_raw_seq = -1
            while not stop.is_set():
                cur_seq = self._raw_sequences.get(index, 0)
                if cur_seq == last_raw_seq:
                    if not frame_event.wait(timeout=0.05):
                        continue
                    cur_seq = self._raw_sequences.get(index, 0)
                    if cur_seq == last_raw_seq:
                        time.sleep(0.004)
                        continue
                now = time.monotonic()
                if now - last_encoded_at < target_period:
                    time.sleep(max(0.001, target_period - (now - last_encoded_at)))
                    continue
                with frame_lock:
                    frame = self._latest_frames.get(index)
                    last_raw_seq = self._raw_sequences.get(index, cur_seq)
                if frame is None:
                    continue
                try:
                    # 显微相机原始 4K BGR 保留在 _latest_frames 供录制与 1:1 ROI 裁剪，默认后台预览压缩到 1280 宽降载 CPU。
                    encode_src = frame
                    if microscope and hasattr(frame, "shape") and frame.shape[1] > 1280:
                        target_h = max(2, int(round(frame.shape[0] * 1280 / frame.shape[1])))
                        encode_src = cv2.resize(frame, (1280, target_h), interpolation=cv2.INTER_AREA)
                    encoded, buffer = cv2.imencode(".jpg", encode_src, [int(cv2.IMWRITE_JPEG_QUALITY), encode_quality])
                except Exception:
                    continue
                if not encoded:
                    continue
                jpeg = bytes(buffer)
                if not microscope:
                    self._jpeg_sources[index] = jpeg, frame
                self._latest_jpegs[index] = jpeg
                self._latest_sequences[index] = self._latest_sequences.get(index, 0) + 1
                event = self._jpeg_events.get(index)
                if event is not None:
                    event.set()
                last_encoded_at = now
                if hasattr(frame, "mean"):
                    try:
                        sample = frame[::16, ::16] if microscope else frame
                        self._latest_mean[index] = [round(float(value), 2) for value in sample.mean(axis=(0, 1))]
                    except Exception:
                        pass
            if self._encode_threads.get(index) is current_thread():
                self._encode_threads.pop(index, None)
                self._encode_stops.pop(index, None)

        thread = Thread(target=encode_loop, name=f"camera-encoder-{index}", daemon=True)
        self._encode_threads[index] = thread
        thread.start()

    def _capture_size(self, config: dict[str, Any], camera: str) -> tuple[int, int]:
        if camera == "microscope":
            return MICROSCOPE_SIZE
        cameras = config.get("cameras", {})
        key = f"{camera}Resolution"
        if camera == "wrist_left":
            key = "wristLeftResolution"
        elif camera == "wrist_right":
            key = "wristRightResolution"
        configured = cameras.get(key)
        if configured:
            return self._parse_size(str(configured), CAMERA_CAPTURE_SIZES.get(camera, (1920, 1080)))
        shared_preview = str(cameras.get("previewResolution", "native"))
        if shared_preview.lower().replace(" ", "") != "native":
            return self._parse_size(shared_preview, CAMERA_CAPTURE_SIZES.get(camera, (1920, 1080)))
        return CAMERA_CAPTURE_SIZES.get(camera, (1920, 1080))

    def _parse_size(self, value: str, fallback: tuple[int, int]) -> tuple[int, int]:
        normalized = value.lower().replace(" ", "")
        if normalized == "native":
            return fallback
        if "x" not in normalized:
            return fallback
        width_raw, height_raw = normalized.split("x", 1)
        try:
            width = min(max(int(width_raw), 160), 4096)
            height = min(max(int(height_raw), 120), 2160)
        except ValueError:
            return fallback
        return width, height
