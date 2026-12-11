# MicroMani / AppStation

`V20261211` 分支版本。

本项目由 React 操作界面、Python FastAPI 后端和 Windows C++ HAL 组成，支持微操作硬件控制、轻量化 PICO-4 双手柄遥操作（兼容旧 Omega.7 回退）、大寰 PGEA-2-10-O-S 电动夹爪控制（兼容旧 Jodell 回退）、力监测以及 4 相机 5 路同步 LeRobot 数据录制。

本仓库维护项目源码、测试、脚本和文档。真实硬件运动控制通过 DDS 连接现有 Windows `HalServer.exe`；HAL 的 HTTP 接口仅用于本地健康诊断。`V20261211` 未修改 `hal/` 原生二进制边界，克隆源码后仍需准备本机依赖、设备 SDK、运行配置和配套原生程序。

## V20261211 分支更新说明

本分支基于 `main`（`ba36f29`）创建，在保持旧平台 Windows 部署方式与原生 HAL 二进制不变的前提下，完成硬件外设升级、视觉扩展与安全加固。

### 与 `main` 分支的主要区别

| 维度 | `main` 分支（旧基线 `ba36f29`） | `V20261211` 分支（当前版本） |
| --- | --- | --- |
| **默认电动夹爪** | Jodell EPG26-006（0–26 mm），由 HAL 原生 `JodellGripperWorker.exe` / DLL 控制 | **大寰 PGEA-2-10-O-S（0–10 mm）**，Python `pyserial` Modbus-RTU 独立轮询，带 70 °C 降额 / 82 °C 过温保护；保留显式 `gripper.driver="jodell"` 回退，并在 PGEA 模式下硬隔离 HAL 串口避免 COM8/COM9 冲突 |
| **默认遥操作器** | 双 Omega.7 主手，由 C++ HAL 原生线程闭环映射 | **轻量化 PICO-4 双手柄**（零 ROS 2，优先 `xrobotoolkit_sdk` 120 Hz 轮询，兼容 UDP 49100 / Mock），通过既有 DDS 驱动 `HalServer.exe`；支持 5 档缩放、7 种除颤滤波、旋转锁，保留显式 `teleop.source="omega7"` 回退 |
| **遥操作实机安全** | 仅围绕 Omega.7 与回放/录制做门控 | 新增**夹爪对位接管**（防启动/重连/休眠松爪）、**握把全局死人开关** + 乘 `dt` 低速摇杆（全档 `< 1 mm/s`）、200 ms 看门狗、读位置失败拒绝启动（严禁全零回退），以及 PICO-4 / 回放 / 策略 / 自动执行 / Omega.7 双向互斥 |
| **视觉与录制通道** | 3 路标准相机（`global`、`wrist_left`、`wrist_right`，均为 `640×480` @ 30 Hz） | **4 物理相机 → 5 路同步录制流**（统一 30 Hz）：新增 4K `microscope`（`3840×2160` @ 30/60 fps），同帧零时差派生 `observation.images.microscope`（`1280×720`）与 `observation.images.microscope_roi`（`1024×1024` 1:1 局部缩放） |
| **前端界面与带宽** | 仅支持 3 相机预览、Omega.7 与 26 mm 夹爪起点门禁 | 新增 PICO-4 设置卡/录制快捷卡、显微 4K/ROI 设置与预览切换、PGEA 温度/电流/热保护展示；修复 26 mm 起点硬编码与 30 Hz 显微帧率误判，新增页面不可见自动暂停 MJPEG 流与 `?w=` 缩放降带宽 |
| **原生 HAL 与数据契约** | `HalServer.exe` + `JodellGripperWorker.exe`；`appstation.dual_arm.operator_sides.v2` | **`hal/` C++ 源码与运行部署边界完全不变**（无需重编 HAL）；沿用 `v2` 数据契约，新增夹爪行程/驱动与显微 ROI 几何续录一致性校验，禁止旧 26 mm 与新 10 mm 数据混录 |

### 详细变更说明

1. **电动夹爪升级为大寰 PGEA-2-10-O-S（0–10 mm）**
   - 新增 Python `pyserial` Modbus-RTU 驱动与独立后台轮询服务（[pgea_modbus.py](backend/core/pgea_modbus.py)、[gripper_pgea.py](backend/drivers/gripper_pgea.py)、[pgea_gripper_service.py](backend/services/pgea_gripper_service.py)），支持初始化找零、清错、位置/电流/电机温度采集、热降额（70 °C）/ 过温保护（82 °C）与 12 列原始采样落盘。
   - 默认驱动为 `gripper.driver="pgea"`（行程 `10 mm`，录制起点 `storage.recordStartGripperMm=10.0`），保留 `gripper.driver="jodell"` 显式回退路径；在 PGEA 模式下于执行层强制关闭 HAL 原生 Jodell 夹爪遥操作，避免 COM8/COM9 串口争抢。
   - 自动迁移旧版未显式声明驱动的 26 mm 配置至 PGEA 10 mm，并在续录元信息校验中拒绝 Jodell 26 mm 与 PGEA 10 mm 混录。
