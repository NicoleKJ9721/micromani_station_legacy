/*
 * 升级功能与缺陷修复回归测试：
 * - PGEA-2-10-O-S 10mm 录制起点门禁修复与热保护展示
 * - PICO-4 遥操作状态投影、预检拦截与快捷档位面板
 * - 4 相机 + 第 5 路显微局部缩放 ROI 预览、Dashboard 展示与 30Hz 帧率判定修复
 * - 页面不可见时暂停 MJPEG 流与 ?w= 缩放 URL 参数
 */
import { act, cleanup, fireEvent, render, renderHook, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { defaultConfig, defaultDiagnostics, PICO_TELEOP_FILTERS, PICO_TELEOP_PRESETS } from './data'
import { deriveHardwareStatusRows } from './hardwareStatus'
import { useLiveCameraSnapshot } from './hooks/useLiveCameraSnapshot'
import { normalizeConfig, useTelemetryStore } from './stores/telemetry'
import type { AppConfig, TelemetryFrame } from './types'
import CameraPanel from './components/record/CameraPanel'
import EpisodeControlPanel from './components/record/EpisodeControlPanel'
import PicoTeleopQuickCard from './components/record/PicoTeleopQuickCard'
import PreCheckModal from './components/record/PreCheckModal'
import { DashboardView } from './views/DashboardView'
import { GripperCard } from './views/settings/GripperCards'
import { MicroscopeCameraCard } from './views/settings/MicroscopeCameraCard'
import { PicoTeleopCard } from './views/settings/PicoTeleopCard'
import { StorageCard } from './views/settings/StorageCard'

const initialState = useTelemetryStore.getState()

afterEach(() => {
  cleanup()
  useTelemetryStore.setState(initialState, true)
  vi.restoreAllMocks()
})

describe('PGEA-2-10-O-S 10mm 录制起点门禁与热状态', () => {
  it('PGEA 10mm 夹爪张开到 9.5mm 时直接放行录制，不再被旧 26mm 硬编码卡死', () => {
    const onStartSession = vi.fn()
    const cfg = structuredClone(defaultConfig)
    cfg.gripper.driver = 'pgea'
    cfg.gripper.strokeMm = 10
    cfg.storage.recordStartGripperMm = 10
    useTelemetryStore.setState((state) => ({
      config: cfg,
      frame: { ...state.frame, gripperPositions: [9.5, 9.5] },
      recordSession: {
        ...state.recordSession,
        phase: 'idle',
        participation: { version: 'appstation.participation.v1', arms: ['left'], grippers: ['left'] },
      },
    }))

    render(<EpisodeControlPanel onStartSession={onStartSession} />)
    fireEvent.click(screen.getByRole('button', { name: '开始采集会话' }))
    expect(onStartSession).toHaveBeenCalledTimes(1)
    expect(screen.queryByRole('dialog', { name: '夹爪未张开' })).not.toBeInTheDocument()
  })

  it('PGEA 夹爪仅张开 5.0mm 时弹窗提示 10 mm（而非 26 mm）', () => {
    const onStartSession = vi.fn()
    const cfg = structuredClone(defaultConfig)
    useTelemetryStore.setState((state) => ({
      config: cfg,
      frame: { ...state.frame, gripperPositions: [5.0, 5.0] },
      recordSession: {
        ...state.recordSession,
        phase: 'idle',
        participation: { version: 'appstation.participation.v1', arms: ['left'], grippers: ['left'] },
      },
    }))

    render(<EpisodeControlPanel onStartSession={onStartSession} />)
    fireEvent.click(screen.getByRole('button', { name: '开始采集会话' }))
    expect(onStartSession).not.toHaveBeenCalled()
    const dialog = screen.getByRole('dialog', { name: '夹爪未张开' })
    expect(dialog).toHaveTextContent('10 mm')
    expect(dialog).not.toHaveTextContent('26 mm')
  })
})

describe('4 相机 + 5 路显微 ROI 预览与统一 30 Hz 配置', () => {
  it('录制相机面板在启用显微 ROI 后渲染全部 5 路视觉槽位，且 30 Hz 显微帧率显示为绿色', () => {
    const cfg = structuredClone(defaultConfig)
    cfg.cameras.microscopeEnabled = true
    cfg.cameras.microscopeIdentity = 'usb-microscope-4k'
    cfg.cameras.microscopeCaptureFps = 30
    cfg.cameras.microscopeRoiEnabled = true
    cfg.cameras.microscopeRoiCenter = [1920, 1080]
    cfg.cameras.microscopeRoiSize = [1024, 1024]

    useTelemetryStore.setState((state) => ({
      config: cfg,
      frame: {
        ...state.frame,
        cameras: [
          { key: 'global', label: '全局相机', fps: 30.0, timestampSkewMs: 1, frameAgeMs: 10, health: 'ok' },
          { key: 'wrist_left', label: '左腕相机', fps: 30.0, timestampSkewMs: 1, frameAgeMs: 10, health: 'ok' },
          { key: 'wrist_right', label: '右腕相机', fps: 30.0, timestampSkewMs: 1, frameAgeMs: 10, health: 'ok' },
          { key: 'microscope', label: '显微相机', fps: 29.8, timestampSkewMs: 1, frameAgeMs: 12, health: 'ok' },
        ],
      },
    }))

    render(
      <MemoryRouter>
        <CameraPanel />
      </MemoryRouter>,
    )

    expect(screen.getByText('4 相机 · 5 路录制流')).toBeInTheDocument()
    expect(screen.getByText('显微相机')).toBeInTheDocument()
    expect(screen.getByText('显微局部缩放 ROI')).toBeInTheDocument()
    expect(screen.getByText('4K · 30 fps')).toBeInTheDocument()
    expect(screen.getByText('中心 (1920, 1080)')).toBeInTheDocument()

    // 显微 29.8 Hz 在 30 Hz 模式下应使用 success 绿色而非 danger 红色
    const microFpsEl = document.querySelector('.record-camera-microscope .record-camera-fps') as HTMLElement
    expect(microFpsEl.style.color).toBe('var(--color-success)')
  })

  it('Dashboard 展示显微预览、ROI 切换按钮、PICO-4 遥操作状态与 PGEA 电机温度', () => {
    const cfg = structuredClone(defaultConfig)
    cfg.cameras.microscopeEnabled = true
    cfg.cameras.microscopeRoiEnabled = true
    useTelemetryStore.setState((state) => ({
      config: cfg,
      telemetryLink: { state: 'live', lastFrameReceivedAt: Date.now() },
      frame: {
        ...state.frame,
        halOk: true,
        wsOk: true,
        gripperPositions: [9.8, 9.9],
        gripperStatus: {
          driver: 'pgea',
          pgeaManaged: true,
          running: true,
          sides: {
            left: { ok: true, positionMm: 9.8, motorTempC: 37.5, thermalState: 'normal', initialized: true },
            right: { ok: true, positionMm: 9.9, motorTempC: 39.0, thermalState: 'normal', initialized: true },
          },
        },
        picoTeleop: {
          active: true,
          running: true,
          connected: true,
          source: 'xrobotoolkit',
          mode: 'hybrid',
          inputFrame: 'openxr',
          gearIndex: 1,
          gearName: '2档 精细',
          gearScale: 0.1,
          rotationLocked: false,
          filterType: 'one_euro',
          filterEnabled: true,
          estopLatched: false,
          forceLatched: false,
          watchdogTripped: false,
          frameAgeMs: 12,
          loopHz: 60,
          framesReceived: 100,
          commandsSent: 95,
          error: '',
          left: { tracked: true, clutch: true, trigger: 0, grip: 1, stick: [0, 0], connected: true },
          right: { tracked: true, clutch: false, trigger: 0, grip: 0, stick: [0, 0], connected: true },
        },
        cameras: [
          { key: 'global', label: '全局相机', fps: 30, timestampSkewMs: 1, frameAgeMs: 10, health: 'ok' },
          { key: 'wrist_left', label: '左腕相机', fps: 30, timestampSkewMs: 1, frameAgeMs: 10, health: 'ok' },
          { key: 'wrist_right', label: '右腕相机', fps: 30, timestampSkewMs: 1, frameAgeMs: 10, health: 'ok' },
          { key: 'microscope', label: '显微相机', fps: 30, timestampSkewMs: 1, frameAgeMs: 10, health: 'ok' },
        ],
      },
    }))

    render(
      <MemoryRouter>
        <DashboardView />
      </MemoryRouter>,
    )

    expect(screen.getByText('PICO-4 遥操作')).toBeInTheDocument()
    expect(screen.getByText('2档 精细')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /显微局部 ROI/ })).toBeInTheDocument()
    expect(screen.getAllByText(/PGEA 夹爪/).length).toBe(2)
    expect(screen.getAllByText(/38°C|37\.5°C|39°C/).length).toBe(2)
  })

  it('StorageCard 启用显微通道后仍允许保持 30 Hz 录制 FPS，且可配置起点夹爪开度', () => {
    const cfg = structuredClone(defaultConfig)
    cfg.cameras.microscopeEnabled = true
    cfg.storage.recordFps = 30
    cfg.storage.recordStartGripperMm = 10
    render(<StorageCard config={cfg} updateConfig={vi.fn()} focusHash="" />)
    const fpsInput = screen.getByLabelText('录制 FPS') as HTMLInputElement
    expect(fpsInput).not.toBeDisabled()
    expect(fpsInput.value).toBe('30')
    expect(screen.getByText('10 mm')).toBeInTheDocument()
  })

  it('MicroscopeCameraCard 展示 4K 30/60fps 选择与 ROI 中心/尺寸输入', () => {
    const cfg = structuredClone(defaultConfig)
    cfg.cameras.microscopeIdentity = 'usb-4k'
    cfg.cameras.microscopeEnabled = true
    render(<MicroscopeCameraCard config={cfg} updateConfig={vi.fn()} focusHash="" />)
    expect(screen.getByText('4K · 30 fps')).toBeInTheDocument()
    expect(screen.getByText('ROI 1024×1024 (1:1)')).toBeInTheDocument()
    expect(screen.getByLabelText('ROI 中心 X (px)')).toHaveValue(1920)
    expect(screen.getByLabelText('ROI 中心 Y (px)')).toHaveValue(1080)
  })
})

