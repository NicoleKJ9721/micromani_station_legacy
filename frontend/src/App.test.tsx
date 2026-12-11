import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { MemoryRouter } from 'react-router-dom'
import * as api from './api'
import { formatApiErrorMessage, stopMotionSide } from './api'
import App from './App'
import { ActionCompareModal } from './components/ActionCompareModal'
import { LogPanel } from './components/LogPanel'
import EpisodeControlPanel from './components/record/EpisodeControlPanel'
import { defaultConfig, defaultDiagnostics } from './data'
import { telemetryStaleAfterMs } from './hardwareStatus'
import { initialMotionCommand } from './stores/motionCommands'
import { initialControlLease } from './stores/controlLease'
import { chartHistoryIntervalMs, uiFrameIntervalMs, useTelemetryStore } from './stores/telemetry'
import type { TelemetryFrame } from './types'
import { initialControlSafety } from './utils/controlSafety'
import { DatasetView } from './views/DatasetView'
import { SettingsView } from './views/SettingsView'

const initialFrame = structuredClone(useTelemetryStore.getState().frame)

/** Render the app and wait for the lazy route chunk to finish. */
async function renderApp() {
  render(<App />)
  await waitFor(
    () => {
      expect(document.querySelector('.app-shell')).toBeTruthy()
    },
    { timeout: 10000 },
  )
  await waitFor(
    () => {
      expect(
        document.querySelector(
          '.main-content .view-stack, .main-content .record-page, .main-content .hardware-settings-view, .main-content .hardware-dashboard-page',
        ),
      ).toBeTruthy()
    },
    { timeout: 10000 },
  )
}