2. **轻量化 PICO-4 双手柄 6-DoF 遥操作（零 ROS 2 依赖）**
   - 新增纯 Python 遥操作映射与除颤引擎（[teleop_pico/](backend/teleop_pico/)、[pico_teleop.py](backend/services/pico_teleop.py)），优先直连 `xrobotoolkit_sdk`（120 Hz 轮询），同时兼容 UDP 49100 JSON 与本地 Mock 离线联调；运动目标经现有 HAL DDS `motion.replay_absolute_target` / `motion.teleop_stop_side` 下发，无需重编 `HalServer.exe`。
   - 支持 5 档微操比例（`1:1`、`1:6.7`、`1:20`、`1:100`、`1:500`）、旋转锁定、7 种抗抖滤波（`one_euro`、`ema`、`butterworth_lowpass`、`biquad_notch_lowpass`、`moving_average`、`kalman_cv`、`none`）及前端设置卡/录制快捷卡热切换（[PicoTeleopCard.tsx](frontend/src/views/settings/PicoTeleopCard.tsx)、[PicoTeleopQuickCard.tsx](frontend/src/components/record/PicoTeleopQuickCard.tsx)）。
   - **实机安全保护**：
     - 夹爪**对位接管**（`pickupEnabled=true`, 容差 `0.5 mm`）：启动、断线重连、手柄休眠、急停或看门狗恢复后，须先将扳机开度对准夹爪当前实测开口再跟随，防止瞬间松爪掉落工件；
     - 握把作为**全局死人开关**（`requireForJoystick=true`），松开握把同步冻结位姿与摇杆；摇杆采用乘 `dt` 的速率模式，默认全档位线速度 `< 1 mm/s`（`0.8 / 0.4 / 0.2 / 0.05 / 0.01 mm/s`）；
     - 200 ms 新鲜度看门狗、浏览器控制租约与急停/力安全锁存拦截、读位置失败直接拒绝启动（严禁回退全零）、以及 PICO-4 / 数据集回放 / 策略执行 / 自动执行 / Omega.7 之间的双向互斥；保留显式切换 `teleop.source="omega7"` 回退路径。
3. **新增第 4 路 4K 显微相机 → 5 路 LeRobot 同步录制流（统一 30 Hz）**
   - 物理相机为 4 路：`global`（`640×480`）、`wrist_left`（`640×480`）、`wrist_right`（`640×480`）、`microscope`（4K `3840×2160` @ 30 或 60 fps，默认 30 fps）。
   - 录制时由同一同步 4K 显微帧零时差派生 `observation.images.microscope`（`1280×720` 全视野）与 `observation.images.microscope_roi`（`1024×1024` 1:1 局部缩放 ROI），总计 5 路 30 Hz 视频流；同步支持实时 `microscope_roi` MJPEG 预览与 `?w=` 缩放、ROI 中心/尺寸配置、复核回看及 ROI 几何续录一致性校验。
4. **旧平台缺陷修复与带宽优化**
   - 修复录制起点门禁 26 mm 夹爪硬编码、显微相机 30 Hz 帧率健康误判、相机断线重连旧帧缓存未清理、后台页面 MJPEG 流持续占用带宽（新增 [useDocumentVisible.ts](frontend/src/hooks/useDocumentVisible.ts)）以及多处前后端状态/接口契约不一致问题。

## 项目结构

| 目录 | 职责 |
| --- | --- |
| `frontend/` | React + TypeScript + Zustand 操作界面、遥测、4 相机 + 显微 ROI 预览、PICO-4 遥操作控制及录制页面 |
| `backend/` | Python FastAPI API、PGEA 串口服务、轻量化 PICO-4 遥操作桥接、数据录制、回放及策略接口 |
| `backend/teleop_pico/` | 零 ROS 2 的 PICO-4 坐标映射、除颤滤波（7 种）与 XRoboToolkit 轮询模块 |
| `backend/hal_client/`、`backend/native/` | Python 到原生 HAL 的 DDS 控制与遥测通信 |
| `hal/` | Windows C++20 硬件访问、传统 Omega.7 遥操作、运动及力安全保护（本分支未变更原生代码） |
| `scripts/` | 启停、构建辅助、部署与诊断工具 |
| `docs/` | 架构、协议、数据契约、操作说明与历史验证记录 |

## 代码阅读

