# MicroMani / AppStation

V20261211版本
本项目由 React 操作界面、Python FastAPI 后端和 Windows C++ HAL 组成，支持微操作硬件控制、Omega.7 遥操作、力监测与 LeRobot 数据录制。

本仓库维护项目源码、测试、脚本和文档。真实硬件控制通过 DDS 连接 HAL；HAL 的 HTTP 接口仅用于本地健康诊断。克隆源码后仍需准备本机依赖、设备 SDK、运行配置和配套原生程序。

## 项目结构

| 目录 | 职责 |
| --- | --- |
| `frontend/` | React + TypeScript + Zustand 操作界面、遥测、相机预览及录制页面 |
| `backend/` | Python FastAPI API、业务控制、数据录制、回放及策略接口 |
| `backend/hal_client/`、`backend/native/` | Python 到原生 HAL 的 DDS 控制与遥测通信 |
| `hal/` | Windows C++20 硬件访问、Omega.7 遥操作、运动及力安全保护 |
| `scripts/` | 启停、构建辅助、部署与诊断工具 |
| `docs/` | 架构、协议、数据契约、操作说明与历史验证记录 |

## 代码阅读

第一次阅读请打开 [中文代码阅读指南](docs/CODE_READING_GUIDE.md)，再用 [完整源码索引](docs/SOURCE_INDEX.md) 定位文件职责与关键符号。每个自有源码、测试和脚本文件的开头也有“阅读导航”。

| 阅读顺序 | 内容 | 入口 |
| --- | --- | --- |
| 1 | 界面启动和页面路由 | [main.tsx](frontend/src/main.tsx)、[App.tsx](frontend/src/App.tsx) |
| 2 | 前端类型、数据连接和操作 | [types.ts](frontend/src/types.ts)、[telemetry.ts](frontend/src/stores/telemetry.ts)、[API](frontend/src/api/index.ts) |
| 3 | 后端入口、服务装配与配置 | [app.py](backend/app.py)、[app_factory.py](backend/app_factory.py)、[config.py](backend/core/config.py) |
| 4 | 业务控制与数据录制 | [command_service.py](backend/services/command_service.py)、[dataset_recorder.py](backend/services/dataset_recorder.py) |
| 5 | Python 与 HAL 的 DDS 通信 | [dds_client.py](backend/hal_client/dds_client.py)、[DDS 说明](docs/dds-bridge.md) |
| 6 | 原生遥操作与力安全 | [HalServer.cpp](hal/src/HalServer.cpp)、[NativeTeleopController.cpp](hal/src/NativeTeleopController.cpp)、[ForceSafetyLatch.cpp](hal/src/ForceSafetyLatch.cpp) |
| 7 | 回归测试 | [后端测试](backend/tests)、[前端测试示例](frontend/src/App.test.tsx)、[力核心测试](hal/tests/ForceCoreTests.cpp) |
| 8 | 构建和运行脚本 | [Start-App.cmd](Start-App.cmd)、[start-stack.ps1](scripts/start-stack.ps1)、[HAL 说明](hal/README.md) |

阅读不需要启动硬件。启动、停止、模型部署和设备探测脚本的作用见阅读指南；脚本中的本机 SDK、模型及 Conda 路径需要与实际安装对应。

## 环境与启动

完整硬件运行环境为 Windows，需准备以下依赖：

- Python 3.12+，项目虚拟环境位于 `backend/.venv/`；后端依赖及 `dev`、`dataset` 可选依赖见 [pyproject.toml](backend/pyproject.toml)。
- 与前端锁文件兼容的 Node.js / npm；在仓库根目录执行 `npm --prefix frontend ci` 安装前端依赖。
- MSVC C++20 工具链、Fast-DDS / Fast-CDR，以及设备所需的 LTDMC、Force Dimension 和 Jodell SDK / DLL。
- 与当前源码配套的 `HalServer.exe`、`JodellGripperWorker.exe` 和后端 Fast-DDS 传输 DLL。构建与配置见 [DDS 说明](docs/dds-bridge.md)及[数据契约与部署说明](docs/data-contract-and-deployment.md)。构建脚本含 Visual Studio Community 和 `F:\opt\ros\jazzy` 路径，使用前应核对本机安装。

准备好现场配置和原生程序后，从仓库根目录运行：

```powershell
.\Start-App.cmd
```

该入口调用 `scripts/launch-app.ps1`，启动或复用应用服务并打开浏览器；真实运行使用 `APPSTATION_HAL_MODE=real` 和 DDS。停止入口为 `Stop-App.cmd`。启动和停止均会影响本项目服务，执行前应结束录制及设备操作。

前后端默认监听 `0.0.0.0`。使用 `Start-App.cmd` 启动后，局域网电脑通过 `http://<服务电脑的局域网 IPv4>:5174` 访问；前端 API 和 WebSocket 自动连接同一主机的 `18082` 端口。Windows 防火墙需要允许局域网访问这两个端口。修改启动参数 `BackendPort` 时，`start-stack.ps1` 会同步前端连接端口；单独构建可设置 `VITE_BACKEND_PORT`，显式的 `VITE_API_BASE` / `VITE_WS_URL` 仍可覆盖默认地址。

## 数据与部署边界

- 数据集和 Policy API 使用 `appstation.dual_arm.operator_sides.v2`：操作者左（硬件右）在前，操作者右（硬件左）在后；原始 HAL 遥测保持硬件侧顺序。
- 运动脉冲为 12 维，含夹爪的策略状态及动作是 14 维；界面平移单位为 μm、旋转为 degree，LeRobot 旋转单位为 mdeg。
- 力传感器默认来源是 `hkvl_serial`，保留显式 NI-DAQ 配置。历史数据缺少兼容契约时不能直接续录或用作数值策略输入。
- HAL 变更后，正式部署前须同步构建并部署同源的 `HalServer.exe` 与 `JodellGripperWorker.exe`；native DDS 变更还需重建传输 DLL。无 SDK 骨架不能作为实机程序发布。

完整约束及已知未验证范围见[上传契约](docs/github-upload-contract.md)和[数据契约与部署说明](docs/data-contract-and-deployment.md)。

## 验证

在仓库根目录使用已有项目环境执行：

```powershell
backend/.venv/Scripts/python.exe -m pytest backend/tests/test_units.py backend/tests/test_data_contract.py backend/tests/test_hal_source_contracts.py -q
npm --prefix frontend run build
```

2026-12-12 源码上传时，上述后端回归 **143 项通过**，前端类型检查及生产构建通过。这是专项验证，不代表完整测试套件或实机验收；本次同步没有部署或启动硬件，也未重新编译 HAL。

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