afterEach(() => {
  cleanup()
  useTelemetryStore.getState().parameterSnapshots.forEach((snapshot) => useTelemetryStore.getState().deleteParameterSnapshot(snapshot.id))
  useTelemetryStore.getState().setDangerOverride(null)
  useTelemetryStore.getState().stopMock()
  useTelemetryStore.getState().stopBackend()
  useTelemetryStore.getState().clearRecordSession()
  useTelemetryStore.setState({
    config: structuredClone(defaultConfig),
    recording: false,
    motionCommand: { left: initialMotionCommand(), right: initialMotionCommand() },
    controlSafety: initialControlSafety(),
    controlLease: initialControlLease(false),
    telemetryLink: { state: 'connecting', lastFrameReceivedAt: null },
    diagnostics: structuredClone(defaultDiagnostics),
    history: [],
    picoConnection: { state: 'pending', message: '尚未检查 PICO ADB', checkedAt: null },
    picoNetworkInfo: null,
    manualControl: {
      selectedSide: 'left',
      selectedAxis: 'X',
      axisStepUm: 100,
      axisStepDeg: 1,
      speedMode: 'fine',
      axisBusyUntil: {},
      recording: false,
      recordingStartedAt: null,
      draftActions: [],
      memories: [],
      replayingMemoryId: null,
      axisOffsets: {},
    },
    frame: {
      ...structuredClone(initialFrame),
      teleopHands: initialFrame.teleopHands.map((hand) => ({
        ...hand,
        connected: false,
        calibrated: false,
        openId: hand.side === 'left' ? defaultConfig.teleop.leftOpenId : defaultConfig.teleop.rightOpenId,
        deviceId: -1,
        pose: [0, 0, 0, 0, 0, 0],
        clutchPressed: false,
        gripperPressed: false,
        gripperGapMm: null,
        lastReadOk: false,
        message: 'logical teleop hand disconnected',
      })),
    },
  })
  window.localStorage.clear()
  window.history.pushState({}, '', '/')
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('AppStation M0 frontend', () => {
  it('renders a before and after comparison before confirming a high-risk action', async () => {
    const onConfirm = vi.fn()
    const onCancel = vi.fn()

    render(
      <ActionCompareModal
        open
        title="应用相机参数"
        tone="warning"
        impact="将写入全局相机预览参数"
        current={[
          { label: 'Exposure', value: '-5.5' },
          { label: 'Gain', value: '0' },
        ]}
        proposed={[
          { label: 'Exposure', value: '-6.0' },
          { label: 'Gain', value: '12' },
        ]}
        confirmText="确认应用"
        onCancel={onCancel}
        onConfirm={onConfirm}
      />,
    )

    expect(screen.getByText('应用相机参数')).toBeInTheDocument()
    expect(screen.getByText('当前')).toBeInTheDocument()
    expect(screen.getByText('将应用')).toBeInTheDocument()
    expect(screen.getByText('将写入全局相机预览参数')).toBeInTheDocument()
    expect(screen.getByText('-5.5')).toBeInTheDocument()
    expect(screen.getByText('-6.0')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '确认应用' }))
    expect(onConfirm).toHaveBeenCalledTimes(1)
  })

  it('renders the dashboard workbench', async () => {
    await renderApp()
    expect(screen.getByText('AppStation')).toBeInTheDocument()
    expect(screen.getByText('全局硬件状态')).toBeInTheDocument()
    expect(screen.getByText('左机械臂')).toBeInTheDocument()
    expect(screen.getByText('右机械臂')).toBeInTheDocument()
    expect(screen.getByText('Backend 30Hz')).toBeInTheDocument()
  })

  it('labels dashboard arm panels by their wrist camera side', async () => {
    const frame = structuredClone(useTelemetryStore.getState().frame)
    useTelemetryStore.setState({
      frame: {
        ...frame,
        cameras: frame.cameras.map((camera) => {
          if (camera.key === 'wrist_left') return { ...camera, label: 'Left Wrist Camera', health: 'ok' as const }
          if (camera.key === 'wrist_right') return { ...camera, label: 'Right Wrist Camera', health: 'ok' as const }
          return camera
        }),
      },
    })

    await renderApp()

    const armPanels = [...document.querySelectorAll<HTMLElement>('.arm-hardware-panel')]
    expect(armPanels).toHaveLength(2)
    expect(armPanels[0]).toHaveTextContent('Left Wrist Camera')
    expect(armPanels[1]).toHaveTextContent('Right Wrist Camera')
    const leftWristPanel = armPanels.find((panel) => panel.textContent?.includes('Left Wrist Camera'))
    const rightWristPanel = armPanels.find((panel) => panel.textContent?.includes('Right Wrist Camera'))
    expect(leftWristPanel).toBeTruthy()
    expect(rightWristPanel).toBeTruthy()
    expect(leftWristPanel!).toHaveTextContent('\u5de6\u673a\u68b0\u81c2')
    expect(leftWristPanel!).not.toHaveTextContent('\u53f3\u673a\u68b0\u81c2')
    expect(rightWristPanel!).toHaveTextContent('\u53f3\u673a\u68b0\u81c2')
    expect(rightWristPanel!).not.toHaveTextContent('\u5de6\u673a\u68b0\u81c2')
  })

  it('coalesces backend telemetry before committing UI frame and chart history updates', async () => {
    vi.useFakeTimers()

    class MockWebSocket {
      static OPEN = 1
      readyState = 1
      static instances: MockWebSocket[] = []
      readonly url: string
      onopen: ((event: Event) => void) | null = null
      onmessage: ((event: MessageEvent) => void) | null = null
      onclose: ((event: CloseEvent) => void) | null = null

      constructor(url: string) {
        this.url = url
        MockWebSocket.instances.push(this)
        window.setTimeout(() => {
          this.onopen?.(new Event('open'))
          this.onmessage?.({ data: JSON.stringify({ type: 'control_lease', data: {
            sessionId: 'frame-test', status: 'active', renewalOwner: 'backend',
          } }) } as MessageEvent)
        }, 0)
      }

      close() {
        this.onclose?.({ code: 1000 } as CloseEvent)
      }

      send() {}

      emitTelemetry(frame: TelemetryFrame) {
        this.onmessage?.({ data: JSON.stringify({ type: 'telemetry', data: frame }) } as MessageEvent)
      }
    }

    vi.stubGlobal('WebSocket', MockWebSocket)

    const baseFrame = structuredClone(useTelemetryStore.getState().frame)
    useTelemetryStore.setState({
      tick: 0,
      history: [],
      frame: {
        ...baseFrame,
        frameCount: 0,
        episodeCount: 0,
        recording: false,
        resource: { ...baseFrame.resource, wsHz: 30 },
      },
    })

    useTelemetryStore.getState().startBackend()
    await vi.advanceTimersByTimeAsync(0)
    const ws = MockWebSocket.instances[0]
    expect(ws).toBeTruthy()

    for (let frameCount = 1; frameCount <= 30; frameCount += 1) {
      ws.emitTelemetry({
        ...baseFrame,
        timestamp: Date.now(),
        elapsedSec: frameCount / 30,
        frameCount,
        episodeCount: 0,
        recording: false,
        resource: { ...baseFrame.resource, wsHz: 30 },
      })
      await vi.advanceTimersByTimeAsync(33)
    }

    await vi.advanceTimersByTimeAsync(uiFrameIntervalMs * 2)
    const state = useTelemetryStore.getState()
    expect(state.frame.frameCount).toBe(30)
    expect(state.tick).toBeGreaterThanOrEqual(10)
    expect(state.tick).toBeLessThan(30)
    expect(state.history.length).toBeGreaterThanOrEqual(6)
    expect(state.history.length).toBeLessThanOrEqual(Math.ceil((30 * 33) / chartHistoryIntervalMs) + 2)
    expect(state.history.length).toBeLessThan(state.tick)
    expect(state.telemetryLink.state).toBe('live')

    await vi.advanceTimersByTimeAsync(telemetryStaleAfterMs + 250)

    expect(useTelemetryStore.getState().telemetryLink.state).toBe('stale')
    expect(useTelemetryStore.getState().frame.wsOk).toBe(false)
  })

  it('renders the operator navigation in the requested order', async () => {
    await renderApp()
    const nav = screen.getByLabelText('主导航')
    const labels = within(nav).getAllByRole('link').map((link) => link.textContent)
    expect(labels).toEqual(['主页', '录制', '数据集', '模型', '微调', '自动', '设置'])
  })

  it('keeps the global emergency stop available across pages', async () => {
    useTelemetryStore.setState((state) => ({
      config: { ...state.config, force: { ...state.config.force, source: 'nidaq' } },
    }))
    let resolveEmergency!: (value: unknown) => void
    vi.spyOn(api, 'emergencyStop').mockImplementationOnce(() => new Promise((resolve) => {
      resolveEmergency = resolve
    }))
    const acknowledgeSpy = vi.spyOn(api, 'acknowledgeSafety')
    await renderApp()
    fireEvent.click(screen.getByRole('link', { name: '数据集' }))

    const emergencyButton = screen.getByRole('button', { name: '全局急停' })
    expect(emergencyButton).toBeInTheDocument()
    const dangerBeforeStop = useTelemetryStore.getState().frame.dangerIndex
    fireEvent.click(emergencyButton)

    expect(useTelemetryStore.getState().frame.dangerIndex).toBe(dangerBeforeStop)
    expect(useTelemetryStore.getState().controlSafety).toMatchObject({ emergencyRequested: true, emergencyPending: true })
    const resetButton = screen.getByRole('button', { name: '确认安全态' })
    expect(resetButton).toBeDisabled()
    fireEvent.click(resetButton)
    expect(acknowledgeSpy).not.toHaveBeenCalled()

    await act(async () => resolveEmergency({ ok: true }))
    await waitFor(() => expect(resetButton).toBeEnabled())
    expect(emergencyButton).toHaveTextContent('安全锁定')
    fireEvent.click(resetButton)

    expect(resetButton).toBeDisabled()
    expect(useTelemetryStore.getState().controlSafety.emergencyRequested).toBe(true)
    await waitFor(() => expect(useTelemetryStore.getState().controlSafety.emergencyRequested).toBe(false))
    expect(acknowledgeSpy).toHaveBeenCalledTimes(1)
    expect(useTelemetryStore.getState().frame.forceStatus?.safety?.latched).toBe(false)
    expect(screen.queryByRole('button', { name: '确认安全态' })).not.toBeInTheDocument()
  })

  it('keeps the safety acknowledgement visible after a latched force trip is unloaded', async () => {
    await renderApp()
    // 固定反馈，避免 33ms 模拟帧在路由加载期间覆盖本用例的锁存事件。
    act(() => {
      useTelemetryStore.getState().stopMock()
      useTelemetryStore.setState((state) => ({
      frame: {
        ...state.frame,
        dangerIndex: 0.2,
        forceStatus: {
          source: 'hkvl_serial',
          safety: {
            latched: true,
            reason: 'left Fz stop threshold',
            canAcknowledge: true,
          },
        },
      },
      }))
    })

    expect(screen.getByRole('button', { name: '确认安全态' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '全局急停' })).toHaveTextContent('安全锁定')
  })

  it('keeps the safety latch visible when acknowledgement is rejected', async () => {
    const acknowledgeSpy = vi.spyOn(api, 'acknowledgeSafety').mockRejectedValueOnce(
      new Error('双侧健康稳定时间不足 500 ms'),
    )
    useTelemetryStore.setState((state) => ({
      telemetryLink: { state: 'live', lastFrameReceivedAt: Date.now() },
      frame: {
        ...state.frame,
        wsOk: true,
        halOk: true,
        dangerIndex: 1.1,
        forceStatus: {
          source: 'hkvl_serial',
          safety: {
            latched: true,
            reason: 'left Fz stop threshold',
            canAcknowledge: true,
          },
        },
      },
    }))

    useTelemetryStore.getState().acknowledgeSafety()

    await waitFor(() => {
      expect(acknowledgeSpy).toHaveBeenCalledTimes(1)
      expect(useTelemetryStore.getState().frame.dangerIndex).toBe(1.1)
      expect(useTelemetryStore.getState().frame.forceStatus?.safety?.latched).toBe(true)
      expect(useTelemetryStore.getState().controlSafety.acknowledging).toBe(false)
      expect(useTelemetryStore.getState().logs.at(-1)?.msg).toContain('500 ms')
    })
  })

  it('shows HKVL serial health, latch reason, and disabled unconfirmed compliance', async () => {
    window.history.pushState({}, '', '/settings#force-left')
    useTelemetryStore.setState((state) => ({
      config: {
        ...state.config,
        force: {
          ...state.config.force,
          source: 'hkvl_serial',
        },
      },
      frame: {
        ...state.frame,
        forceStatus: {
          source: 'hkvl_serial',
          protocol: 'hkvl_active_v1',
          sides: {
            left: {
              port: 'COM15',
              connected: true,
              healthy: true,
              sampleAgeMs: 2.5,
              sampleHz: 999.4,
              crcErrors: 3,
            },
            right: {
              port: 'COM14',
              connected: true,
              healthy: true,
              sampleAgeMs: 3.0,
              sampleHz: 1000.2,
              crcErrors: 1,
            },
          },
          safety: {
            latched: true,
            reason: 'left Fz stop threshold',
            canAcknowledge: false,
            acknowledgeBlocker: '等待双侧卸载并稳定 500 ms',
          },
          compliance: { enabled: false },
        },
      },
    }))

    render(
      <MemoryRouter initialEntries={['/settings#force-left']}>
        <SettingsView />
      </MemoryRouter>,
    )

    expect((await screen.findAllByText(/HKVL-36A/)).length).toBeGreaterThan(0)
    const operatorLeftCard = document.getElementById('force-left')
    const operatorRightCard = document.getElementById('force-right')
    expect(operatorLeftCard).toHaveTextContent('COM14')
    expect(operatorRightCard).toHaveTextContent('COM15')
    expect(operatorLeftCard?.querySelector('.force-settings-layout-hkvl')).toBeTruthy()
    expect(operatorLeftCard?.querySelector('.force-visual-area')).toBeTruthy()
    expect(operatorLeftCard?.querySelector('.force-settings-column .force-control-workbench')).toBeTruthy()
    expect(document.body).toHaveTextContent('CRC 3')
    expect(screen.getByText('left Fz stop threshold')).toBeInTheDocument()
    expect(screen.getByText(/超限后不会恢复伺服，需人工确认安全态/)).toBeInTheDocument()
    expect(screen.getAllByRole('checkbox', { name: '启用 X/Z 顺应' })[0]).toBeDisabled()
  }, 60000)

  it('矩阵改动只撤销被改侧的标定，人工按操作者侧重新确认', async () => {
    const config = structuredClone(defaultConfig)
    config.force.compliance.left.mappingConfirmed = true
    config.force.compliance.right.mappingConfirmed = true
    config.force.compliance.enabled = true
    useTelemetryStore.setState({ config })
    render(<MemoryRouter initialEntries={['/settings#force-left']}><SettingsView /></MemoryRouter>)
    const matrix = await screen.findByLabelText('左臂映射矩阵 1')
    fireEvent.change(matrix, { target: { value: '-2' } })
    const compliance = () => useTelemetryStore.getState().config.force.compliance
    expect(compliance().right.matrix[0]).not.toBe(-2)  // 输入完成前不保存，避免逐键重配力觉
    fireEvent.blur(matrix)
    expect(compliance().right.matrix[0]).toBe(-2)
    expect(compliance().right.mappingConfirmed).toBe(false)
    expect(compliance().left.mappingConfirmed).toBe(true)
    expect(compliance().enabled).toBe(false)
    fireEvent.click(screen.getByLabelText('左臂六轴方向标定'))
    fireEvent.click(screen.getByRole('button', { name: '保存标定' }))
    expect(compliance().right.mappingConfirmed).toBe(false)
    fireEvent.click(screen.getByRole('checkbox', { name: '左臂映射已确认（硬件右侧通道）' }))
    expect(compliance().right.mappingConfirmed).toBe(true)
    expect(compliance().enabled).toBe(false)
  })

  it('opens the operator-side six-axis force direction calibration', async () => {
    window.history.pushState({}, '', '/settings#force-left')
    useTelemetryStore.setState((state) => ({
      config: {
        ...state.config,
        force: {
          ...state.config.force,
          source: 'hkvl_serial',
        },
      },
      frame: {
        ...state.frame,
        forceStatus: {
          source: 'hkvl_serial',
          sides: {
            left: { port: 'COM15', connected: true, healthy: true },
            right: { port: 'COM14', connected: true, healthy: true },
          },
        },
      },
    }))

    render(
      <MemoryRouter initialEntries={['/settings#force-left']}>
        <SettingsView />
      </MemoryRouter>,
    )

    const calibrationButton = document.querySelector<HTMLButtonElement>('[aria-label="左臂六轴方向标定"]')
    expect(calibrationButton).not.toBeNull()
    fireEvent.click(calibrationButton!)

    const dialog = document.querySelector<HTMLElement>('[role="dialog"]')
    expect(dialog?.textContent).toContain('左臂 六轴方向标定')
    expect(dialog?.querySelector('[aria-label="左臂X方向"]')).not.toBeNull()
  })

  it("plots force history from the card's mapped hardware side", () => {
    useTelemetryStore.setState((state) => ({
      config: {
        ...state.config,
        force: {
          ...state.config.force,
          source: 'hkvl_serial',
        },
      },
      frame: {
        ...state.frame,
        forceStatus: {
          source: 'hkvl_serial',
          sides: {
            left: { port: 'COM15', connected: true, healthy: true },
            right: { port: 'COM14', connected: true, healthy: true },
          },
        },
      },
      history: [{
        time: 1,
        joints: Array.from({ length: 12 }, () => 0),
        forceLeft: [0.014, 0, 0, 0, 0, 0],
        forceRight: [1.527, 0, 0, 0, 0, 0],
        danger: 0,
        queueLeft: 0,
        queueRight: 0,
      }],
    }))

    render(
      <MemoryRouter initialEntries={['/settings#force-left']}>
        <SettingsView />
      </MemoryRouter>,
    )

    const operatorLeftCard = document.getElementById('force-left')
    const operatorRightCard = document.getElementById('force-right')
    expect(operatorLeftCard).toBeTruthy()
    expect(operatorRightCard).toBeTruthy()
    const operatorLeftFx = JSON.parse(
      within(operatorLeftCard!).getByTestId('live-chart').getAttribute('data-fx') ?? '[]',
    )
    const operatorRightFx = JSON.parse(
      within(operatorRightCard!).getByTestId('live-chart').getAttribute('data-fx') ?? '[]',
    )

    expect(operatorLeftFx).toEqual([1527])
    expect(operatorRightFx).toEqual([14])
  })

  it('navigates to the record workflow', async () => {
    await renderApp()
    fireEvent.click(screen.getByRole('link', { name: '录制' }))
    await act(async () => { await vi.dynamicImportSettled() })
    expect(within(screen.getByRole('main')).getByText('相机预览')).toBeInTheDocument()
    expect(screen.getByText('运动与力觉监看')).toBeInTheDocument()
    expect(screen.getByText('录制控制')).toBeInTheDocument()
    expect(screen.getByText('开始采集会话')).toBeInTheDocument()
    expect(screen.getByText('力觉安全监控')).toBeInTheDocument()
    expect(document.querySelector('.record-camera-placeholder-wrist_left')).toBeTruthy()
    expect(document.querySelector('.record-camera-placeholder-wrist_right')).toBeTruthy()
  })

  it('录制快捷键保留按钮的空格操作，组合键不会回原点或切换离合器', async () => {
    window.history.pushState({}, '', '/record')
    await renderApp()
    const original = useTelemetryStore.getState()
    const saveRecordEpisode = vi.fn(), homeRecordArms = vi.fn(), toggleRecordClutch = vi.fn()
    try {
      act(() => useTelemetryStore.setState({ saveRecordEpisode, homeRecordArms, toggleRecordClutch,
        recordSession: { ...original.recordSession, phase: 'recording' } }))
      const stop = screen.getByRole('button', { name: '全局急停' })
      expect(fireEvent.keyDown(stop, { key: ' ' })).toBe(true)
      expect(saveRecordEpisode).not.toHaveBeenCalled()
      expect(fireEvent.keyDown(document.body, { key: ' ' })).toBe(false)
      expect(saveRecordEpisode).toHaveBeenCalledOnce()
      act(() => useTelemetryStore.setState({ recordSession: { ...original.recordSession, phase: 'idle' } }))
      fireEvent.keyDown(document.body, { key: 'Control', ctrlKey: true })
      fireEvent.keyDown(document.body, { key: 'r', ctrlKey: true })
      fireEvent.keyUp(document.body, { key: 'Control' })
      expect(homeRecordArms).not.toHaveBeenCalled()
      expect(toggleRecordClutch).not.toHaveBeenCalled()
      fireEvent.keyDown(document.body, { key: 'Control', ctrlKey: true })
      fireEvent.keyUp(document.body, { key: 'Control' })
      expect(toggleRecordClutch).toHaveBeenCalledOnce()
      act(() => {
        useTelemetryStore.getState().stopMock()
        useTelemetryStore.setState({ frame: { ...original.frame, gripperPositions: [1, 1] },
          recordSession: { ...original.recordSession, phase: 'resetting', resetReady: true, returnOriginInFlight: false,
            participation: { version: 'appstation.participation.v1', arms: ['left'], grippers: ['left'] } } })
      })
      fireEvent.keyDown(document.body, { key: 'ArrowRight' })
      expect(screen.getByRole('dialog', { name: '夹爪未张开' })).toBeInTheDocument()
      fireEvent.keyDown(document.body, { key: 'r' })
      expect(homeRecordArms).not.toHaveBeenCalled()
    } finally {
      act(() => useTelemetryStore.setState({ saveRecordEpisode: original.saveRecordEpisode,
        homeRecordArms: original.homeRecordArms, toggleRecordClutch: original.toggleRecordClutch, recordSession: original.recordSession }))
    }
  })

  it('exposes Kalman filter controls on the record page', async () => {
    window.history.pushState({}, '', '/record')
    await renderApp()

    expect(screen.getByText('卡尔曼滤波')).toBeInTheDocument()
    expect(screen.getByText('遗忘因子 beta')).toBeInTheDocument()
    expect(screen.getByText('平移测量方差 R')).toBeInTheDocument()
    expect(screen.getByText('平移阈值 v_th')).toBeInTheDocument()
    expect(screen.getByText('旋转测量方差 R')).toBeInTheDocument()
    expect(screen.getByText('旋转阈值 v_th')).toBeInTheDocument()
    const recordSidebar = document.querySelector('.record-page-side')
    expect(recordSidebar).toContainElement(screen.getByText('卡尔曼滤波'))
    expect(recordSidebar?.textContent?.indexOf('录制历史')).toBeLessThan(
      recordSidebar?.textContent?.indexOf('卡尔曼滤波') ?? -1,
    )
    expect(recordSidebar?.textContent?.indexOf('硬件状态')).toBeLessThan(
      recordSidebar?.textContent?.indexOf('卡尔曼滤波') ?? -1,
    )

    const toggle = screen.getByRole('checkbox', { name: '卡尔曼滤波开关' })
    expect(toggle).not.toBeChecked()
    fireEvent.click(toggle)

    expect(useTelemetryStore.getState().config.teleop.kalmanFilterEnabled).toBe(true)
  })

  it('shows current-session recording history and opens the dataset page', async () => {
    window.history.pushState({}, '', '/record')
    useTelemetryStore.setState((state) => ({
      recordSession: {
        ...state.recordSession,
        episodeHistory: [
          {
            index: 7,
            frameCount: 321,
            durationS: 10.7,
            status: 'ok',
            maxForceLeft: 2.1,
            maxForceRight: 2.3,
            lateFrames: 0,
            cameraDrops: { global: 0, wristLeft: 0, wristRight: 0 },
          },
        ],
      },
    }))
    await renderApp()

    expect(screen.getByText('#007')).toBeInTheDocument()
    expect(screen.getByText('321 帧 / 10.7s')).toBeInTheDocument()
    expect(screen.getByText('OK')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '查看全部 ->' }))

    expect(await screen.findByText('数据集质检 Dataset')).toBeInTheDocument()
  })

  it('returns left and right slave arms to recorded zero from the record controls', async () => {
    let resolveOperatorLeftReturn: (value: { ok: boolean }) => void = () => undefined
    const operatorLeftReturnPromise = new Promise<{ ok: boolean }>((resolve) => {
      resolveOperatorLeftReturn = resolve
    })
    const returnOriginSpy = vi.spyOn(api, 'returnMotionOriginSide').mockImplementation((side) => {
      if (side === 'right') return operatorLeftReturnPromise
      return Promise.resolve({ ok: true })
    })

    window.history.pushState({}, '', '/record')
    useTelemetryStore.setState((state) => ({
      frame: {
        ...state.frame,
        motionEnabled: { left: true, right: true },
        motionAxisEnabled: {
          left: [true, true, true, true, true, true],
          right: [true, true, true, true, true, true],
        },
      },
    }))
    await renderApp()
    act(() => {
      useTelemetryStore.getState().stopMock()
      useTelemetryStore.setState((state) => ({
        telemetryLink: { state: 'live', lastFrameReceivedAt: Date.now() },
        frame: {
          ...state.frame,
          wsOk: true,
          halOk: true,
          motionEnabled: { left: true, right: true },
          motionAxisEnabled: {
            left: [true, true, true, true, true, true],
            right: [true, true, true, true, true, true],
          },
        },
      }))
    })

    const leftButton = () => screen.getByText('左从臂回工作原点').closest('button')!
    const rightButton = () => screen.getByText('右从臂回工作原点').closest('button')!

    fireEvent.click(leftButton())
    await waitFor(() => expect(returnOriginSpy).toHaveBeenCalledWith('right'), { timeout: 1000 })
    expect(rightButton()).toBeDisabled()

    resolveOperatorLeftReturn({ ok: true })
    useTelemetryStore.setState((state) => ({
      frame: {
        ...state.frame,
        motionEnabled: { left: true, right: true },
        motionAxisEnabled: {
          left: [true, true, true, true, true, true],
          right: [true, true, true, true, true, true],
        },
      },
    }))
    await waitFor(() => expect(rightButton()).toBeEnabled(), { timeout: 1000 })
    useTelemetryStore.setState((state) => ({
      frame: {
        ...state.frame,
        motionEnabled: { left: true, right: true },
        motionAxisEnabled: {
          left: [true, true, true, true, true, true],
          right: [true, true, true, true, true, true],
        },
      },
    }))
    await waitFor(() => expect(rightButton()).toBeEnabled(), { timeout: 1000 })
    fireEvent.click(rightButton())
    expect(returnOriginSpy.mock.calls).toEqual([['right'], ['left']])
    await waitFor(() => expect(useTelemetryStore.getState().recordSession.returnOriginInFlight).toBe(false))
  })

  it('disables record return-to-origin buttons when the motion side is not enabled', async () => {
    window.history.pushState({}, '', '/record')
    useTelemetryStore.setState((state) => ({
      frame: {
        ...state.frame,
        motionEnabled: { left: false, right: true },
        motionAxisEnabled: {
          left: [false, false, false, false, false, false],
          right: [true, true, true, true, true, true],
        },
      },
    }))

    await renderApp()
    act(() => {
      useTelemetryStore.getState().stopMock()
      useTelemetryStore.setState((state) => ({
        telemetryLink: { state: 'live', lastFrameReceivedAt: Date.now() },
        frame: {
          ...state.frame,
          wsOk: true,
          halOk: true,
          motionEnabled: { left: false, right: true },
          motionAxisEnabled: {
            left: [false, false, false, false, false, false],
            right: [true, true, true, true, true, true],
          },
        },
      }))
    })

    expect(screen.getByText('左从臂回工作原点').closest('button')).toBeEnabled()
    expect(screen.getByText('右从臂回工作原点').closest('button')).toBeDisabled()
  })

  it('shows teleop connection, gripper teleop ports, and camera tuning controls in compact status rows', async () => {
    window.history.pushState({}, '', '/settings#teleop-left')
    await renderApp()

    const teleopStrips = document.querySelectorAll('.teleop-connection-strip')
    expect(teleopStrips.length).toBeGreaterThanOrEqual(2)
    expect(teleopStrips[0].textContent).not.toContain('COM8')
    expect(teleopStrips[0].textContent).not.toContain('COM9')

    const gripperTeleopStrips = document.querySelectorAll('.gripper-teleop-strip')
    expect(gripperTeleopStrips.length).toBeGreaterThanOrEqual(2)
    expect(gripperTeleopStrips[0].textContent).toContain('COM9')
    expect(gripperTeleopStrips[0].textContent).toContain('slave 1')

    fireEvent.click(screen.getByRole('tab', { name: '视觉' }))
    const cameraRows = document.querySelectorAll('.camera-tuning-control-row')
    expect(cameraRows.length).toBeGreaterThanOrEqual(6)
  })

  it('marks a logically connected but physically offline teleop hand as an error state', async () => {
    window.history.pushState({}, '', '/settings#teleop-left')
    useTelemetryStore.setState((state) => ({
      telemetryLink: { state: 'live', lastFrameReceivedAt: Date.now() },
      config: {
        ...state.config,
        teleop: { ...state.config.teleop, leftConnected: true },
      },
      frame: {
        ...state.frame,
        teleopHands: state.frame.teleopHands.map((hand) =>
          hand.side === 'left'
            ? { ...hand, physicalConnected: false, connected: false, lastReadOk: false, message: 'physical device offline' }
            : hand,
        ),
      },
    }))

    render(
      <MemoryRouter initialEntries={['/settings#teleop-left']}>
        <SettingsView />
      </MemoryRouter>,
    )

    const teleopConnection = document.querySelector<HTMLElement>('#teleop-left .teleop-connection-strip > div:first-child')
    expect(teleopConnection).toHaveClass('teleop-status-error')
    expect(teleopConnection).toHaveTextContent('物理离线')
  })

  it('makes a physically offline teleop hand obvious even before logical connection', async () => {
    window.history.pushState({}, '', '/settings#teleop-left')
    useTelemetryStore.setState((state) => ({
      telemetryLink: { state: 'live', lastFrameReceivedAt: Date.now() },
      config: {
        ...state.config,
        teleop: { ...state.config.teleop, leftConnected: false },
      },
      frame: {
        ...state.frame,
        teleopHands: state.frame.teleopHands.map((hand) =>
          hand.side === 'left'
            ? { ...hand, physicalConnected: false, connected: false, lastReadOk: false, message: 'waiting for operator connection' }
            : hand,
        ),
      },
    }))

    render(
      <MemoryRouter initialEntries={['/settings#teleop-left']}>
        <SettingsView />
      </MemoryRouter>,
    )

    const teleopCard = document.querySelector<HTMLElement>('#teleop-left')
    const teleopAlert = document.querySelector<HTMLElement>('#teleop-left .teleop-error-callout')
    const teleopConnection = document.querySelector<HTMLElement>('#teleop-left .teleop-connection-strip > div:first-child')
    expect(teleopCard).toHaveClass('hardware-config-card-state-error')
    expect(teleopAlert).toHaveClass('hardware-error-callout')
    expect(teleopAlert).toHaveTextContent('waiting for operator connection')
    expect(teleopConnection).toHaveClass('teleop-status-error')
    expect(teleopConnection).toHaveTextContent('物理离线')
  })

  it('uses live Omega telemetry for the displayed OpenID instead of the configured OpenID', async () => {
    window.history.pushState({}, '', '/settings#teleop-left')
    useTelemetryStore.setState((state) => ({
      telemetryLink: { state: 'live', lastFrameReceivedAt: Date.now() },
      config: {
        ...state.config,
        teleop: { ...state.config.teleop, leftConnected: true, leftOpenId: 0 },
      },
      frame: {
        ...state.frame,
        teleopHands: state.frame.teleopHands.map((hand) =>
          hand.side === 'left'
            ? {
                ...hand,
                connected: true,
                lastReadOk: true,
                openId: 1,
                deviceId: 1,
                serial: '22025',
                pose: [0, 0, 0, 0, 0, 0],
              }
            : hand,
        ),
      },
    }))

    render(
      <MemoryRouter initialEntries={['/settings#teleop-left']}>
        <SettingsView />
      </MemoryRouter>,
    )

    const teleopCard = document.querySelector<HTMLElement>('#teleop-left')
    expect(teleopCard).toHaveTextContent('配置 dhdOpenID(0)')
    expect(teleopCard).toHaveTextContent('OpenID 1 / device 1')
    expect(teleopCard).not.toHaveTextContent('OpenID 0 / device 1')
  })

  it('shows the operator-view target arm for each Omega teleop source hand', async () => {
    window.history.pushState({}, '', '/settings#teleop-left')

    await renderApp()

    const leftTeleopCard = document.querySelector<HTMLElement>('#teleop-left')
    const rightTeleopCard = document.querySelector<HTMLElement>('#teleop-right')
    expect(leftTeleopCard).toBeTruthy()
    expect(rightTeleopCard).toBeTruthy()
    const leftActions = leftTeleopCard!.querySelector<HTMLElement>('.hardware-config-actions')
    const rightActions = rightTeleopCard!.querySelector<HTMLElement>('.hardware-config-actions')
    const leftMetrics = leftTeleopCard!.querySelector<HTMLElement>('.hardware-metric-grid')
    const rightMetrics = rightTeleopCard!.querySelector<HTMLElement>('.hardware-metric-grid')
    expect(leftActions).toHaveTextContent('目标臂')
    expect(leftActions).toHaveTextContent('左臂')
    expect(leftActions).toHaveTextContent('操作视角')
    expect(leftActions).toHaveTextContent('硬件右臂')
    expect(leftActions!.textContent!.indexOf('目标臂')).toBeLessThan(leftActions!.textContent!.indexOf('连接主手'))
    expect(rightActions).toHaveTextContent('目标臂')
    expect(rightActions).toHaveTextContent('右臂')
    expect(rightActions).toHaveTextContent('操作视角')
    expect(rightActions).toHaveTextContent('硬件左臂')
    expect(rightActions!.textContent!.indexOf('目标臂')).toBeLessThan(rightActions!.textContent!.indexOf('连接主手'))
    expect(leftMetrics).not.toHaveTextContent('目标臂')
    expect(rightMetrics).not.toHaveTextContent('目标臂')
  })

  it('blocks Omega teleop connect when the mapped work origin is missing', async () => {
    const connectSpy = vi.spyOn(api, 'connectTeleopHand')
    window.history.pushState({}, '', '/settings#teleop-left')
    useTelemetryStore.setState((state) => ({
      config: {
        ...state.config,
        motion: {
          ...state.config.motion,
          origin: {
            ...state.config.motion.origin,
            valid: false,
            rightValid: false,
          },
        },
      },
      frame: {
        ...state.frame,
        teleopHands: state.frame.teleopHands.map((hand) =>
          hand.side === 'left'
            ? { ...hand, connected: true, lastReadOk: true, message: '' }
            : hand,
        ),
      },
    }))

    render(
      <MemoryRouter initialEntries={['/settings#teleop-left']}>
        <SettingsView />
      </MemoryRouter>,
    )

    const teleopCard = document.querySelector<HTMLElement>('#teleop-left')
    expect(teleopCard).toBeTruthy()
    expect(teleopCard).toHaveTextContent('目标硬件右臂工作原点未设置')
    const connectButton = [...teleopCard!.querySelectorAll<HTMLButtonElement>('button')].find((item) =>
      item.textContent?.includes('连接主手'),
    )
    expect(connectButton).toBeTruthy()
    expect(connectButton).toBeDisabled()

    fireEvent.click(connectButton!)

    expect(connectSpy).not.toHaveBeenCalled()
  })

  it('returns only the selected slave arm to the work origin from Omega cards', async () => {
    let resolveOperatorLeftReturn: (value: { ok: boolean }) => void = () => undefined
    const operatorLeftReturnPromise = new Promise<{ ok: boolean }>((resolve) => {
      resolveOperatorLeftReturn = resolve
    })
    const returnOriginSpy = vi.spyOn(api, 'returnMotionOriginSide').mockImplementation((side) => {
      if (side === 'right') return operatorLeftReturnPromise
      return Promise.resolve({ ok: true })
    })
    const homeAllSpy = vi.spyOn(api, 'homeAll').mockResolvedValue({ ok: true })
    const captureOriginSpy = vi.spyOn(api, 'captureMotionOrigin').mockResolvedValue({ ok: true })

    window.history.pushState({}, '', '/settings#teleop-left')
    useTelemetryStore.setState((state) => ({
      frame: {
        ...state.frame,
        motionEnabled: { left: true, right: true },
        motionAxisEnabled: {
          left: [true, true, true, true, true, true],
          right: [true, true, true, true, true, true],
        },
      },
    }))
    await renderApp()
    act(() => {
      useTelemetryStore.getState().stopMock()
      useTelemetryStore.setState((state) => ({
        telemetryLink: { state: 'live', lastFrameReceivedAt: Date.now() },
        frame: {
          ...state.frame,
          wsOk: true,
          halOk: true,
          motionEnabled: { left: true, right: true },
          motionAxisEnabled: {
            left: [true, true, true, true, true, true],
            right: [true, true, true, true, true, true],
          },
        },
      }))
    })

    const getTeleopCard = (side: 'left' | 'right') => {
      const card = document.querySelector<HTMLElement>(`#teleop-${side}`)
      expect(card).toBeTruthy()
      return card!
    }
    const getReturnButton = (side: 'left' | 'right') => {
      const button = [...getTeleopCard(side).querySelectorAll<HTMLButtonElement>('button')].find((item) => item.textContent?.includes('回工作原点'))
      expect(button).toBeTruthy()
      return button!
    }

    fireEvent.click(getReturnButton('left'))
    await waitFor(() => expect(returnOriginSpy).toHaveBeenCalledWith('right'), { timeout: 1000 })
    expect(getReturnButton('right')).toBeDisabled()

    resolveOperatorLeftReturn({ ok: true })
    useTelemetryStore.setState((state) => ({
      frame: {
        ...state.frame,
        motionEnabled: { left: true, right: true },
        motionAxisEnabled: {
          left: [true, true, true, true, true, true],
          right: [true, true, true, true, true, true],
        },
      },
    }))
    await waitFor(() => expect(getReturnButton('right')).toBeEnabled(), { timeout: 1000 })
    useTelemetryStore.setState((state) => ({
      frame: {
        ...state.frame,
        motionEnabled: { left: true, right: true },
        motionAxisEnabled: {
          left: [true, true, true, true, true, true],
          right: [true, true, true, true, true, true],
        },
      },
    }))
    await waitFor(() => expect(getReturnButton('right')).toBeEnabled(), { timeout: 1000 })
    fireEvent.click(getReturnButton('right'))
    expect(returnOriginSpy.mock.calls).toEqual([['right'], ['left']])
    await waitFor(() => expect(useTelemetryStore.getState().recordSession.returnOriginInFlight).toBe(false))
    expect(homeAllSpy).not.toHaveBeenCalled()
    expect(captureOriginSpy).not.toHaveBeenCalled()
  })

  it('returns the same-side work origin from Omega cards when teleop channel swap is disabled', async () => {
    const returnOriginSpy = vi.spyOn(api, 'returnMotionOriginSide').mockResolvedValue({ ok: true })

    window.history.pushState({}, '', '/settings#teleop-left')
    useTelemetryStore.setState((state) => ({
      config: {
        ...state.config,
        teleop: {
          ...state.config.teleop,
          swapTeleopChannels: false,
        },
      },
      frame: {
        ...state.frame,
        motionEnabled: { left: true, right: true },
        motionAxisEnabled: {
          left: [true, true, true, true, true, true],
          right: [true, true, true, true, true, true],
        },
      },
    }))
    await renderApp()
    act(() => {
      useTelemetryStore.getState().stopMock()
      useTelemetryStore.setState((state) => ({
        telemetryLink: { state: 'live', lastFrameReceivedAt: Date.now() },
        frame: {
          ...state.frame,
          wsOk: true,
          halOk: true,
          motionEnabled: { left: true, right: true },
          motionAxisEnabled: {
            left: [true, true, true, true, true, true],
            right: [true, true, true, true, true, true],
          },
        },
      }))
    })

    const teleopLeft = document.querySelector<HTMLElement>('#teleop-left')
    expect(teleopLeft).toBeTruthy()
    const returnButton = [...teleopLeft!.querySelectorAll<HTMLButtonElement>('button')].find((item) => item.textContent?.includes('回工作原点'))
    expect(returnButton).toBeTruthy()

    fireEvent.click(returnButton!)

    await waitFor(() => expect(returnOriginSpy).toHaveBeenCalledWith('left'), { timeout: 1000 })
    expect(returnOriginSpy).not.toHaveBeenCalledWith('right')
  })

  it('disables Omega return-to-origin buttons when the motion side is not enabled', async () => {
    window.history.pushState({}, '', '/settings#teleop-left')
    useTelemetryStore.setState((state) => ({
      frame: {
        ...state.frame,
        motionEnabled: { left: false, right: true },
        motionAxisEnabled: {
          left: [false, false, false, false, false, false],
          right: [true, true, true, true, true, true],
        },
      },
    }))

    await renderApp()
    act(() => {
      useTelemetryStore.getState().stopMock()
      useTelemetryStore.setState((state) => ({
        telemetryLink: { state: 'live', lastFrameReceivedAt: Date.now() },
        frame: {
          ...state.frame,
          wsOk: true,
          halOk: true,
          motionEnabled: { left: false, right: true },
          motionAxisEnabled: {
            left: [false, false, false, false, false, false],
            right: [true, true, true, true, true, true],
          },
        },
      }))
    })

    const getTeleopCard = (side: 'left' | 'right') => {
      const card = document.querySelector<HTMLElement>(`#teleop-${side}`)
      expect(card).toBeTruthy()
      return card!
    }
    const getReturnButton = (side: 'left' | 'right') => {
      const button = [...getTeleopCard(side).querySelectorAll<HTMLButtonElement>('button')].find((item) => item.textContent?.includes('回工作原点'))
      expect(button).toBeTruthy()
      return button!
    }

    expect(getReturnButton('left')).toBeEnabled()
    expect(getReturnButton('right')).toBeDisabled()
  })

  it('does not show stale Omega pose values after the latest read failed', async () => {
    window.history.pushState({}, '', '/settings#teleop-left')
    useTelemetryStore.setState((state) => ({
      telemetryLink: { state: 'live', lastFrameReceivedAt: Date.now() },
      config: {
        ...state.config,
        teleop: { ...state.config.teleop, leftConnected: true },
      },
      frame: {
        ...state.frame,
        teleopHands: state.frame.teleopHands.map((hand) =>
          hand.side === 'left'
            ? {
                ...hand,
                connected: true,
                lastReadOk: false,
                pose: [0.01, 0.02, 0.03, 4, 5, 6],
                message: 'SDK read timeout',
              }
            : hand,
        ),
      },
    }))

    render(
      <MemoryRouter initialEntries={['/settings#teleop-left']}>
        <SettingsView />
      </MemoryRouter>,
    )

    const teleopCard = document.querySelector<HTMLElement>('#teleop-left')
    expect(teleopCard).toHaveTextContent('读数待恢复')
    expect(teleopCard).not.toHaveTextContent('10.0, 20.0, 30.0 mm')
    expect(teleopCard).not.toHaveTextContent('4.00, 5.00, 6.00°')
  })

  it('marks dashboard Omega hand status from per-hand telemetry reads', async () => {
    useTelemetryStore.setState((state) => ({
      diagnostics: state.diagnostics.map((item) => (item.key === 'omega7' ? { ...item, status: 'ok' } : item)),
      config: {
        ...state.config,
        teleop: { ...state.config.teleop, source: 'omega7', leftConnected: true, rightConnected: true },
      },
      frame: {
        ...state.frame,
        teleopHands: state.frame.teleopHands.map((hand) =>
          hand.side === 'right'
            ? { ...hand, connected: true, lastReadOk: false, message: 'SDK read timeout' }
            : { ...hand, connected: true, lastReadOk: true },
        ),
      },
    }))

    await renderApp()

    const leftPanel = screen.getByText('左机械臂').closest('section')
    const teleopChip = leftPanel?.querySelector<HTMLElement>('.device-chip-row button:last-child')
    expect(teleopChip).toHaveClass('device-chip-warn')
    expect(teleopChip).toHaveTextContent('读数待恢复')
  })

  it('demotes gripper enable controls when HAL-native teleop owns the gripper', async () => {
    window.history.pushState({}, '', '/settings#gripper-left')
    useTelemetryStore.setState((state) => ({
      config: {
        ...state.config,
        gripper: { ...state.config.gripper, driver: 'jodell', leftEnabled: false },
        teleop: { ...state.config.teleop, source: 'omega7', leftConnected: true },
      },
    }))
    await renderApp()

    const leftGripperCard = document.querySelector<HTMLElement>('#gripper-left')
    expect(leftGripperCard).toBeTruthy()
    expect(within(leftGripperCard!).getAllByText('随 Omega.7 自动遥操作').length).toBeGreaterThan(0)

    const mainActions = leftGripperCard!.querySelector<HTMLElement>('.gripper-action-section')
    expect(mainActions).toBeTruthy()
    expect(within(mainActions!).queryByRole('button', { name: '使能' })).not.toBeInTheDocument()
    expect(within(mainActions!).queryByRole('button', { name: '断使能' })).not.toBeInTheDocument()
    expect(within(leftGripperCard!).getByText('高级手动命令')).toBeInTheDocument()
    expect(within(leftGripperCard!).getByRole('button', { name: '手动下发使能' })).toBeInTheDocument()
  })

  it('runs the record precheck, save, and quality report flow', async () => {
    useTelemetryStore.setState((state) => ({
      telemetryLink: { state: 'live', lastFrameReceivedAt: Date.now() },
      config: {
        ...state.config,
        force: { ...state.config.force, source: 'nidaq' },
        teleop: { ...state.config.teleop, source: 'omega7', leftConnected: true, rightConnected: true },
      },
      frame: {
        ...state.frame,
        teleopHands: state.frame.teleopHands.map((hand) => ({
          ...hand,
          connected: true,
          lastReadOk: true,
          message: 'test fixture',
        })),
      },
      diagnostics: state.diagnostics.map((item) =>
        item.key === 'omega7' || item.key === 'gripper' ? { ...item, status: 'ok' } : item,
      ),
    }))
    await renderApp()
    fireEvent.click(screen.getByRole('link', { name: '录制' }))
    await waitFor(() => {
      expect(screen.getByText('开始采集会话')).toBeInTheDocument()
    })
    fireEvent.click(screen.getByRole('checkbox', { name: '右臂' }))
    fireEvent.click(screen.getByText('开始采集会话').closest('button')!)

    expect(screen.getByText('采集会话开始前硬件检查')).toBeInTheDocument()
    expect(useTelemetryStore.getState().recordSession.phase).toBe('idle')

    const confirmButton = screen.getByText('确认开始').closest('button')!
    expect(confirmButton).toBeDisabled()
    act(() => useTelemetryStore.setState((state) => ({ recordSession: { ...state.recordSession, resetReturnedSides: ['left', 'right'] } })))
    fireEvent.click(screen.getByRole('checkbox', { name: '已完成' }))
    await waitFor(() => expect(confirmButton).not.toBeDisabled())
    fireEvent.click(confirmButton)

    await waitFor(() => expect(useTelemetryStore.getState().recordSession.phase).toBe('recording'))
    fireEvent.click(screen.getByText(/保存/).closest('button')!)
    expect(useTelemetryStore.getState().recordSession.phase).toBe('saving')
    expect(screen.queryByText(/Episode #000/)).not.toBeInTheDocument()
    fireEvent.keyDown(window, { key: 'Escape' })
    expect(useTelemetryStore.getState().recordSession.phase).toBe('saving')

    await waitFor(() => expect(screen.getByText(/Episode #000/)).toBeInTheDocument())
    fireEvent.click(screen.getByText('接受并继续').closest('button')!)
    await waitFor(() => expect(useTelemetryStore.getState().recordSession.phase).toBe('resetting'))
  })

  it.each([
    ['DATASET_DIRECTORY_CONFLICT', '同名目录已包含非本应用数据集文件，请更换数据集名称。'],
    ['DATASET_CONTRACT_INCOMPATIBLE', '同名数据集的数据契约缺失或不兼容，无法续录，请更换数据集名称。'],
    ['DATASET_PARQUET_INVALID', '已有数据集的 Parquet 文件损坏、不完整或格式无效，无法续录。请更换数据集名称开始新录制，并保留原目录以便排查和恢复。'],
  ])('shows persistent record start error %s with logs closed and clears it on retry', async (code, message) => {
    vi.spyOn(api, 'fetchRecordStatus').mockResolvedValue({ active: false, recording: false })
    vi.spyOn(api, 'putConfig').mockResolvedValue(structuredClone(defaultConfig))
    const create = vi.spyOn(api, 'createSession').mockRejectedValue(
      new Error(formatApiErrorMessage(409, { detail: { code, message: 'backend reason' } })),
    )
    useTelemetryStore.setState({ logPanelOpen: false })
    render(<EpisodeControlPanel onStartSession={() => useTelemetryStore.getState().startRecordSession('existing', 'task')} />)
    expect(screen.getByRole('button', { name: '开始采集会话' })).toBeDisabled()
    fireEvent.click(screen.getByRole('checkbox', { name: '右臂' }))
    fireEvent.click(screen.getByRole('button', { name: '开始采集会话' }))
    expect(await screen.findByRole('alert')).toHaveTextContent(message)
    expect(useTelemetryStore.getState().recording).toBe(false)
    expect(useTelemetryStore.getState().recordSession.phase).toBe('idle')
    expect(screen.getByRole('button', { name: '开始采集会话' })).toBeEnabled()
    create.mockResolvedValue({ ok: true })
    fireEvent.click(screen.getByRole('button', { name: '开始采集会话' }))
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    await waitFor(() => expect(useTelemetryStore.getState().recordSession.phase).toBe('recording'))
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('starts the UI record timer only after the backend creates the session', async () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-05-22T00:00:00.000Z'))

    let resolveCreateSession: (value: api.RecordSessionCommandResponse) => void = () => undefined
    const createSessionPromise = new Promise<api.RecordSessionCommandResponse>((resolve) => {
      resolveCreateSession = resolve
    })
    vi.spyOn(api, 'fetchRecordStatus').mockResolvedValue({ active: false, recording: false })
    const createSessionSpy = vi.spyOn(api, 'createSession').mockReturnValue(createSessionPromise)

    useTelemetryStore.getState().startRecordSession('micro_assembly_v1', 'Assemble ICF target component')

    await vi.waitFor(() =>
      expect(createSessionSpy).toHaveBeenCalledWith('micro_assembly_v1', 'Assemble ICF target component', undefined),
    )
    expect(useTelemetryStore.getState().recording).toBe(false)
    expect(useTelemetryStore.getState().recordSession.phase).toBe('starting')
    expect(useTelemetryStore.getState().recordSession.phaseStartedAt).toBeNull()
    expect(useTelemetryStore.getState().recordSession.recorderElapsedS).toBe(0)
    expect(useTelemetryStore.getState().recordSession.recorderTotalS).toBe(-1)

    vi.setSystemTime(new Date('2026-05-22T00:00:02.000Z'))
    resolveCreateSession({ ok: true })
    await Promise.resolve()
    await Promise.resolve()

    expect(useTelemetryStore.getState().recording).toBe(true)
    expect(useTelemetryStore.getState().recordSession.phase).toBe('recording')
    expect(useTelemetryStore.getState().recordSession.phaseStartedAt).toBe(Date.now())
  })

  it('ignores duplicate record session starts while the first start is pending', async () => {
    let resolveCreateSession: (value: api.RecordSessionCommandResponse) => void = () => undefined
    const createSessionPromise = new Promise<api.RecordSessionCommandResponse>((resolve) => {
      resolveCreateSession = resolve
    })
    vi.spyOn(api, 'fetchRecordStatus').mockResolvedValue({ active: false, recording: false })
    vi.spyOn(api, 'putConfig').mockResolvedValue(structuredClone(defaultConfig))
    const createSessionSpy = vi.spyOn(api, 'createSession').mockReturnValue(createSessionPromise)

    useTelemetryStore.getState().startRecordSession('micro_assembly_demo', 'Assemble ICF target component')
    useTelemetryStore.getState().startRecordSession('micro_assembly_demo', 'Assemble ICF target component')

    await vi.waitFor(() => expect(createSessionSpy).toHaveBeenCalledTimes(1))

    resolveCreateSession({ ok: true })
    await vi.waitFor(() => expect(useTelemetryStore.getState().recordSession.phase).toBe('recording'))
  })

  it('syncs to backend recording when create reports an already-active session', async () => {
    const busyError = Object.assign(new Error('record session already active'), {
      status: 409,
      code: 'RECORDING_BUSY',
    }) as api.ApiCommandError
    const fetchRecordStatusSpy = vi.spyOn(api, 'fetchRecordStatus')
      .mockResolvedValueOnce({ active: false, recording: false })
      .mockResolvedValueOnce({
        active: true,
        recording: true,
        datasetName: 'micro_assembly_demo',
        task: 'Assemble ICF target component',
        elapsedS: 1.25,
        frameCount: 38,
        fps: 30,
      })
    vi.spyOn(api, 'putConfig').mockResolvedValue(structuredClone(defaultConfig))
    vi.spyOn(api, 'createSession').mockRejectedValue(busyError)

    useTelemetryStore.getState().startRecordSession('micro_assembly_demo', 'Assemble ICF target component')

    await vi.waitFor(() => expect(fetchRecordStatusSpy).toHaveBeenCalledTimes(2))
    await vi.waitFor(() => expect(useTelemetryStore.getState().recordSession.phase).toBe('recording'))
    expect(useTelemetryStore.getState().recording).toBe(true)
    expect(useTelemetryStore.getState().recordSession.recorderElapsedS).toBe(1.25)
    expect(useTelemetryStore.getState().recordSession.recorderFrameCount).toBe(38)
  })

  it('ignores duplicate return-to-origin requests while the first request is pending', async () => {
    let resolveReturnOrigin: (value: { ok: boolean }) => void = () => undefined
    const returnOriginPromise = new Promise<{ ok: boolean }>((resolve) => {
      resolveReturnOrigin = resolve
    })
    const returnOriginSpy = vi.spyOn(api, 'returnMotionOriginSide').mockReturnValue(returnOriginPromise)
    useTelemetryStore.setState((state) => ({
      frame: {
        ...state.frame,
        motionEnabled: { ...state.frame.motionEnabled, right: true },
        motionAxisEnabled: {
          ...state.frame.motionAxisEnabled,
          right: [true, true, true, true, true, true],
        },
      },
    }))

    const first = useTelemetryStore.getState().returnRecordMotionOrigin('right')
    const second = useTelemetryStore.getState().returnRecordMotionOrigin('right')

    expect(returnOriginSpy).toHaveBeenCalledTimes(1)
    expect(returnOriginSpy).toHaveBeenCalledWith('right')

    resolveReturnOrigin({ ok: true })
    await Promise.all([first, second])
  })

  it.each(['starting', 'recording', 'interrupted', 'saving', 'discarding', 'finishing'] as const)(
    'blocks work-origin return while recording is %s without processing data', async (phase) => {
      const returnSpy = vi.spyOn(api, 'returnMotionOriginSide').mockResolvedValue({ ok: true })
      useTelemetryStore.setState((state) => ({
        recordSession: { ...state.recordSession, phase, recorderFrameCount: 180 },
        frame: { ...state.frame, motionEnabled: { left: true, right: true },
          motionAxisEnabled: { left: [true, true, true, true, true, true], right: [true, true, true, true, true, true] } },
      }))
      useTelemetryStore.getState().homeRecordArms()
      await useTelemetryStore.getState().returnRecordMotionOrigin('left')
      expect(returnSpy).not.toHaveBeenCalled()
      expect(useTelemetryStore.getState().recordSession.phase).toBe(phase)
      expect(useTelemetryStore.getState().recordSession.recorderFrameCount).toBe(180)
      expect(JSON.stringify(useTelemetryStore.getState().logs)).toContain('保存或丢弃')
    },
  )

  it('returns only required record arms through recorded-origin side commands', async () => {
    const returnOriginSpy = vi.spyOn(api, 'returnMotionOriginSide').mockResolvedValue({ ok: true })
    const homeAllSpy = vi.spyOn(api, 'homeAll').mockResolvedValue({ ok: true })
    const homeMotionSideSpy = vi.spyOn(api, 'homeMotionSide').mockResolvedValue({ ok: true })
    const captureOriginSpy = vi.spyOn(api, 'captureMotionOrigin').mockResolvedValue({ ok: true })
    useTelemetryStore.setState((state) => ({
      frame: {
        ...state.frame,
        motionEnabled: { ...state.frame.motionEnabled, left: true },
        motionAxisEnabled: {
          ...state.frame.motionAxisEnabled,
          left: [true, true, true, true, true, true],
        },
      },
      recordSession: {
        ...state.recordSession,
        resetRequiredSides: ['left'],
      },
    }))

    useTelemetryStore.getState().homeRecordArms()

    await waitFor(() => expect(returnOriginSpy).toHaveBeenCalledTimes(1))
    expect(returnOriginSpy.mock.calls).toEqual([['left']])
    expect(homeAllSpy).not.toHaveBeenCalled()
    expect(homeMotionSideSpy).not.toHaveBeenCalled()
    expect(captureOriginSpy).not.toHaveBeenCalled()
  })

  it('does not expose origin capture from the record workflow store', async () => {
    expect(useTelemetryStore.getState()).not.toHaveProperty('captureRecordMotionOrigin')
  })

  it('saves the latest Kalman config before creating a record session', async () => {
    let resolveConfigSave: (value: typeof defaultConfig) => void = () => undefined
    const configSavePromise = new Promise<typeof defaultConfig>((resolve) => {
      resolveConfigSave = resolve
    })
    vi.spyOn(api, 'fetchRecordStatus').mockResolvedValue({ active: false, recording: false })
    const putConfigSpy = vi.spyOn(api, 'putConfig').mockReturnValue(configSavePromise)
    const createSessionSpy = vi.spyOn(api, 'createSession').mockResolvedValue({ ok: true })

    act(() => {
      useTelemetryStore.setState((state) => ({
        config: {
          ...state.config,
          teleop: { ...state.config.teleop, kalmanFilterEnabled: true },
        },
      }))
    })

    useTelemetryStore.getState().startRecordSession('micro_assembly_v1', 'Assemble ICF target component')

    await waitFor(() =>
      expect(putConfigSpy).toHaveBeenCalledWith(
        expect.objectContaining({
          teleop: expect.objectContaining({ kalmanFilterEnabled: true }),
        }),
      ),
    )
    expect(createSessionSpy).not.toHaveBeenCalled()

    resolveConfigSave(structuredClone(useTelemetryStore.getState().config))
    await Promise.resolve()
    await Promise.resolve()
    await Promise.resolve()

    expect(createSessionSpy).toHaveBeenCalledWith('micro_assembly_v1', 'Assemble ICF target component', undefined)
  })

  it('aligns the UI record timer to the backend recorder elapsed time', async () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-05-22T00:00:02.000Z'))

    vi.spyOn(api, 'fetchRecordStatus').mockResolvedValue({ active: false, recording: false })
    vi.spyOn(api, 'createSession').mockResolvedValue({
      ok: true,
      data: {
        active: true,
        recording: true,
        elapsedS: 0.55,
        frameCount: 16,
        fps: 30,
      },
      ts: Date.now(),
    })

    useTelemetryStore.getState().startRecordSession('micro_assembly_v1', 'Assemble ICF target component')

    await vi.waitFor(() => expect(useTelemetryStore.getState().recordSession.phase).toBe('recording'))
    const session = useTelemetryStore.getState().recordSession
    expect(session.phase).toBe('recording')
    expect(session.recorderElapsedS).toBeCloseTo(0.55, 3)
    expect(session.recorderFrameCount).toBe(16)
    expect(session.recorderFps).toBe(30)
    expect(Date.now() - (session.phaseStartedAt ?? 0)).toBeGreaterThanOrEqual(550)
  })

  it('keeps the recording progress bar visible when backend status omits the total duration', async () => {
    useTelemetryStore.setState((state) => ({
      recording: true,
      recordSession: {
        ...state.recordSession,
        phase: 'recording',
        phaseStartedAt: Date.now() - 5000,
        episodeTimeS: 20,
        recorderElapsedS: 5,
        recorderTotalS: -1,
      },
    }))

    render(<EpisodeControlPanel onStartSession={vi.fn()} />)

    expect(
      screen.getAllByRole('progressbar').some((bar) => bar.getAttribute('aria-valuenow') === '25'),
    ).toBe(true)
  })

  it('blocks record precheck until selected Omega.7 hands are ready', async () => {
    window.history.pushState({}, '', '/record')
    useTelemetryStore.setState((state) => ({
      telemetryLink: { state: 'live', lastFrameReceivedAt: Date.now() },
      config: {
        ...state.config,
        force: { ...state.config.force, source: 'nidaq' },
        teleop: { ...state.config.teleop, source: 'omega7' },
      },
      diagnostics: state.diagnostics.map((item) =>
        item.key === 'omega7' || item.key === 'gripper' ? { ...item, status: 'error' } : item,
      ),
    }))

    await renderApp()
    fireEvent.click(screen.getByRole('checkbox', { name: '左臂' }))
    fireEvent.click(screen.getByRole('checkbox', { name: '右臂' }))
    fireEvent.click(document.querySelector<HTMLButtonElement>('.record-action-stack button')!)

    const confirmButton = screen.getByRole('button', { name: '确认开始' })
    expect(confirmButton).toBeDisabled()
    act(() => useTelemetryStore.setState((state) => ({ recordSession: { ...state.recordSession, resetReturnedSides: ['left', 'right'] } })))
    const precheckDoneCheckbox = screen.getByRole('checkbox', { name: '已完成' })
    fireEvent.click(precheckDoneCheckbox)
    await new Promise((resolve) => window.setTimeout(resolve, 0))
    expect(confirmButton).toBeDisabled()

    act(() => {
      useTelemetryStore.getState().stopMock()
      useTelemetryStore.setState((state) => ({
        telemetryLink: { state: 'live', lastFrameReceivedAt: Date.now() },
        config: {
          ...state.config,
          teleop: { ...state.config.teleop, leftConnected: true, rightConnected: true },
        },
        frame: {
          ...state.frame,
          halOk: true,
          wsOk: true,
          cameras: state.frame.cameras.map((camera) => ({ ...camera, health: 'ok' as const })),
          teleopHands: state.frame.teleopHands.map((hand) => ({
            ...hand,
            connected: true,
            lastReadOk: true,
            message: 'test fixture',
          })),
        },
        diagnostics: state.diagnostics.map((item) =>
          item.key === 'omega7' || item.key === 'gripper' ? { ...item, status: 'ok' } : item,
        ),
      }))
    })

    await waitFor(() => expect(confirmButton).not.toBeDisabled())
  })

  it('blocks record precheck until both Omega.7 logical hands are connected', async () => {
    window.history.pushState({}, '', '/record')
    useTelemetryStore.setState((state) => ({
      telemetryLink: { state: 'live', lastFrameReceivedAt: Date.now() },
      config: {
        ...state.config,
        teleop: { ...state.config.teleop, leftConnected: false, rightConnected: false },
      },
      frame: {
        ...state.frame,
        teleopHands: state.frame.teleopHands.map((hand) => ({
          ...hand,
          connected: false,
          lastReadOk: false,
          message: 'logical teleop hand disconnected',
        })),
      },
      diagnostics: state.diagnostics.map((item) =>
        item.key === 'omega7' || item.key === 'gripper' ? { ...item, status: 'ok' } : item,
      ),
    }))

    await renderApp()
    fireEvent.click(screen.getByRole('checkbox', { name: '左臂' }))
    fireEvent.click(screen.getByRole('checkbox', { name: '右臂' }))
    fireEvent.click(document.querySelector<HTMLButtonElement>('.record-action-stack button')!)

    const confirmButton = screen.getByRole('button', { name: '确认开始' })
    const precheckDoneCheckbox = screen.getAllByRole('checkbox').at(-1)!
    fireEvent.click(precheckDoneCheckbox)
    await new Promise((resolve) => window.setTimeout(resolve, 500))

    expect(confirmButton).toBeDisabled()
  })

  it.each(['recording', 'saving'])('keeps the quality report visible when finish is pressed during %s, then finishes after acceptance', async (phase) => {
    useTelemetryStore.setState((state) => ({
      recording: true,
      recordSession: {
        ...state.recordSession,
        phase: 'recording',
        phaseStartedAt: Date.now(),
      },
    }))

    act(() => {
      if (phase === 'saving') useTelemetryStore.getState().saveRecordEpisode()
      useTelemetryStore.getState().finishRecordSession()
    })

    expect(useTelemetryStore.getState().recordSession.phase).toBe('saving')
    await waitFor(() => expect(useTelemetryStore.getState().recordSession.latestQualityReport).not.toBeNull())
    expect(useTelemetryStore.getState().recordSession.phase).toBe('reviewing')
    expect(useTelemetryStore.getState().recording).toBe(false)

    act(() => {
      useTelemetryStore.getState().acceptRecordQualityReport()
    })

    await waitFor(() => expect(useTelemetryStore.getState().recordSession.phase).toBe('idle'))
    expect(useTelemetryStore.getState().recording).toBe(false)
  })

  it.each([false, true])('does not resume recording or finalize when episode save fails (finish requested: %s)', async (finishRequested) => {
    const finishSpy = vi.spyOn(api, 'finishSession')
    vi.spyOn(api, 'saveEpisode').mockRejectedValue(new Error('native LeRobot save_episode failed'))
    vi.spyOn(api, 'fetchRecordStatus').mockResolvedValue({ active: true, recording: false })
    useTelemetryStore.setState((state) => ({
      recording: true,
      recordSession: {
        ...state.recordSession,
        phase: 'recording',
        phaseStartedAt: Date.now() - 1000,
        recorderFrameCount: 30,
        recorderElapsedS: 1,
      },
    }))

    act(() => {
      useTelemetryStore.getState().saveRecordEpisode()
      if (finishRequested) useTelemetryStore.getState().finishRecordSession()
    })

    await waitFor(() => expect(useTelemetryStore.getState().recordSession.phase).toBe('resetting'))
    expect(useTelemetryStore.getState().recording).toBe(false)
    expect(useTelemetryStore.getState().recordSession.latestQualityReport).toBeNull()
    expect(finishSpy).not.toHaveBeenCalled()
  })

  it('ignores reset skip unless the record workflow is resetting', async () => {
    useTelemetryStore.setState((state) => ({
      recording: false,
      recordSession: {
        ...state.recordSession,
        phase: 'idle',
        phaseStartedAt: null,
      },
    }))

    act(() => {
      useTelemetryStore.getState().skipRecordReset()
    })

    expect(useTelemetryStore.getState().recordSession.phase).toBe('idle')
    expect(useTelemetryStore.getState().recording).toBe(false)
  })

  it('keeps reset workflow when backend rejects reset skip', async () => {
    const error = Object.assign(new Error('record reset work origin is not ready'), {
      status: 409,
      code: 'RECORD_RESET_NOT_READY',
    }) as api.ApiCommandError
    const skipSpy = vi.spyOn(api, 'skipReset').mockRejectedValue(error)
    useTelemetryStore.setState((state) => ({
      recording: false,
      recordSession: {
        ...state.recordSession,
        phase: 'resetting',
        resetPending: true,
        resetRequiredSides: ['left'],
        resetReturnedSides: ['left'],
        resetReady: true,
      },
    }))

    act(() => {
      useTelemetryStore.getState().skipRecordReset()
    })

    await waitFor(() => expect(skipSpy).toHaveBeenCalledTimes(1))
    expect(useTelemetryStore.getState().recordSession.phase).toBe('resetting')
    expect(useTelemetryStore.getState().recording).toBe(false)
  })

  it('does not call reset skip while required work origin is not returned', async () => {
    const skipSpy = vi.spyOn(api, 'skipReset').mockResolvedValue({ ok: true })
    useTelemetryStore.setState((state) => ({
      recording: false,
      recordSession: {
        ...state.recordSession,
        phase: 'resetting',
        resetPending: true,
        resetRequiredSides: ['left'],
        resetReturnedSides: [],
        resetReady: false,
      },
    }))

    act(() => {
      useTelemetryStore.getState().skipRecordReset()
    })

    expect(skipSpy).not.toHaveBeenCalled()
    expect(useTelemetryStore.getState().recordSession.phase).toBe('resetting')
    expect(useTelemetryStore.getState().recording).toBe(false)
  })

  it('ignores duplicate reset skip while the first request is pending', async () => {
    let resolveSkip: (value: { ok: boolean; data: api.RecordStatusApi; ts: number }) => void = () => undefined
    const skipPromise = new Promise<{ ok: boolean; data: api.RecordStatusApi; ts: number }>((resolve) => {
      resolveSkip = resolve
    })
    const skipSpy = vi.spyOn(api, 'skipReset').mockReturnValue(skipPromise)
    useTelemetryStore.setState((state) => ({
      recording: false,
      recordSession: {
        ...state.recordSession,
        phase: 'resetting',
        resetPending: true,
        resetRequiredSides: ['left'],
        resetReturnedSides: ['left'],
        resetReady: true,
      },
    }))

    act(() => {
      useTelemetryStore.getState().skipRecordReset()
      useTelemetryStore.getState().skipRecordReset()
    })

    expect(skipSpy).toHaveBeenCalledTimes(1)

    resolveSkip({ ok: true, data: { active: true, recording: true, fps: 30 }, ts: Date.now() })
    await waitFor(() => expect(useTelemetryStore.getState().recordSession.phase).toBe('recording'))
  })

  it.each([false, true])('waits for discard acknowledgement before reset (failure: %s)', async (failure) => {
    let completeDiscard!: (value: Awaited<ReturnType<typeof api.discardEpisode>>) => void
    let failDiscard!: (reason: Error) => void
    const discardSpy = vi.spyOn(api, 'discardEpisode').mockReturnValue(new Promise((resolve, reject) => { completeDiscard = resolve; failDiscard = reject }))
    const originSpy = vi.spyOn(api, 'returnMotionOriginSide')
    useTelemetryStore.setState((state) => ({
      logs: [],
      recording: true,
      recordSession: {
        ...state.recordSession,
        episodeHistory: [],
        phase: 'recording',
        phaseStartedAt: Date.now() - 1000,
        recorderFrameCount: 12,
        recorderElapsedS: 1,
      },
    }))

    act(() => {
      useTelemetryStore.getState().discardRecordEpisode()
    })

    expect(useTelemetryStore.getState().recordSession.phase).toBe('discarding')
    useTelemetryStore.getState().discardRecordEpisode()
    useTelemetryStore.getState().homeRecordArms()
    await useTelemetryStore.getState().returnRecordMotionOrigin('left')
    expect(originSpy).not.toHaveBeenCalled()
    expect(useTelemetryStore.getState().logs.some((log) => log.msg.includes('已丢弃，等待复位'))).toBe(false)
    if (failure) {
      failDiscard(new Error('stop failed'))
      await waitFor(() => expect(useTelemetryStore.getState().recordSession.phase).toBe('interrupted'))
      expect(useTelemetryStore.getState().recordSession.resetPending).toBe(false)
      expect(useTelemetryStore.getState().recordSession.episodeHistory).toHaveLength(0)
      return
    }
    completeDiscard({ ok: true, data: {}, ts: Date.now() })
    await waitFor(() => expect(useTelemetryStore.getState().recordSession.phase).toBe('resetting'))

    const state = useTelemetryStore.getState()
    expect(discardSpy).toHaveBeenCalledTimes(1)
    expect(state.recording).toBe(false)
    expect(state.recordSession.phase).toBe('resetting')
    expect(state.recordSession.recorderTotalS).toBe(state.recordSession.resetTimeS)
  })

  it('ignores quality report acceptance when no report is pending', async () => {
    useTelemetryStore.setState((state) => ({
      recording: false,
      recordSession: {
        ...state.recordSession,
        phase: 'saving',
        latestQualityReport: null,
      },
    }))

    act(() => {
      useTelemetryStore.getState().acceptRecordQualityReport()
    })

    expect(useTelemetryStore.getState().recordSession.phase).toBe('saving')
    expect(useTelemetryStore.getState().recordSession.latestQualityReport).toBeNull()
  })

  it('keeps a confirmed right slave origin when accepting the quality report', async () => {
    const returnOriginSpy = vi.spyOn(api, 'returnMotionOriginSide').mockResolvedValue({ ok: true })
    useTelemetryStore.setState((state) => ({
      recording: true,
      recordSession: {
        ...state.recordSession,
        phase: 'recording',
        recorderFrameCount: 30,
        recorderElapsedS: 1,
        participation: { version: 'appstation.participation.v1', arms: ['right'], grippers: ['right'] },
      },
      frame: {
        ...state.frame,
        motionEnabled: { ...state.frame.motionEnabled, left: true },
        motionAxisEnabled: { ...state.frame.motionAxisEnabled, left: [true, true, true, true, true, true] },
      },
    }))

    act(() => useTelemetryStore.getState().saveRecordEpisode())
    await waitFor(() => expect(useTelemetryStore.getState().recordSession.phase).toBe('reviewing'))
    await act(async () => useTelemetryStore.getState().returnRecordMotionOrigin('left'))
    expect(returnOriginSpy).toHaveBeenCalledWith('left')
    expect(useTelemetryStore.getState().recordSession.resetReady).toBe(true)

    act(() => useTelemetryStore.getState().acceptRecordQualityReport())
    expect(useTelemetryStore.getState().recordSession.phase).toBe('resetting')
    expect(useTelemetryStore.getState().recordSession.resetReady).toBe(true)
    render(<EpisodeControlPanel onStartSession={() => undefined} />)
    expect(screen.getByRole('button', { name: '跳过复位，立即开始' })).not.toBeDisabled()
  })

  it('does not skip reset from a repeated Space shortcut after saving', async () => {
    window.history.pushState({}, '', '/record')
    await renderApp()
    useTelemetryStore.setState((state) => ({
      recording: false,
      recordSession: {
        ...state.recordSession,
        phase: 'resetting',
        phaseStartedAt: Date.now(),
        latestQualityReport: null,
      },
    }))

    fireEvent.keyDown(window, { key: ' ', repeat: true })

    expect(useTelemetryStore.getState().recordSession.phase).toBe('resetting')
    expect(useTelemetryStore.getState().recording).toBe(false)
  })

  it('does not bind F12 to emergency stop', async () => {
    await renderApp()
    fireEvent.keyDown(window, { key: 'F12' })
    expect(screen.queryByText('安全恢复确认')).not.toBeInTheDocument()
    expect(useTelemetryStore.getState().frame.dangerIndex).not.toBe(1.1)
  })

  it('renders the dataset quality review workbench', async () => {
    await renderApp()
    fireEvent.click(screen.getByRole('link', { name: '数据集' }))
    await waitFor(() => {
      expect(screen.getByText('数据集质检 Dataset')).toBeInTheDocument()
    })
    expect(screen.getByText('同步视频检查')).toBeInTheDocument()
    expect(screen.getByText('左机械臂轨迹')).toBeInTheDocument()
    expect(screen.getByText('右机械臂轨迹')).toBeInTheDocument()
    expect(screen.getByText('左力传感器实时曲线')).toBeInTheDocument()
    expect(screen.getByText('右力传感器实时曲线')).toBeInTheDocument()
  })

  it('submits transient Hugging Face upload settings from the dataset page', async () => {
    const hubToggleSpy = vi.spyOn(api, 'updateDatasetHubApi').mockResolvedValue({ ok: true, data: { pushToHub: true }, ts: Date.now() })
    const pushSpy = vi.spyOn(api, 'pushDatasetApi').mockResolvedValue({ ok: true, data: { queued: true, jobId: 'job-1' }, ts: Date.now() })

    useTelemetryStore.setState({ config: structuredClone(defaultConfig) })
    render(<DatasetView />)
    fireEvent.click(screen.getByRole('button', { name: /Hub 上传/ }))
    fireEvent.click(screen.getByRole('checkbox', { name: 'Hub 上传开关' }))
    fireEvent.change(screen.getByPlaceholderText('org/dataset-name'), { target: { value: 'lab/micro_assembly_v1' } })
    fireEvent.change(screen.getByLabelText('Local path'), { target: { value: 'E:\\data group\\micro_assembly_v1' } })
    fireEvent.change(screen.getByPlaceholderText('hf_xxx'), { target: { value: 'hf_transient_secret' } })
    fireEvent.click(screen.getByRole('checkbox', { name: 'Private' }))
    fireEvent.click(screen.getByRole('checkbox', { name: 'Dry-run' }))
    fireEvent.click(screen.getByRole('button', { name: '开始上传' }))

    await waitFor(() => expect(hubToggleSpy).toHaveBeenCalledWith(true))
    await waitFor(() => expect(pushSpy).toHaveBeenCalledWith('micro_assembly_v1', {
      repoId: 'lab/micro_assembly_v1',
      localPath: 'E:\\data group\\micro_assembly_v1',
      token: 'hf_transient_secret',
      private: true,
      dryRun: false,
    }))
    expect(await screen.findByText('Hub upload queued')).toBeInTheDocument()
    expect(screen.queryByDisplayValue('hf_transient_secret')).not.toBeInTheDocument()
  }, 30000)

  it('opens focused hardware settings from dashboard module buttons', async () => {
    await renderApp()
    const motionButton = document.querySelector<HTMLButtonElement>('.arm-hardware-panel .device-chip-row button')
    expect(motionButton).toBeTruthy()
    fireEvent.click(motionButton!)
    expect(window.location.pathname).toBe('/settings')
    expect(window.location.hash).toBe('#motion-right')
    await waitFor(() => {
      expect(screen.getByText('\u53f3\u81c2\u8fd0\u52a8\u63a7\u5236\u5361 \u00b7 Card 1')).toBeInTheDocument()
    })
    expect(screen.getByText('\u786c\u4ef6\u5de6\u4fa7\u901a\u9053')).toBeInTheDocument()
  })

  it('maps manual motion stop to the backend command route', async () => {
    await expect(stopMotionSide('left')).resolves.toMatchObject({ path: '/motion/left/stop' })
  })

  it('formats backend command errors with detail codes and messages', async () => {
    expect(formatApiErrorMessage(409, { detail: { code: 'RECORDING_BUSY', message: 'record session already active' } })).toBe(
      '录制会话已在运行，请先结束当前会话后再开始新的录制。（409 RECORDING_BUSY）',
    )
    expect(formatApiErrorMessage(409, { detail: { code: 'WORK_ORIGIN_MISSING', message: 'right motion work origin is not captured' } })).toBe(
      '目标硬件臂工作原点未设置，请先在设置页记录工作原点后再连接遥操作。（409 WORK_ORIGIN_MISSING）',
    )
  })

  it('maps PICO API helpers to backend routes', async () => {
    await expect(api.connectPicoAdb()).resolves.toMatchObject({ path: '/pico/adb/connect' })
    await expect(api.checkPicoStatus()).resolves.toMatchObject({ path: '/pico/status/check' })
    await expect(api.startPicoVision()).resolves.toMatchObject({ path: '/pico/vision/start' })
    await expect(api.stopPicoVision()).resolves.toMatchObject({ path: '/pico/vision/stop' })
  })

  it('renders visual PICO status and current IMX335 camera hardware', async () => {
    window.history.pushState({}, '', '/settings#teleop')
    await renderApp()

    const picoCard = document.querySelector<HTMLElement>('#teleop')
    const picoStrip = picoCard?.querySelector<HTMLElement>('.pico-status-strip')
    expect(picoStrip).toBeTruthy()
    expect(picoStrip).toHaveTextContent('10.90.129.166:5555')
    expect(picoStrip).toHaveTextContent('IF 13')
    expect(picoStrip).toHaveTextContent('IMX335 / index 1')

    const cameraCards = [
      document.querySelector<HTMLElement>('#camera-global'),
      document.querySelector<HTMLElement>('#camera-left'),
      document.querySelector<HTMLElement>('#camera-right'),
    ]
    for (const card of cameraCards) {
      expect(card).toBeTruthy()
      expect(card).toHaveTextContent('IMX335')
      expect(card?.querySelector('.camera-status-strip')).toBeTruthy()
    }
    expect(defaultConfig.cameras.global).toBe('IMX335 / index 0')
    expect(defaultConfig.cameras.wristLeft).toBe('index -1')
    expect(defaultConfig.cameras.wristRight).toBe('index -1')
  })

  it('syncs PICO connection results into the global status bar', async () => {
    window.history.pushState({}, '', '/settings#teleop')
    vi.spyOn(api, 'checkPicoStatus').mockResolvedValue({ ok: true, data: { ok: false, message: 'device offline' } })

    await renderApp()

    const statusBar = document.querySelector<HTMLElement>('.status-bar')
    expect(statusBar).toBeTruthy()
    await waitFor(() => expect(statusBar).toHaveTextContent('CAM 3/3'))
    expect(statusBar).toHaveTextContent('PICO 待检查')

    fireEvent.click((await screen.findByText('检查状态')).closest('button')!)

    await waitFor(() => expect(statusBar).toHaveTextContent('PICO 错误'))
    expect(useTelemetryStore.getState().picoConnection.message).toBe('device offline')
    expect(statusBar).toHaveTextContent('10.90.129.166')
  })

  it('renders hardware-specific settings from the reference manual', async () => {
    window.history.pushState({}, '', '/settings#motion-left')
    useTelemetryStore.setState((state) => ({
      config: {
        ...state.config,
        gripper: {
          ...state.config.gripper,
          driver: 'jodell',
          leftSlaveId: 10,
          rightSlaveId: 9,
          strokeMm: 26,
        },
        teleop: { ...state.config.teleop, source: 'omega7', leftConnected: false, rightConnected: false },
      },
      // P0：使能入口在 live 遥测未建立时禁用；本用例需先模拟可用链路。
      telemetryLink: { state: 'live', lastFrameReceivedAt: Date.now() },
      frame: {
        ...state.frame,
        halOk: true,
        wsOk: true,
        motionAxisEnabled: {
          left: Array.from({ length: 6 }, () => false),
          right: Array.from({ length: 6 }, () => false),
        },
      },
      motionCommand: { left: initialMotionCommand(), right: initialMotionCommand() },
    }))
    render(
      <MemoryRouter initialEntries={['/settings#motion-left']}>
        <SettingsView />
      </MemoryRouter>,
    )
    await waitFor(() => {
      expect(screen.getByText('左臂运动控制卡 · Card 0')).toBeInTheDocument()
    })
    expect(screen.getByText('右臂运动控制卡 · Card 1')).toBeInTheDocument()
    expect(screen.getByText('0,1,3,5,4,2')).toBeInTheDocument()
    expect(screen.getByText('2,0,5,8,1,7')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('tab', { name: '安全与力觉' }))
    await waitFor(() => {
      expect(screen.getAllByText(/mN·m/).length).toBeGreaterThan(0)
    })
    fireEvent.click(screen.getByRole('tab', { name: '遥操作' }))
    await waitFor(() => {
      expect(screen.getByDisplayValue('COM8')).toBeInTheDocument()
    })
    expect(screen.getByDisplayValue('COM9')).toBeInTheDocument()
    const leftGripperCard = document.querySelector<HTMLElement>('#gripper-left')
    const rightGripperCard = document.querySelector<HTMLElement>('#gripper-right')
    expect(leftGripperCard).toHaveTextContent('COM9')
    expect(leftGripperCard).toHaveTextContent('从站 9')
    expect(rightGripperCard).toHaveTextContent('COM8')
    expect(rightGripperCard).toHaveTextContent('从站 10')
    expect(screen.getAllByText('0-26 mm').length).toBeGreaterThan(0)
    fireEvent.click(screen.getByRole('tab', { name: '运动控制' }))
    await waitFor(() => {
      expect(screen.getAllByText('初始速度').length).toBeGreaterThan(0)
    })
    expect(screen.queryByText('最大加速度')).not.toBeInTheDocument()
    expect(screen.getAllByText('加速时间').length).toBeGreaterThan(0)
    expect(screen.getAllByText('减速时间').length).toBeGreaterThan(0)
    expect(screen.getAllByText('相对工作原点位置').length).toBeGreaterThan(0)
    expect(screen.getAllByText('绝对软限位下限').length).toBeGreaterThan(0)
    expect(screen.getAllByText('命令力限制 N').length).toBeGreaterThan(0)
    fireEvent.click(screen.getByRole('tab', { name: '系统连接' }))
    await waitFor(() => {
      expect(screen.getByText('HAL API 地址')).toBeInTheDocument()
    })
    expect(screen.queryByText(/\?\?\?\?/)).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('tab', { name: '遥操作' }))
    await waitFor(() => {
      expect(screen.getAllByText('手册未给出').length).toBeGreaterThan(0)
    })
    fireEvent.click(screen.getByRole('tab', { name: '视觉' }))
    await waitFor(() => {
      expect(screen.getByRole('heading', { name: 'PICO-4 视觉推流' })).toBeInTheDocument()
    })
    expect(screen.getByText('连接无线 ADB')).toBeInTheDocument()
    expect(screen.getByText('重新识别网口')).toBeInTheDocument()
    expect(screen.getByText('启动视觉')).toBeInTheDocument()
    const globalCameraCard = document.querySelector<HTMLElement>('#camera-global')
    const leftCameraCard = document.querySelector<HTMLElement>('#camera-left')
    const rightCameraCard = document.querySelector<HTMLElement>('#camera-right')
    expect(globalCameraCard).toBeTruthy()
    expect(leftCameraCard).toBeTruthy()
    expect(rightCameraCard).toBeTruthy()
    for (const card of [globalCameraCard, leftCameraCard, rightCameraCard]) {
      expect(card!.textContent).toContain('640x480')
      expect(card!.textContent).toContain('应用参数')
      expect(card!.textContent).toContain('重连预览')
      expect(card!.textContent).toContain('Exposure')
      expect(card!.textContent).toContain('Gain')
    }
    expect(within(globalCameraCard!).queryByRole('button', { name: '枚举' })).not.toBeInTheDocument()
    expect(within(globalCameraCard!).queryByRole('button', { name: '重连' })).not.toBeInTheDocument()
    expect(screen.getByText('选择硬件快照')).toBeInTheDocument()
    expect(screen.getByText('保存硬件快照')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('tab', { name: '运动控制' }))
    await waitFor(() => {
      expect(screen.getAllByText('选择运动参数')).toHaveLength(2)
    })
    expect(screen.getAllByText('保存运动参数')).toHaveLength(2)
    expect(screen.getAllByText('使能全部')[0].closest('button')).toBeEnabled()
    expect(screen.getAllByText('记录工作原点')[0].closest('button')).toBeEnabled()
    fireEvent.click(screen.getByRole('tab', { name: '遥操作' }))
    await waitFor(() => {
      expect(screen.getAllByText('连接主手').length).toBeGreaterThan(0)
    })
    expect(screen.getAllByText('回工作原点').length).toBeGreaterThan(0)
    expect(screen.getAllByText('平移比例').length).toBeGreaterThan(0)
    expect(screen.getAllByText('旋转比例').length).toBeGreaterThan(0)
    expect(screen.queryByText('数据轮询周期 ms')).not.toBeInTheDocument()
    expect(screen.getAllByText('命令更新周期 ms').length).toBeGreaterThan(0)
    expect(screen.getAllByText('Off / Free').length).toBeGreaterThan(0)
    expect(defaultConfig.teleop.stabilityMode).toBe('off')
    expect(defaultConfig.teleop).not.toHaveProperty('engine')
    expect(defaultConfig.teleop.controlMode).toBe('incremental_position')
    expect(defaultConfig.teleop.mappingMode).toBe('direct')
    expect(defaultConfig.teleop.nativeLoopHz).toBe(100)
    expect(defaultConfig.teleop.swapHands).toBe(false)
    expect(defaultConfig.teleop.swapTeleopChannels).toBe(true)
    expect(defaultConfig.teleop.leftSoftLimitMin).toEqual([-25000, -37500, -37500, -5, -30, -7])
    expect(defaultConfig.teleop.leftSoftLimitMax).toEqual([25000, 37500, 37500, 95, 30, 7])
    expect(defaultConfig.teleop.rightEnabledAxes).toEqual([true, true, true, true, true, true])
    expect(defaultConfig.teleop.rightSoftLimitMin).toEqual([-25000, -37500, -37500, -95, -30, -7])
    expect(defaultConfig.teleop.rightSoftLimitMax).toEqual([25000, 37500, 37500, 5, 30, 7])
    expect(defaultConfig.motion.rotationWorkLimits.left.roll).toEqual({ min: -5, max: 95 })
    expect(defaultConfig.motion.rotationWorkLimits.left.pitch).toEqual({ min: -30, max: 30 })
    expect(defaultConfig.cameras.tuning.global.autoExposure).toBe(true)
    expect(defaultConfig.cameras.tuning.global.autoWhiteBalance).toBe(true)
    expect(defaultConfig.cameras.tuning.wrist_left.autoExposure).toBe(true)
    expect(defaultConfig.cameras.tuning.wrist_left.autoWhiteBalance).toBe(true)
    expect(defaultConfig.cameras.tuning.wrist_right.autoExposure).toBe(true)
    expect(defaultConfig.cameras.tuning.wrist_right.autoWhiteBalance).toBe(true)
    expect(defaultConfig.motion.rotationWorkLimits.right.roll).toEqual({ min: -95, max: 5 })
    expect(defaultConfig.motion.rotationWorkLimits.right.pitch).toEqual({ min: -30, max: 30 })
    expect(defaultConfig.teleop.leftTranslationScale).toBe(1)
    expect(defaultConfig.teleop.rightTranslationScale).toBe(1)
    expect(defaultConfig.teleop.leftRotationScale).toBe(1)
    expect(defaultConfig.teleop.rightRotationScale).toBe(1)
    expect(defaultConfig.teleop.leftAxisOutputScale).toEqual([0.6, 0.5, 0.375, 0.6, 0.08, 0.1])
    expect(defaultConfig.teleop.rightAxisOutputScale).toEqual([0.6, 0.5, 0.375, 0.6, 0.08, 0.001])
    expect(defaultConfig.teleop.translationStartVelocityUmS).toBe(600)
    expect(defaultConfig.teleop.translationMaxVelocityUmS).toBe(8000)
    expect(defaultConfig.teleop.rotationStartVelocityDegS).toBe(1)
    expect(defaultConfig.teleop.rotationMaxVelocityDegS).toBe(12)
    expect(defaultConfig.teleop.motionProfileAccSec).toBe(0.05)
    expect(defaultConfig.teleop.motionProfileDecSec).toBe(0.05)
    expect(defaultConfig.teleop.translationPulseDeadband).toBe(2)
    expect(defaultConfig.teleop.rotationPulseDeadband).toBe(2)
    expect(defaultConfig.teleop.translationInputEpsilon).toBe(0.00002)
    expect(defaultConfig.teleop.rotationInputEpsilon).toBe(0.03)
    expect(defaultConfig.teleop.translationMinActivePulse).toBe(3)
    expect(defaultConfig.teleop.rotationMinActivePulse).toBe(3)
    expect(defaultConfig.teleop.continuousMicroConfirmTicks).toBe(0)
    expect(defaultConfig.teleop.leftImpulseCoeff).toEqual([-5000000, -5000000, -10000000, 1667, 2500, -333.3333])
    expect(defaultConfig.teleop.rightImpulseCoeff).toEqual([-5000000, 10000000, -5000000, 1667, -2500, 3333.333])
    expect(defaultConfig.teleop.gripperTeleop.leftSourceHand).toBe('PhysicalLeft')
    expect(defaultConfig.teleop.gripperTeleop.rightSourceHand).toBe('PhysicalRight')
    expect(defaultConfig.teleop.gripperTeleop.rightGapInvert).toBe(false)
    expect(defaultConfig.teleop.gripperTeleop.gripTorque).toBe(1)
    expect(defaultConfig.teleop.gripperTeleop.releaseTorque).toBe(1)
    expect(defaultConfig.gripper.icfTargetProtectionEnabled).toBe(true)
    expect(defaultConfig.gripper.icfTargetMinGapMm).toBe(1.02)
    expect(defaultConfig.motion.leftProfile.translation.maxSpeed).toBe(4000)
    expect(defaultConfig.motion.leftProfile.rotation.maxSpeed).toBe(6)
    expect(defaultConfig.motion.kinematics.rightPhysicalAxis).toEqual([2, 0, 5, 8, 1, 7])
    expect(document.querySelector('#teleop-pico')).toBeTruthy()
  }, 30000)

  it('routes PICO vision controls through backend commands', async () => {
    window.history.pushState({}, '', '/settings#teleop')
    const connectSpy = vi.spyOn(api, 'connectPicoAdb').mockResolvedValue({ ok: true })
    const statusSpy = vi.spyOn(api, 'checkPicoStatus').mockResolvedValue({ ok: true, data: { ok: false, message: 'device offline' } })
    const startSpy = vi.spyOn(api, 'startPicoVision').mockResolvedValue({ ok: true })
    const stopSpy = vi.spyOn(api, 'stopPicoVision').mockResolvedValue({ ok: true })

    await renderApp()

    fireEvent.click((await screen.findByText('连接无线 ADB')).closest('button')!)
    await waitFor(() => expect(connectSpy).toHaveBeenCalledTimes(1))
    fireEvent.click(screen.getByText('检查状态').closest('button')!)
    await waitFor(() => expect(statusSpy).toHaveBeenCalledTimes(1))
    fireEvent.click(screen.getByText('启动视觉').closest('button')!)
    await waitFor(() => expect(startSpy).toHaveBeenCalledTimes(1))
    fireEvent.click(screen.getByText('停止视觉').closest('button')!)
    await waitFor(() => expect(stopSpy).toHaveBeenCalledTimes(1))

    expect(statusSpy).toHaveBeenCalledTimes(1)
    expect(startSpy).toHaveBeenCalledTimes(1)
    expect(stopSpy).toHaveBeenCalledTimes(1)
  })

  it('only keeps camera grid overlays on the global preview', async () => {
    await renderApp()
    const globalFrame = document.querySelector<HTMLElement>('.camera-frame-global')
    const leftWristFrame = document.querySelector<HTMLElement>('.camera-frame-wrist_left')
    const rightWristFrame = document.querySelector<HTMLElement>('.camera-frame-wrist_right')

    expect(globalFrame?.querySelector('.camera-grid')).toBeTruthy()
    expect(globalFrame?.querySelector('.camera-reticle')).toBeTruthy()
    expect(leftWristFrame?.querySelector('.camera-grid')).toBeNull()
    expect(leftWristFrame?.querySelector('.camera-reticle')).toBeNull()
    expect(rightWristFrame?.querySelector('.camera-grid')).toBeNull()
    expect(rightWristFrame?.querySelector('.camera-reticle')).toBeNull()
  })

  it('places camera parameter actions inside the tuning panel', async () => {
    window.history.pushState({}, '', '/settings#camera-global')
    await renderApp()
    const globalCameraCard = document.querySelector<HTMLElement>('#camera-global')
    expect(globalCameraCard).toBeTruthy()
    const headerActions = globalCameraCard!.querySelector<HTMLElement>('.hardware-config-actions')
    const tuningPanel = globalCameraCard!.querySelector<HTMLElement>('.camera-tuning-panel')

    expect(tuningPanel).toBeTruthy()
    expect(within(tuningPanel!).getByText('曝光 / 增益')).toBeInTheDocument()
    expect(within(tuningPanel!).getByText('应用参数')).toBeInTheDocument()
    expect(within(tuningPanel!).getByText('重连预览')).toBeInTheDocument()
    expect(headerActions?.textContent ?? '').not.toContain('应用参数')
  })

  it('uses a single force certificate confirmation control for the NI-DAQ backup', async () => {
    window.history.pushState({}, '', '/settings#force-left')
    await renderApp()
    const forceCard = document.querySelector<HTMLElement>('#force-left')
    expect(forceCard).toBeTruthy()
    fireEvent.change(within(forceCard!).getByLabelText('数据源'), { target: { value: 'nidaq' } })
    expect(within(forceCard!).queryByText('标定证书待确认')).not.toBeInTheDocument()
    expect(within(forceCard!).getByText('标定证书')).toBeInTheDocument()
    const certificate = within(forceCard!).getByRole('checkbox', { name: '标定证书' })
    expect(certificate).not.toBeChecked()
    fireEvent.click(certificate)
    expect(certificate).toBeChecked()
    expect(within(forceCard!).getByText('已确认')).toBeInTheDocument()
  })

  it('saves and applies a motion parameter snapshot from settings', async () => {
    window.history.pushState({}, '', '/settings#motion-left')
    await renderApp()
    fireEvent.click(screen.getAllByText('保存运动参数')[0].closest('button')!)
    const dialog = (await screen.findByText('保存左臂运动控制卡参数')).closest('[role="dialog"]') as HTMLElement
    fireEvent.change(within(dialog).getByRole('textbox'), { target: { value: '微装配运动默认' } })
    fireEvent.click(within(dialog).getByRole('button', { name: '保存' }))
    await waitFor(() => expect(useTelemetryStore.getState().parameterSnapshots.some((snapshot) => snapshot.name === '微装配运动默认')).toBe(true))

    fireEvent.click(screen.getAllByText('选择运动参数')[0].closest('summary')!)
    fireEvent.click(await screen.findByText('微装配运动默认'))
    expect(useTelemetryStore.getState().logs.at(-1)?.msg).toContain('左臂运动控制卡快照已应用')

    fireEvent.click(screen.getAllByText('选择运动参数')[0].closest('summary')!)
    fireEvent.click(await screen.findByLabelText('删除 微装配运动默认'))
    await waitFor(() => expect(useTelemetryStore.getState().parameterSnapshots.some((snapshot) => snapshot.name === '微装配运动默认')).toBe(false))
  }, 20000)

  it('shows before and after values before applying camera parameters', async () => {
    window.history.pushState({}, '', '/settings#camera-global')
    await renderApp()
    const globalCameraCard = document.querySelector<HTMLElement>('#camera-global')
    expect(globalCameraCard).toBeTruthy()

    fireEvent.click(within(globalCameraCard!).getByRole('button', { name: '应用参数' }))

    const dialog = (await screen.findByText('应用全局相机参数')).closest('[role="dialog"]') as HTMLElement
    expect(dialog).toBeTruthy()
    expect(within(dialog).getByText('当前')).toBeInTheDocument()
    expect(within(dialog).getByText('将应用')).toBeInTheDocument()
    expect(within(dialog).getAllByText('Exposure').length).toBeGreaterThan(0)
    expect(within(dialog).getAllByText('Gain').length).toBeGreaterThan(0)
    expect(within(dialog).getByRole('button', { name: '确认应用' })).toBeInTheDocument()
  }, 10000)

  it('shows before and after state before recording the work origin', async () => {
    window.history.pushState({}, '', '/settings#motion-left')
    await renderApp()
    const leftCard = document.querySelector<HTMLElement>('#motion-left')
    expect(leftCard).toBeTruthy()

    fireEvent.click(within(leftCard!).getByText('记录工作原点').closest('button')!)

    const dialog = (await screen.findByText('左臂记录工作原点')).closest('[role="dialog"]') as HTMLElement
    expect(dialog).toBeTruthy()
    expect(within(dialog).getByText('当前')).toBeInTheDocument()
    expect(within(dialog).getByText('将应用')).toBeInTheDocument()
    expect(within(dialog).getByText('确认记录工作原点')).toBeInTheDocument()
  }, 10000)

  it('returns to saved hardware reference without mechanical seeking from the motion card', async () => {
    window.history.pushState({}, '', '/settings#motion-left')
    useTelemetryStore.getState().config.motion.homeReference.rightAxisConfirmed = [true, true, true, true, true, true]
    const homeSpy = vi.spyOn(api, 'homeMotionSide').mockResolvedValue({ ok: true })
    const returnSpy = vi.spyOn(api, 'returnHardwareReferenceSide').mockResolvedValue({ ok: true })
    const captureSpy = vi.spyOn(api, 'captureMotionOrigin').mockResolvedValue({ ok: true })

    await renderApp()
    const leftCard = document.querySelector<HTMLElement>('#motion-left')
    expect(leftCard).toBeTruthy()

    await waitFor(() => expect(within(leftCard!).getByText('返回机械参考点').closest('button')).toBeEnabled())
    fireEvent.click(within(leftCard!).getByText('返回机械参考点').closest('button')!)
    fireEvent.click(within(leftCard!).getByRole('button', { name: '全选六轴' }))
    fireEvent.click(within(leftCard!).getByRole('button', { name: '审阅返回动作' }))
    const dialog = (await screen.findByText('左臂返回机械参考点')).closest('[role="dialog"]') as HTMLElement
    fireEvent.click(within(dialog).getByText('确认返回机械参考点').closest('button')!)

    await waitFor(() => expect(returnSpy).toHaveBeenCalledWith('right', ['X', 'Y', 'Z', 'Roll', 'Pitch', 'Yaw']))
    expect(homeSpy).not.toHaveBeenCalled()
    expect(captureSpy).not.toHaveBeenCalled()
  }, 10000)

  it('executes settings gripper targets through operator-view side mapping even when cached enable flags are false', async () => {
    window.history.pushState({}, '', '/settings#gripper-left')
    useTelemetryStore.setState((state) => ({
      config: {
        ...state.config,
        gripper: {
          ...state.config.gripper,
          strokeMm: 26,
          leftEnabled: false,
          rightEnabled: false,
          targetLeftMm: 7,
          targetRightMm: 17,
        },
      },
    }))
    await renderApp()
    const leftGripperCard = document.querySelector<HTMLElement>('#gripper-left')
    const rightGripperCard = document.querySelector<HTMLElement>('#gripper-right')
    expect(leftGripperCard).toBeTruthy()
    expect(rightGripperCard).toBeTruthy()

    fireEvent.click(within(leftGripperCard!).getByText('执行目标').closest('button')!)

    const leftDialog = (await screen.findByText('左臂夹爪执行目标')).closest('[role="dialog"]') as HTMLElement
    expect(leftDialog).toBeTruthy()
    expect(within(leftDialog).getByText('当前')).toBeInTheDocument()
    expect(within(leftDialog).getByText('将应用')).toBeInTheDocument()
    expect(within(leftDialog).getByText('目标开合')).toBeInTheDocument()
    expect(within(within(leftDialog).getByText('目标开合').closest('.action-compare-row') as HTMLElement).getByText('17.0 mm')).toBeInTheDocument()
    fireEvent.click(within(leftDialog).getByText('确认执行').closest('button')!)
    await waitFor(() => expect(useTelemetryStore.getState().logs.some((log) => log.msg.includes('左夹爪 目标 17.0mm'))).toBe(true))

    fireEvent.click(within(rightGripperCard!).getByText('执行目标').closest('button')!)

    const rightDialog = (await screen.findByText('右臂夹爪执行目标')).closest('[role="dialog"]') as HTMLElement
    expect(rightDialog).toBeTruthy()
    expect(within(rightDialog).getByText('当前')).toBeInTheDocument()
    expect(within(rightDialog).getByText('将应用')).toBeInTheDocument()
    expect(within(rightDialog).getByText('目标开合')).toBeInTheDocument()
    expect(within(within(rightDialog).getByText('目标开合').closest('.action-compare-row') as HTMLElement).getByText('7.0 mm')).toBeInTheDocument()
    fireEvent.click(within(rightDialog).getByText('确认执行').closest('button')!)
    await waitFor(() => expect(useTelemetryStore.getState().logs.some((log) => log.msg.includes('右夹爪 目标 7.0mm'))).toBe(true))
    expect(useTelemetryStore.getState().config.gripper.targetLeftMm).toBe(7)
    expect(useTelemetryStore.getState().config.gripper.targetRightMm).toBe(17)
  }, 10000)

  it('records manual gripper targets with hardware sides mapped from operator controls even when cached enable flags are false', async () => {
    window.history.pushState({}, '', '/settings#manual')
    useTelemetryStore.setState((state) => ({
      config: {
        ...state.config,
        gripper: {
          ...state.config.gripper,
          strokeMm: 26,
          leftEnabled: false,
          rightEnabled: false,
          targetLeftMm: 7,
          targetRightMm: 17,
        },
      },
    }))
    await renderApp()
    fireEvent.click(screen.getByText('开始记录').closest('button')!)
    const leftGripperCard = screen.getByText('左臂夹爪手动控制').closest('article')
    const rightGripperCard = screen.getByText('右臂夹爪手动控制').closest('article')
    expect(leftGripperCard).toBeTruthy()
    expect(rightGripperCard).toBeTruthy()

    fireEvent.click(within(leftGripperCard as HTMLElement).getByRole('button', { name: '执行目标' }))

    const leftDialog = (await screen.findByText('左臂夹爪执行目标')).closest('[role="dialog"]') as HTMLElement
    expect(leftDialog).toBeTruthy()
    expect(within(leftDialog).getByText('当前')).toBeInTheDocument()
    expect(within(leftDialog).getByText('将应用')).toBeInTheDocument()
    expect(within(within(leftDialog).getByText('目标开合').closest('.action-compare-row') as HTMLElement).getByText('17.0 mm')).toBeInTheDocument()
    fireEvent.click(within(leftDialog).getByText('确认执行').closest('button')!)
    await waitFor(() => expect(useTelemetryStore.getState().manualControl.draftActions).toHaveLength(1))
    expect(useTelemetryStore.getState().manualControl.draftActions[0]).toMatchObject({
      type: 'gripper',
      side: 'right',
      command: 'target',
      targetMm: 17,
    })
    expect(useTelemetryStore.getState().logs.some((log) => log.msg.includes('左夹爪 目标 17.0mm'))).toBe(true)

    fireEvent.click(within(rightGripperCard as HTMLElement).getByRole('button', { name: '执行目标' }))

    const rightDialog = (await screen.findByText('右臂夹爪执行目标')).closest('[role="dialog"]') as HTMLElement
    expect(rightDialog).toBeTruthy()
    expect(within(rightDialog).getByText('当前')).toBeInTheDocument()
    expect(within(rightDialog).getByText('将应用')).toBeInTheDocument()
    expect(within(within(rightDialog).getByText('目标开合').closest('.action-compare-row') as HTMLElement).getByText('7.0 mm')).toBeInTheDocument()
    fireEvent.click(within(rightDialog).getByText('确认执行').closest('button')!)
    await waitFor(() => expect(useTelemetryStore.getState().manualControl.draftActions).toHaveLength(2))
    expect(useTelemetryStore.getState().manualControl.draftActions[1]).toMatchObject({
      type: 'gripper',
      side: 'left',
      command: 'target',
      targetMm: 7,
    })
    expect(useTelemetryStore.getState().logs.some((log) => log.msg.includes('右夹爪 目标 7.0mm'))).toBe(true)
  }, 10000)

  it('renders manual control instead of old jog/developer pages', async () => {
    window.history.pushState({}, '', '/settings#manual')
    await renderApp()
    expect(screen.getAllByText('手动控制').length).toBeGreaterThan(0)
    expect(screen.getByText('左臂手动控制')).toBeInTheDocument()
    expect(screen.getByText('右臂手动控制')).toBeInTheDocument()
    expect(screen.getByText('左臂夹爪手动控制')).toBeInTheDocument()
    expect(screen.getByText('右臂夹爪手动控制')).toBeInTheDocument()
    expect(screen.getAllByText(/um/).length).toBeGreaterThan(0)
    expect(screen.getAllByText(/°/).length).toBeGreaterThan(0)
    expect(screen.queryByText('单轴点动')).not.toBeInTheDocument()
    expect(screen.queryByText('力觉示波器')).not.toBeInTheDocument()
    expect(screen.queryByText('开发者模式')).not.toBeInTheDocument()
  })

  it('enables Card 0 Yaw in manual controls', async () => {
    window.history.pushState({}, '', '/settings#manual')
    await renderApp()

    const operatorLeftCard = screen.getByText('左臂手动控制').closest('article')
    expect(operatorLeftCard).toBeTruthy()
    expect(within(operatorLeftCard!).getByRole('button', { name: 'Yaw' })).toBeEnabled()
  })

  it('allows the Card 0 Yaw teleop axis mask to be controlled', async () => {
    window.history.pushState({}, '', '/settings#teleop-right')
    await renderApp()

    const teleopCard = document.getElementById('teleop-right')
    expect(teleopCard).toBeTruthy()
    const yawRow = within(teleopCard!).getByText('Yaw').parentElement
    expect(yawRow).toBeTruthy()
    const yawSwitch = within(yawRow!).getByRole('checkbox')
    expect(yawSwitch).toBeEnabled()
    expect(yawSwitch).toBeChecked()
  })

  it('records arm and gripper manual actions into replay memory', async () => {
    window.history.pushState({}, '', '/settings#manual')
    useTelemetryStore.setState((state) => ({
      config: {
        ...state.config,
        gripper: { ...state.config.gripper, leftEnabled: true },
      },
    }))
    await renderApp()
    fireEvent.click(screen.getByText('开始记录').closest('button')!)
    const leftArmCard = screen.getByText('左臂手动控制').closest('article')
    const leftGripperCard = screen.getByText('左臂夹爪手动控制').closest('article')
    expect(leftArmCard).toBeTruthy()
    expect(leftGripperCard).toBeTruthy()
    fireEvent.click(within(leftArmCard as HTMLElement).getByText('+100um').closest('button')!)
    fireEvent.click(within(leftGripperCard as HTMLElement).getByText(/打\s*开/).closest('button')!)
    const actions = useTelemetryStore.getState().manualControl.draftActions
    expect(actions[0]).toMatchObject({ type: 'arm-axis', side: 'right', axis: 'X' })
    expect(actions[1]).toMatchObject({ type: 'gripper', side: 'right', command: 'open' })
    expect(screen.getAllByText(/左臂 X \+100\.0um/).length).toBeGreaterThan(0)
    expect(screen.getAllByText('左夹爪 打开').length).toBeGreaterThan(0)
    fireEvent.click(screen.getByText('保存动作记忆').closest('button')!)
    expect(screen.getByText('动作记忆 1')).toBeInTheDocument()
    expect(screen.getByText(/2 steps/)).toBeInTheDocument()
    fireEvent.click(screen.getByText('回放').closest('button')!)
    expect(useTelemetryStore.getState().manualControl.replayingMemoryId).not.toBeNull()
    expect(useTelemetryStore.getState().logs.at(-1)?.msg).toContain('Manual memory replay queued')
  })

  it('runs test fixture hardware commands without backend calls', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockRejectedValue(new Error('fixture 禁止真实网络'))
    window.history.pushState({}, '', '/settings#force-left')
    useTelemetryStore.setState((state) => ({
      config: { ...state.config, force: { ...state.config.force, source: 'nidaq' } },
    }))
    await renderApp()
    const before = useTelemetryStore.getState().logs.length
    const tareButton = document.querySelector<HTMLButtonElement>('#force-left .hardware-config-actions button')
    expect(tareButton).toBeTruthy()
    fireEvent.click(tareButton!)
    await waitFor(() => expect(useTelemetryStore.getState().logs.slice(before).some((log) =>
      log.msg.includes('Tare 请求已接受') && log.msg.includes('test fixture'),
    )).toBe(true))
    expect(fetchSpy).not.toHaveBeenCalled()
  })

  it('shows millisecond timestamps and full native diagnostic messages in the log panel', async () => {
    useTelemetryStore.setState({
      logPanelOpen: true,
      logs: [
        {
          id: 9001,
          ts: Date.UTC(2026, 4, 19, 14, 18, 46, 827),
          channel: '[HAL]',
          level: 'INFO',
          msg: 'component=TELEOP event=teleop_status seq=9001 monoMs=42 session_id=test op_id=- sideMap=left->right raw=[X:0.001] reqPulse=[X:9] emitPulse=[X:8] filtered=[X:1.6]',
        },
      ],
    })

    render(<LogPanel />)

    fireEvent.click(screen.getByRole('button', { name: '显示诊断日志' }))
    expect(screen.getByText((text) => text.endsWith('.827'))).toBeInTheDocument()
    expect(screen.getByText(/event=teleop_status/)).toHaveAttribute(
      'title',
      'component=TELEOP event=teleop_status seq=9001 monoMs=42 session_id=test op_id=- sideMap=left->right raw=[X:0.001] reqPulse=[X:9] emitPulse=[X:8] filtered=[X:1.6]',
    )
  })

  it('filters teleop Roll diagnostics from quick log panel presets', async () => {
    useTelemetryStore.setState({
      logPanelOpen: true,
      logs: [
        {
          id: 9001,
          ts: Date.UTC(2026, 4, 19, 14, 18, 46, 827),
          channel: '[HAL]',
          level: 'INFO',
          msg: 'component=TELEOP event=teleop_axis_trace seq=9001 monoMs=42 session_id=test op_id=- source=left target=right axis=Roll rawPose=[Roll:12.5] rawDelta=[Roll:0.5]',
        },
        {
          id: 9002,
          ts: Date.UTC(2026, 4, 19, 14, 18, 47, 827),
          channel: '[HAL]',
          level: 'INFO',
          msg: 'component=TELEOP event=teleop_axis_trace seq=9002 monoMs=43 session_id=test op_id=- source=left target=right axis=X rawPose=[X:0.001] rawDelta=[X:0.001]',
        },
      ],
    })

    render(<LogPanel />)

    fireEvent.click(screen.getByRole('button', { name: '显示诊断日志' }))
    fireEvent.click(screen.getByRole('button', { name: '日志筛选' }))
    expect(screen.getByText(/axis=Roll/)).toBeInTheDocument()
    expect(screen.getByText(/axis=X/)).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Roll' }))

    expect(screen.getByText(/axis=Roll/)).toBeInTheDocument()
    expect(screen.queryByText(/axis=X/)).not.toBeInTheDocument()
  })

  it('toggles teleop hands with one logical connect button', async () => {
    window.history.pushState({}, '', '/settings#teleop-left')
    await renderApp()
    const teleopCard = document.querySelector<HTMLElement>('#teleop-left')
    expect(teleopCard).toBeTruthy()
    const teleopButton = teleopCard!.querySelectorAll<HTMLButtonElement>('.hardware-config-actions button')[1]
    expect(teleopButton).toBeTruthy()
    await waitFor(() => expect(teleopButton).toBeEnabled())

    fireEvent.click(teleopButton!)
    await waitFor(() => expect(useTelemetryStore.getState().config.teleop.leftConnected).toBe(true))

    const disconnectButton = teleopCard!.querySelectorAll<HTMLButtonElement>('.hardware-config-actions button')[1]
    expect(disconnectButton).toBeTruthy()
    await waitFor(() => expect(disconnectButton!).not.toBeDisabled())
    fireEvent.click(disconnectButton!)
    await waitFor(() => expect(useTelemetryStore.getState().config.teleop.leftConnected).toBe(false))
  })

  it('keeps teleop connect pending while background sync waits for telemetry', async () => {
    vi.spyOn(api, 'connectTeleopHand').mockResolvedValue({
      ok: true,
      data: { connected: true, backgroundSync: true },
      ts: Date.now(),
    })
    const disconnectSpy = vi.spyOn(api, 'disconnectTeleopHand')
    window.history.pushState({}, '', '/settings#teleop-left')
    await renderApp()
    act(() => {
      useTelemetryStore.getState().stopMock()
      useTelemetryStore.setState((state) => ({
        telemetryLink: { state: 'live', lastFrameReceivedAt: Date.now() },
        frame: {
          ...state.frame,
          wsOk: true,
          halOk: true,
          teleopHands: state.frame.teleopHands.map((hand) => ({ ...hand, connected: false, lastReadOk: false })),
        },
      }))
    })
    const teleopCard = document.querySelector<HTMLElement>('#teleop-left')
    expect(teleopCard).toBeTruthy()
    const connectButton = teleopCard!.querySelectorAll<HTMLButtonElement>('.hardware-config-actions button')[1]
    expect(connectButton).toBeTruthy()

    fireEvent.click(connectButton!)
    await waitFor(() => expect(useTelemetryStore.getState().config.teleop.leftConnected).toBe(true))

    const pendingButton = teleopCard!.querySelectorAll<HTMLButtonElement>('.hardware-config-actions button')[1]
    expect(pendingButton).toBeTruthy()
    await waitFor(() => expect(pendingButton!).toBeDisabled())
    fireEvent.click(pendingButton!)
    expect(disconnectSpy).not.toHaveBeenCalled()
  })

  it('renders work origin controls and the startup return switch', async () => {
    window.history.pushState({}, '', '/settings#motion-left')
    await renderApp()
    expect(screen.getAllByText('记录工作原点')).toHaveLength(2)
    expect(screen.getAllByText('返回机械参考点')).toHaveLength(2)
    expect(screen.getByText('恢复上个工作原点')).toBeInTheDocument()
    expect(screen.queryByText('设为采集零点')).not.toBeInTheDocument()
    expect(screen.queryByText('清除零点')).not.toBeInTheDocument()
    expect(screen.getAllByText('Roll -5~95° / Pitch ±30° · Yaw ±7°').length).toBeGreaterThan(0)
    expect(screen.getAllByText('Roll -95~5° / Pitch ±30° · Yaw ±7°').length).toBeGreaterThan(0)
    expect(screen.queryByText(/Yaw disabled/)).not.toBeInTheDocument()
    expect(screen.queryByText('Card 0 Yaw disabled')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('tab', { name: '系统连接' }))
    expect(screen.queryByText('开机回工作原点')).not.toBeInTheDocument()
  })

  it('disables restoring the previous work origin when the backup is outside effective limits', async () => {
    window.history.pushState({}, '', '/settings#motion-left')
    vi.spyOn(api, 'fetchMotionOrigin').mockResolvedValue({
      ok: true,
      data: {
        origin: {
          ...defaultConfig.motion.origin,
          previousValid: true,
        },
        previousRestore: {
          available: true,
          restorable: false,
          message: 'left Yaw work origin exceeds soft limit: 300.000 not in [-7.000, 7.000]',
        },
      },
    })
    const restoreSpy = vi.spyOn(api, 'restorePreviousMotionOrigin')

    await renderApp()

    const hardwareLeftCard = document.querySelector<HTMLElement>('#motion-right')
    expect(hardwareLeftCard).toBeTruthy()
    await waitFor(() => expect(within(hardwareLeftCard!).getByText('备份不可恢复')).toBeInTheDocument())
    expect(within(hardwareLeftCard!).getByText(/left Yaw work origin exceeds soft limit/)).toBeInTheDocument()
    const restoreButton = within(hardwareLeftCard!).getByText('恢复上个工作原点').closest('button')
    expect(restoreButton).toBeDisabled()

    fireEvent.click(restoreButton!)

    expect(restoreSpy).not.toHaveBeenCalled()
  }, 10000)

  it('updates the work origin state when the side controls are used', async () => {
    window.history.pushState({}, '', '/settings#motion-left')
    await renderApp()
    const leftCard = document.querySelector<HTMLElement>('#motion-left')
    expect(leftCard).toBeTruthy()

    fireEvent.click(within(leftCard!).getByText('记录工作原点').closest('button')!)
    fireEvent.click((await screen.findByText('确认记录工作原点')).closest('button')!)
    await waitFor(() => expect(within(leftCard!).getByText('已记录')).toBeInTheDocument())
    await waitFor(() => expect(within(leftCard!).getByText(/工作原点位置：左\[/)).toBeInTheDocument())
    await waitFor(() => expect(useTelemetryStore.getState().logs.some((log) => log.msg.includes('工作原点位置：左['))).toBe(true))
  }, 10000)

  it('overwrites a drifted motion origin without a second confirmation and warns', async () => {
    window.history.pushState({}, '', '/settings#motion-left')
    const drift: api.MotionOriginCaptureDrift = {
      requiresConfirmation: true,
      thresholds: { translationUm: 5000, rotationDeg: 1 },
      sides: [
        {
          side: 'right',
          baseline: 'current',
          axes: [
            {
              axis: 'X',
              deltaPulse: 100000,
              deltaUi: 20000,
              absDeltaUi: 20000,
              unit: 'um',
              threshold: 5000,
            },
          ],
        },
      ],
    }
    const nextOrigin = {
      ...defaultConfig.motion.origin,
      rightValid: true,
      rightPulse: [100000, 0, 0, 0, 0, 0],
    }
    const savedConfig = structuredClone(defaultConfig)
    savedConfig.motion = {
      ...savedConfig.motion,
      origin: nextOrigin,
    }
    const captureSpy = vi.spyOn(api, 'captureMotionOrigin')
      .mockResolvedValueOnce({
        ok: true,
        data: {
          origin: nextOrigin,
          config: savedConfig,
          originCaptureDrift: drift,
        },
      })

    await renderApp()
    const leftCard = document.querySelector<HTMLElement>('#motion-left')
    expect(leftCard).toBeTruthy()

    fireEvent.click(within(leftCard!).getByText('记录工作原点').closest('button')!)
    fireEvent.click((await screen.findByText('确认记录工作原点')).closest('button')!)

    await waitFor(() => expect(useTelemetryStore.getState().config.motion.origin.rightPulse[0]).toBe(100000))
    expect(captureSpy).toHaveBeenCalledTimes(1)
    expect(captureSpy).toHaveBeenCalledWith('right')
    expect(screen.queryByText('左臂工作原点漂移过大')).not.toBeInTheDocument()
    await waitFor(() => expect(useTelemetryStore.getState().logs.some((log) =>
      log.level === 'WARNING' && log.msg.includes('左.X 20000 um') && log.msg.includes('恢复上个工作原点'))).toBe(true))
    expect(useTelemetryStore.getState().config.motion.homeReference.rightPulse).toEqual(defaultConfig.motion.homeReference.rightPulse)
  }, 10000)
})