第一次阅读请打开 [中文代码阅读指南](docs/CODE_READING_GUIDE.md)，再用 [完整源码索引](docs/SOURCE_INDEX.md) 定位文件职责与关键符号。每个自有源码、测试和脚本文件的开头也有“阅读导航”。

| 阅读顺序 | 内容 | 入口 |
| --- | --- | --- |
| 1 | 界面启动和页面路由 | [main.tsx](frontend/src/main.tsx)、[App.tsx](frontend/src/App.tsx) |
| 2 | 前端类型、数据连接和操作 | [types.ts](frontend/src/types.ts)、[telemetry.ts](frontend/src/stores/telemetry.ts)、[API](frontend/src/api/index.ts) |
| 3 | 后端入口、服务装配与配置 | [app.py](backend/app.py)、[app_factory.py](backend/app_factory.py)、[config.py](backend/core/config.py) |
| 4 | PGEA 夹爪与 PICO-4 遥操作 | [pgea_gripper_service.py](backend/services/pgea_gripper_service.py)、[pico_teleop.py](backend/services/pico_teleop.py)、[mapper.py](backend/teleop_pico/mapper.py) |
| 5 | 业务控制与 5 路视觉数据录制 | [command_service.py](backend/services/command_service.py)、[dataset_recorder.py](backend/services/dataset_recorder.py)、[camera_roles.py](backend/core/camera_roles.py) |
| 6 | Python 与 HAL 的 DDS 通信 | [dds_client.py](backend/hal_client/dds_client.py)、[DDS 说明](docs/dds-bridge.md) |
| 7 | 原生运动与力安全（HAL） | [HalServer.cpp](hal/src/HalServer.cpp)、[NativeTeleopController.cpp](hal/src/NativeTeleopController.cpp)、[ForceSafetyLatch.cpp](hal/src/ForceSafetyLatch.cpp) |
| 8 | 回归测试 | [PGEA 测试](backend/tests/test_pgea_gripper.py)、[PICO-4 测试](backend/tests/test_pico_teleop.py)、[显微 ROI 测试](backend/tests/test_microscope_camera.py)、[前端升级回归](frontend/src/upgradeFeatures.test.tsx) |
| 9 | 构建和运行脚本 | [Start-App.cmd](Start-App.cmd)、[start-stack.ps1](scripts/start-stack.ps1)、[HAL 说明](hal/README.md) |

阅读不需要启动硬件。启动、停止、模型部署和设备探测脚本的作用见阅读指南；脚本中的本机 SDK、模型及 Conda 路径需要与实际安装对应。

## 环境与启动

完整硬件运行环境为 Windows，需准备以下依赖：

- Python 3.12+，项目虚拟环境位于 `backend/.venv/`；后端依赖（含 `pyserial>=3.5`、`opencv-python>=4.10.0`）及 `dev`、`dataset` 可选依赖见 [pyproject.toml](backend/pyproject.toml)。
- 若使用 PICO-4 默认 `xrobotoolkit` 数据源：在 Windows Python 环境中安装 `xrobotoolkit-sdk` 并运行 `XRoboToolkit-PC-Service`（或切换为 UDP 49100 JSON / Mock 模式）。
- 与前端锁文件兼容的 Node.js / npm；在仓库根目录执行 `npm --prefix frontend ci` 安装前端依赖。
- 复用既有配套 Windows `HalServer.exe`（`V20261211` 未改动 `hal/`，无需重新编译 HAL）；仅在回退传统 Omega.7 + Jodell 模式或修改 C++ HAL 时才需准备 MSVC C++20、Fast-DDS、LTDMC、Force Dimension、Jodell SDK 及 `JodellGripperWorker.exe`。构建与配置见 [DDS 说明](docs/dds-bridge.md)及[数据契约与部署说明](docs/data-contract-and-deployment.md)。

准备好现场配置和原生程序后，从仓库根目录运行：

```powershell
.\Start-App.cmd
```

该入口调用 `scripts/launch-app.ps1`，启动或复用应用服务并打开浏览器；真实运行使用 `APPSTATION_HAL_MODE=real` 和 DDS。停止入口为 `Stop-App.cmd`。启动和停止均会影响本项目服务，执行前应结束录制及设备操作。

前后端默认监听 `0.0.0.0`。使用 `Start-App.cmd` 启动后，局域网电脑通过 `http://<服务电脑的局域网 IPv4>:5174` 访问；前端 API 和 WebSocket 自动连接同一主机的 `18082` 端口。Windows 防火墙需要允许局域网访问这两个端口。修改启动参数 `BackendPort` 时，`start-stack.ps1` 会同步前端连接端口；单独构建可设置 `VITE_BACKEND_PORT`，显式的 `VITE_API_BASE` / `VITE_WS_URL` 仍可覆盖默认地址。