describe('PICO-4 硬件状态投影与录制预检', () => {
  it('deriveHardwareStatusRows 正确投影 PICO-4、显微相机与 PGEA 热状态', () => {
    const cfg = structuredClone(defaultConfig)
    cfg.cameras.microscopeEnabled = true
    cfg.cameras.microscopeCaptureFps = 30
    const frame: TelemetryFrame = {
      ...structuredClone(initialState.frame),
      halOk: true,
      wsOk: true,
      cameras: [
        { key: 'global', label: '全局相机', fps: 30, timestampSkewMs: 0, frameAgeMs: 10, health: 'ok' },
        { key: 'wrist_left', label: '左腕相机', fps: 30, timestampSkewMs: 0, frameAgeMs: 10, health: 'ok' },
        { key: 'wrist_right', label: '右腕相机', fps: 30, timestampSkewMs: 0, frameAgeMs: 10, health: 'ok' },
        { key: 'microscope', label: '显微相机', fps: 29.5, timestampSkewMs: 0, frameAgeMs: 10, health: 'ok' },
      ],
      gripperStatus: {
        driver: 'pgea',
        pgeaManaged: true,
        running: true,
        sides: {
          left: { ok: true, positionMm: 10, motorTempC: 40, thermalState: 'normal', initialized: true },
          right: { ok: true, positionMm: 10, motorTempC: 67, thermalState: 'derated', initialized: true },
        },
      },
      picoTeleop: {
        active: true,
        running: true,
        connected: true,
        source: 'xrobotoolkit',
        mode: 'hybrid',
        inputFrame: 'openxr',
        gearIndex: 2,
        gearName: '3档 常规',
        gearScale: 0.25,
        rotationLocked: true,
        filterType: 'one_euro',
        filterEnabled: true,
        estopLatched: false,
        forceLatched: false,
        watchdogTripped: false,
        frameAgeMs: 8,
        loopHz: 60,
        framesReceived: 50,
        commandsSent: 50,
        error: '',
        left: { tracked: true, clutch: false, trigger: 0, grip: 0, stick: [0, 0], connected: true },
        right: { tracked: true, clutch: false, trigger: 0, grip: 0, stick: [0, 0], connected: true },
      },
    }
    const rows = deriveHardwareStatusRows(frame, cfg, { state: 'live', lastFrameReceivedAt: Date.now() })
    expect(rows.find((r) => r.key === 'camera-microscope')).toMatchObject({ tone: 'ok', value: '29.5 Hz' })
    expect(rows.find((r) => r.key === 'pico-teleop')).toMatchObject({ tone: 'ok', value: '3档 常规 · 锁旋' })
    expect(rows.find((r) => r.key === 'gripper')).toMatchObject({ name: 'PGEA 夹爪 左/右', tone: 'warn' })
  })

  it('PreCheckModal 在 PICO-4 模式下由 PICO-4 在线与看门狗状态决定是否放行', () => {
    const cfg = structuredClone(defaultConfig)
    cfg.teleop.source = 'pico'
    cfg.force.source = 'nidaq'
    useTelemetryStore.setState((state) => ({
      config: cfg,
      diagnostics: structuredClone(defaultDiagnostics).map((d) => (d.key === 'gripper' ? { ...d, status: 'ok' } : d)),
      telemetryLink: { state: 'live', lastFrameReceivedAt: Date.now() },
      recordSession: { ...state.recordSession, participation: undefined, resetReturnedSides: ['left'] },
      frame: {
        ...state.frame,
        halOk: true,
        wsOk: true,
        forceStatus: undefined,
        motionEnabled: { left: true, right: true },
        motionAxisEnabled: { left: Array(6).fill(true), right: Array(6).fill(true) },
        cameras: state.frame.cameras.map((c) => ({ ...c, fps: 30, health: 'ok' as const })),
        picoTeleop: {
          active: true,
          running: true,
          connected: true,
          source: 'xrobotoolkit',
          mode: 'hybrid',
          inputFrame: 'openxr',
          gearIndex: 1,
          gearName: '2档 精细',
          gearScale: 0.1,
          rotationLocked: false,
          filterType: 'one_euro',
          filterEnabled: true,
          estopLatched: false,
          forceLatched: false,
          watchdogTripped: true, // 看门狗超时时必须阻止开始
          frameAgeMs: 450,
          loopHz: 60,
          framesReceived: 10,
          commandsSent: 10,
          error: '',
          left: { tracked: false, clutch: false, trigger: 0, grip: 0, stick: [0, 0], connected: false },
          right: { tracked: false, clutch: false, trigger: 0, grip: 0, stick: [0, 0], connected: false },
        },
      },
    }))

    render(
      <MemoryRouter>
        <PreCheckModal open onConfirm={vi.fn()} onCancel={vi.fn()} />
      </MemoryRouter>,
    )
    fireEvent.click(screen.getByRole('checkbox', { name: '已完成' }))
    expect(screen.getByRole('button', { name: '确认开始' })).toBeDisabled()

    act(() => {
      useTelemetryStore.setState((state) => ({
        frame: {
          ...state.frame,
          picoTeleop: { ...state.frame.picoTeleop!, watchdogTripped: false, frameAgeMs: 10 },
        },
      }))
    })
    expect(screen.getByRole('button', { name: '确认开始' })).toBeEnabled()
  })
})

