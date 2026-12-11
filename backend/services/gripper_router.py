# 阅读导航 04｜后端业务与采集
# 职责：把夹爪操作统一路由到 HAL-native 适配器；当前 select 始终返回原生后端。
# 先看：GripperRouter。
# 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。

"""Route gripper commands to PGEA Python service or legacy HAL-native backend."""

from __future__ import annotations

from typing import Any

from backend.drivers.gripper_rs485 import GripperResult
from backend.services.gripper_backend import (
    GripperBackend,
    NativeGripperAdapter,
    PgeaGripperAdapter,
    gripper_driver_kind,
)


class GripperRouter:
    """按配置将夹爪读写路由到 PGEA-2-10-O-S（Python RS485）或旧版 HAL-native（Jodell）。"""

    def __init__(
        self,
        *,
        native: NativeGripperAdapter,
        pgea: PgeaGripperAdapter | None = None,
    ) -> None:
        self._native = native
        self._pgea = pgea

    @property
    def pgea_service(self) -> Any | None:
        return self._pgea.service if self._pgea is not None else None

    def select(self, config: dict[str, Any]) -> GripperBackend:
        if self._pgea is not None and gripper_driver_kind(config) == "pgea":
            return self._pgea
        return self._native

    def backend_name(self, config: dict[str, Any]) -> str:
        return self.select(config).name

    def is_native(self, config: dict[str, Any]) -> bool:
        return self.select(config) is self._native

    def is_pgea(self, config: dict[str, Any]) -> bool:
        return self._pgea is not None and self.select(config) is self._pgea

    async def status(self, config: dict[str, Any]) -> dict[str, Any]:
        return await self.select(config).status(config)

    async def position(self, config: dict[str, Any], side: str) -> GripperResult:
        return await self.select(config).position(config, side)

    async def diagnose(self, config: dict[str, Any], side: str) -> GripperResult:
        return await self.select(config).diagnose(config, side)

    async def command(
        self,
        config: dict[str, Any],
        side: str,
        command: str,
        target_mm: float | None,
        *,
        force_pct: int | None = None,
        speed_pct: int | None = None,
        full_calibration: bool = False,
        allow_during_teleop: bool = False,
    ) -> GripperResult:
        backend = self.select(config)
        if isinstance(backend, PgeaGripperAdapter):
            return await backend.command(
                config,
                side,
                command,
                target_mm,
                force_pct=force_pct,
                speed_pct=speed_pct,
                full_calibration=full_calibration,
                allow_during_teleop=allow_during_teleop,
            )
        return await backend.command(config, side, command, target_mm)

    async def stop(self) -> None:
        if self._pgea is not None:
            await self._pgea.stop()
        await self._native.stop()