## 数据与部署边界

- 数据集和 Policy API 使用 `appstation.dual_arm.operator_sides.v2`：操作者左（硬件右）在前，操作者右（硬件左）在后；原始 HAL 遥测保持硬件侧顺序。
- 运动脉冲为 12 维，含夹爪的策略状态及动作是 14 维；界面平移单位为 μm、旋转为 degree，LeRobot 旋转单位为 mdeg，夹爪单位为 mm（PGEA 默认 0–10 mm，ICF 最小保护开度 1.02 mm）。
- 视觉通道固定为 4 物理相机 / 5 路录制流（`global`、`wrist_left`、`wrist_right`、`microscope`、`microscope_roi`），相机角色不随机械臂左右侧机械交换。
- 力传感器默认来源是 `hkvl_serial`，保留显式 NI-DAQ 配置。历史数据缺少兼容契约、夹爪行程不匹配或显微 ROI 几何不一致时，不能直接续录或用作数值策略输入。
- `V20261211` 未修改 `hal/`；若后续修改 HAL，正式部署前仍须同步构建并部署同源的 `HalServer.exe` 与 `JodellGripperWorker.exe`，native DDS 变更还需重建传输 DLL。无 SDK 骨架不能作为实机程序发布。

完整约束及已知未验证范围见[上传契约](docs/github-upload-contract.md)和[数据契约与部署说明](docs/data-contract-and-deployment.md)。

## 验证

在仓库根目录使用项目环境执行：

```powershell
# 后端核心升级与契约回归
backend/.venv/Scripts/python.exe -m pytest backend/tests/test_pgea_gripper.py backend/tests/test_pico_teleop.py backend/tests/test_microscope_camera.py backend/tests/test_units.py backend/tests/test_data_contract.py -q

# 前端类型检查、代码规范、生产构建与单元测试
npm --prefix frontend run typecheck
npm --prefix frontend run lint
npm --prefix frontend run build
npm --prefix frontend test -- --run
```

`V20261211` 分支离线验证记录（2026-12-12，Linux 离线环境）：

- **后端静态检查**：Ruff 对全部新增及核心修改模块检查通过（0 报错）。
- **后端测试**：Pytest 全量套件（排除依赖 Windows PowerShell 的 `test_hal_native_acceptance_report.py` 及可选 `lerobot` 包的 `test_process_video_encoder.py`）**1785 项通过、0 失败**（39 项既有环境跳过）。
- **前端检查与测试**：`tsc -b`、`eslint . --max-warnings=0`、`vite build` 全部通过；Vitest **61/61 文件、588/588 用例通过**。

**待 Windows 实机验收（离线测试不代表实机安全与性能已验收）**：
- Windows 下 PGEA-2-10-O-S 真实 RS485（COM8/COM9）通信、初始化找零、开合精度与热降额/过温保护；
- Windows 下 `xrobotoolkit-sdk` + `XRoboToolkit-PC-Service` 连接 PICO-4 实机手柄，验证双臂映射方向、夹爪对位接管手感、握把死人开关 + 摇杆微调、200 ms 看门狗停机以及与 `HalServer.exe` 的 DDS 联动；
- 4K 显微相机真实 UVC 采集帧率（30/60 fps）及 4 相机 5 路同步 30 Hz LeRobot 视频编码落盘性能。

## 源码同步范围

2026-12-12 对本仓库 `main` 的源码快照 `06092f9` 与本地工作区逐文件核对：565 个文件路径和 Git 内容哈希全部一致，无漏传或额外文件。其中 460 个文件仅存在本地 CRLF 与 Git LF 换行差异，其余 105 个文件逐字节一致。本节记录的是此次 README 更新前的核对基线。

以下本机文件有意不上传，不属于漏传源码：

- `backend/.venv/`、`frontend/node_modules/` 等依赖目录。
- `backend/runtime/`、`frontend/.env.local` 等现场配置、运行数据和日志。
- `hal/vendor/`、本地 vendor DLL、编译输出、缓存和前端 `dist/`。
- `output/`、临时调试目录、本机硬件资料，以及 `backend/app.py.bak_cc_20261016_1620` 备份。

源码范围以 [.gitignore](.gitignore) 和上传契约为准；部署机器仍需单独准备上述运行依赖。有关夹爪电流反馈与夹持力估算的新增说明见 [EPG26-006 反馈说明](docs/jodell-epg26-006-force-feedback.md)。

## 历史记录

早期同步与检查结果见 [2026-09-09 本地更新记录](docs/LOCAL_UPDATE_2026-09-09.md)。

`xie` 分支的源码范围、验证、部署限制与回退说明见 [2026-09-18 上传记录](docs/xie-upload-2026-09-18.md)。