describe('相机预览流生命周期钩子', () => {
  it('mockMode 下保持安全关闭，且支持 microscope_roi 键和 width 参数选项', () => {
    const { result } = renderHook(() => useLiveCameraSnapshot('microscope_roi', 'ok', { width: 512 }))
    expect(result.current.liveImageEnabled).toBe(false)
    expect(result.current.snapshotUrl).toBeNull()
  })
})

describe('前后端跨层契约回归：PICO-4 配置、档位、滤波与 PGEA 热保护', () => {
  it('normalizeConfig 深合并旧版不完整 teleop.pico 与 gripper 热保护默认值', () => {
    const partial = structuredClone(defaultConfig) as unknown as Record<string, unknown>
    ;(partial.teleop as Record<string, unknown>).pico = { source: 'udp', udpPort: 49200 }
    delete (partial.gripper as Record<string, unknown>).derateC
    const normalized = normalizeConfig(partial as unknown as AppConfig)
    expect(normalized.teleop.pico?.source).toBe('udp')
    expect(normalized.teleop.pico?.udpPort).toBe(49200)
    expect(normalized.teleop.pico?.clutch.mode).toBe('hold')
    expect(normalized.teleop.pico?.filter.method).toBe('one_euro')
    expect(normalized.teleop.pico?.deadzone.translationM).toBe(0.0005)
    expect(normalized.teleop.pico?.gripper.invertTrigger).toBe(true)
    expect(normalized.gripper.derateC).toBe(70)
    expect(normalized.gripper.releaseC).toBe(82)
  })

  it('PicoTeleopCard 与 PicoTeleopQuickCard 使用后端精确档位与 7 种滤波器枚举，且容忍缺失手柄对象', () => {
    const cfg = structuredClone(defaultConfig)
    // 模拟未填充 left/right 的部分后端状态，确保渲染不崩溃
    const partialPico = {
      active: true,
      running: true,
      connected: true,
      source: 'xrobotoolkit',
      mode: 'hybrid',
      inputFrame: 'openxr',
      gearPreset: 'normal',
      gearIndex: 2,
      gearName: '1:20 (Normal)',
      gearScale: 0.05,
      rotationLocked: false,
      filterType: 'biquad_notch_lowpass',
      filterEnabled: true,
      estopLatched: false,
      forceLatched: false,
      watchdogTripped: false,
      frameAgeMs: 10,
      loopHz: 50,
      framesReceived: 42,
      commandsSent: 15,
      error: '',
    }

    render(
      <PicoTeleopCard
        config={cfg}
        picoTeleop={partialPico}
        updateConfig={vi.fn()}
        focusHash=""
        injectLog={vi.fn()}
      />,
    )
    for (const preset of PICO_TELEOP_PRESETS) {
      expect(screen.getByRole('button', { name: preset.label })).toBeInTheDocument()
    }
    const filterSelects = screen.getAllByRole('combobox')
    const filterOptionValues = Array.from(filterSelects[4].querySelectorAll('option')).map((o) => o.getAttribute('value'))
    expect(filterOptionValues).toEqual(PICO_TELEOP_FILTERS.map((f) => f.value))
    expect(filterOptionValues).toContain('butterworth_lowpass')
    expect(filterOptionValues).toContain('biquad_notch_lowpass')
    expect(filterOptionValues).toContain('kalman_cv')

    cleanup()
    useTelemetryStore.setState((state) => ({
      config: cfg,
      frame: { ...state.frame, picoTeleop: partialPico },
    }))
    render(<PicoTeleopQuickCard />)
    expect(screen.getByRole('button', { name: '1:500' })).toBeInTheDocument()
    const quickFilter = screen.getByLabelText('PICO-4 抗抖滤波') as HTMLSelectElement
    expect(quickFilter.value).toBe('biquad_notch_lowpass')
  })

  it('GripperCard 展示与后端 defaults.py 一致的 PGEA 热降额与保护阈值', () => {
    const cfg = structuredClone(defaultConfig)
    useTelemetryStore.setState((state) => ({
      config: cfg,
      telemetryLink: { state: 'live', lastFrameReceivedAt: Date.now() },
      frame: {
        ...state.frame,
        halOk: true,
        wsOk: true,
        gripperStatus: {
          driver: 'pgea',
          pgeaManaged: true,
          running: true,
          sides: {
            right: {
              ok: true,
              positionMm: 9.8,
              motorTempC: 42.5,
              currentMa: 180,
              thermalState: 'normal',
              initialized: true,
              initStateText: '已初始化',
            },
          },
        },
      },
    }))
    render(
      <GripperCard
        side="left"
        config={cfg}
        updateConfig={vi.fn()}
        focusHash=""
        currentMm={9.8}
        issueManualGripperMove={vi.fn()}
        injectLog={vi.fn()}
        requestComparison={vi.fn()}
      />,
    )
    expect(screen.getByText('42.5 °C')).toBeInTheDocument()
    expect(screen.getByText('180 mA')).toBeInTheDocument()
    expect(screen.getByText(/降额 70°C \/ 保护 82°C/)).toBeInTheDocument()
  })
})
