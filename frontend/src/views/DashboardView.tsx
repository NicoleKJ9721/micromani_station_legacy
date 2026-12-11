/*
 * 阅读导航 01｜入口与界面
 * 职责：组合平台、双臂和硬件状态概览，提供设备与设置导航。
 * 先看：diagnosticState → cameraByKey → forceMagnitude → stateText。
 * 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。
 */
import { Bot, Camera, Cpu, Gamepad2, Hand, MapPinned, Microscope, RadioTower, ShieldCheck, Waves } from 'lucide-react'
import { useState, type ReactNode } from 'react'
import { useNavigate } from 'react-router-dom'
import { CameraPreview } from '../components/CameraPreview'
import { AxisGroupChart, ForceChart } from '../components/Charts'
import { forceChannelLevel, forceChannelLimits, forceFeedbackLive, forceSampleReady, formatForceReadout, isForceVoltage, reportedForceDanger } from '../forceDisplay'
import { MetricPill } from '../components/MetricPill'
import { UiButton, UiSpace, UiTag, UiText } from '../components/ui'
import { armHardwareSpecs, forceChannels, forceSensorModelLabel, hardwareSideForOperatorSide, isPgeaGripper, isPicoTeleop, microscopeCaptureFps } from '../data'
import { numberArrayEqual, useFrameField } from '../stores/frameSelectors'
import { useTelemetryStore } from '../stores/telemetry'
import { teleopHandState, teleopHandValue, teleopPairState, teleopPairValue } from '../teleopStatus'
import type { ConnectionState, DiagnosticItem, TelemetryFrame, TelemetrySample } from '../types'

const semanticAxes = ['X', 'Y', 'Z', 'Roll', 'Pitch', 'Yaw']
/** 计算对应的业务值或展示值。 */
function diagnosticState(diagnostics: DiagnosticItem[], key: string): ConnectionState {
  return diagnostics.find((item) => item.key === key)?.status ?? 'pending'
}
/** 计算对应的业务值或展示值。 */
function forceMagnitude(values: number[]) {
  return Math.sqrt(values.slice(0, 3).reduce((sum, value) => sum + value * value, 0))
}
/** 格式化对应数值用于界面展示。 */
function stateText(state: ConnectionState) {
  if (state === 'ok') return '正常'
  if (state === 'warn') return '注意'
  if (state === 'error') return '故障'
  if (state === 'checking') return '检查中'
  return '待确认'
}
/** 格式化对应数值用于界面展示。 */
function stateTone(state: ConnectionState): 'success' | 'warning' | 'error' | 'processing' | 'muted' {
  if (state === 'ok') return 'success'
  if (state === 'warn') return 'warning'
  if (state === 'error') return 'error'
  if (state === 'checking') return 'processing'
  return 'muted'
}
/** 格式化对应数值用于界面展示。 */
function formatAxisValue(value: number, index: number) {
  return index < 3 ? `${value.toFixed(1)} µm` : `${value.toFixed(2)}°`
}
/** 格式化对应数值用于界面展示。 */
function formatGripperValue(value: number | undefined) {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 ? `${value.toFixed(1)}mm` : '不可用'
}

const axisReadoutGroups = [
  { key: 'translation', label: '平移', start: 0, axes: semanticAxes.slice(0, 3) },
  { key: 'rotation', label: '旋转', start: 3, axes: semanticAxes.slice(3, 6) },
]

const forceReadoutGroups = [
  { key: 'force', label: '力', channels: forceChannels.slice(0, 3), start: 0 },
  { key: 'moment', label: '力矩', channels: forceChannels.slice(3, 6), start: 3 },
]
/** 渲染当前界面单元，并连接所需数据。 */
function HardwareStatusButton({
  label,
  state,
  value,
  detail,
  icon,
  onClick,
}: {
  label: string
  state: ConnectionState
  value: string
  detail: string
  icon: ReactNode
  onClick: () => void
}) {
  return (
    <button className={`hardware-status-button hardware-status-${state}`} type="button" onClick={onClick}>
      <span className="hardware-status-button-head">
        <span>{icon}{label}</span>
        <UiTag>{stateText(state)}</UiTag>
      </span>
      <b>{value}</b>
      <small>{detail}</small>
    </button>
  )
}
/** 渲染当前界面单元，并连接所需数据。 */
function DeviceChip({
  label,
  state,
  value,
  icon,
  onClick,
}: {
  label: string
  state: ConnectionState
  value: string
  icon: ReactNode
  onClick: () => void
}) {
  return (
    <button className={`device-chip device-chip-${state}`} type="button" onClick={onClick}>
      {icon}
      <span>{label}</span>
      <b>{value}</b>
    </button>
  )
}
/** 渲染当前界面单元，并连接所需数据。 */
function GlobalHardwarePanel({ diagnostics }: { diagnostics: DiagnosticItem[] }) {
  const navigate = useNavigate()
  const [showMicroscopeRoi, setShowMicroscopeRoi] = useState(false)
  const config = useTelemetryStore((state) => state.config)
  const halOk = useTelemetryStore((state) => state.frame.halOk)
  const dangerIndex = useTelemetryStore(reportedForceDanger)
  const wsHz = useTelemetryStore((state) => state.frame.resource.wsHz)
  const forceStatus = useTelemetryStore((state) => state.frame.forceStatus)
  const picoTeleop = useTelemetryStore((state) => state.frame.picoTeleop)
  const globalCamera = useTelemetryStore((state) => state.frame.cameras.find((camera) => camera.key === 'global'))
  const microscopeCamera = useTelemetryStore((state) => state.frame.cameras.find((camera) => camera.key === 'microscope'))
  const teleopHands = useTelemetryStore((state) => state.frame.teleopHands)
  const usePico = isPicoTeleop(config)
  const omegaState = teleopPairState({ teleopHands } as TelemetryFrame, diagnostics)
  const picoTeleopState: ConnectionState = !picoTeleop
    ? 'pending'
    : picoTeleop.estopLatched || picoTeleop.forceLatched || Boolean(picoTeleop.error)
      ? 'error'
      : picoTeleop.running && picoTeleop.connected && !picoTeleop.watchdogTripped
        ? 'ok'
        : picoTeleop.running
          ? 'warn'
          : 'pending'
  const teleopOverallState = usePico ? picoTeleopState : omegaState
  const live = useTelemetryStore(forceFeedbackLive)
  const wsLive = useTelemetryStore((state) => state.telemetryLink.state === 'live' && state.frame.wsOk)
  const pico = useTelemetryStore((state) => state.picoConnection)
  const halState: ConnectionState = !wsLive ? 'pending' : halOk ? 'ok' : 'error'
  const requested = useTelemetryStore((state) => state.controlSafety.emergencyRequested)
  const safetyLatched = Boolean(forceStatus?.safety?.latched)
  const safetyKnown = dangerIndex !== null
  const safetyState: ConnectionState = safetyLatched || requested ? 'error' : !safetyKnown ? 'pending' : dangerIndex >= 1 ? 'error' : dangerIndex > 0.7 ? 'warn' : 'ok'
  const safetyText = safetyLatched ? (live ? '安全锁存' : '上次反馈已锁存') : requested ? '已请求急停' : safetyKnown ? dangerIndex.toFixed(2) : '不可用'
  const microscopeEnabled = Boolean(config.cameras.microscopeEnabled)
  const microscopeRoiEnabled = microscopeEnabled && config.cameras.microscopeRoiEnabled !== false
  const microFps = microscopeCaptureFps(config)
  const displayMicroscopeCamera = microscopeCamera ?? (microscopeEnabled
    ? { key: 'microscope' as const, label: '显微相机', fps: 0, timestampSkewMs: 0, frameAgeMs: 0, health: 'pending' as const }
    : undefined)
  /** 描述当前方法的功能边界。 */
  const go = (hash: string) => navigate(`/settings#${hash}`)

  return (
    <section className="hardware-panel global-hardware-panel">
      <div className="hardware-section-title">
        <span><ShieldCheck size={17} />全局硬件状态</span>
        <UiSpace size={6} wrap>
          <MetricPill state={halState} label="HAL" />
          <MetricPill state={globalCamera?.health ?? 'pending'} label="全局相机" />
          {microscopeEnabled && <MetricPill state={displayMicroscopeCamera?.health ?? 'pending'} label={`显微 ${microFps}Hz`} />}
          <MetricPill state={teleopOverallState} label={usePico ? 'PICO-4' : '主手'} />
          <MetricPill state={safetyState} label={`Safety ${safetyText}`} />
          {microscopeRoiEnabled && (
            <UiButton onClick={() => setShowMicroscopeRoi((v) => !v)}>
              <Microscope size={13} />
              {showMicroscopeRoi ? '显微全局' : '显微局部 ROI'}
            </UiButton>
          )}
        </UiSpace>
      </div>
      <div className={`global-hardware-layout ${displayMicroscopeCamera ? 'global-hardware-layout-dual-cam' : ''}`}>
        <div className="global-camera-strip">
          {globalCamera && <CameraPreview camera={globalCamera} compact allowFullscreen onClick={() => go('camera-global')} />}
          {displayMicroscopeCamera && (
            <CameraPreview
              camera={
                showMicroscopeRoi && microscopeRoiEnabled
                  ? { ...displayMicroscopeCamera, label: '显微局部缩放 ROI' }
                  : displayMicroscopeCamera
              }
              streamKey={showMicroscopeRoi && microscopeRoiEnabled ? 'microscope_roi' : 'microscope'}
              streamWidth={showMicroscopeRoi && microscopeRoiEnabled ? 512 : 960}
              resolution={
                showMicroscopeRoi && microscopeRoiEnabled
                  ? `${config.cameras.microscopeRoiSize?.[0] ?? 1024}x${config.cameras.microscopeRoiSize?.[1] ?? 1024} ROI`
                  : `4K→${config.cameras.microscopeSaveSize ?? '1280x720'}`
              }
              compact
              allowFullscreen
              onClick={() => go('camera-microscope')}
            />
          )}
        </div>
        <div className="global-hardware-grid">
          <HardwareStatusButton
            label="HAL 通信"
            state={halState}
            value="HalServer.exe"
            detail={live ? `运动状态 ${wsHz}Hz` : '等待实时硬件反馈'}
            icon={<RadioTower size={15} />}
            onClick={() => go('hal')}
          />
          <HardwareStatusButton
            label="PICO-4 视觉"
            state={pico.state}
            value={pico.message}
            detail="ADB 与 TCP 视频链路配置放到设置页"
            icon={<Camera size={15} />}
            onClick={() => go('teleop')}
          />
          {usePico ? (
            <HardwareStatusButton
              label="PICO-4 遥操作"
              state={picoTeleopState}
              value={
                picoTeleop?.running
                  ? `${picoTeleop.gearName || `档位${picoTeleop.gearIndex + 1}`}${picoTeleop.rotationLocked ? ' · 锁旋' : ''}`
                  : '未连接'
              }
              detail={
                picoTeleop?.running
                  ? `${picoTeleop.source} · L:${picoTeleop.left?.tracked ? '追踪' : '离线'} R:${picoTeleop.right?.tracked ? '追踪' : '离线'}`
                  : `${config.teleop.pico?.source ?? 'xrobotoolkit'} · 双手柄 6-DoF 遥操作`
              }
              icon={<Gamepad2 size={15} />}
              onClick={() => go('teleop-pico')}
            />
          ) : (
            <HardwareStatusButton
              label="双 Omega.7 主手"
              state={omegaState}
              value={teleopPairValue({ teleopHands } as TelemetryFrame)}
              detail="Force Dimension SDK / USB 设备状态"
              icon={<Gamepad2 size={15} />}
              onClick={() => go('teleop-left')}
            />
          )}
          <HardwareStatusButton
            label="安全链路"
            state={safetyState}
            value={safetyKnown && !safetyLatched && !requested ? `danger_index ${safetyText}` : safetyText}
            detail="外部急停、软限位和力觉保护汇总"
            icon={<ShieldCheck size={15} />}
            onClick={() => go('safety')}
          />
        </div>
      </div>
    </section>
  )
}
/** 渲染当前界面单元，并连接所需数据。 */
function ArmHardwarePanel({
  side,
  history,
  diagnostics,
}: {
  side: 'left' | 'right'
  history: TelemetrySample[]
  diagnostics: DiagnosticItem[]
}) {
  const navigate = useNavigate()
  const config = useTelemetryStore((state) => state.config)
  const forceSource = useTelemetryStore((state) => state.frame.forceStatus?.source ?? state.config.force.source)
  const voltage = useTelemetryStore((state) => isForceVoltage(state.config.force, state.frame.forceStatus))
  const live = useTelemetryStore(forceFeedbackLive)
  const safety = useTelemetryStore((state) => state.config.safety)
  const halOk = useTelemetryStore((state) => state.frame.halOk)
  const dangerIndex = useTelemetryStore(reportedForceDanger)
  const requested = useTelemetryStore((state) => state.controlSafety.emergencyRequested)
  const forceStatus = useTelemetryStore((state) => state.frame.forceStatus)
  const gripperStatus = useTelemetryStore((state) => state.frame.gripperStatus)
  const picoTeleop = useTelemetryStore((state) => state.frame.picoTeleop)
  const teleopHands = useTelemetryStore((state) => state.frame.teleopHands)
  const forceLeft = useFrameField((frame) => frame.forceLeft, numberArrayEqual)
  const forceRight = useFrameField((frame) => frame.forceRight, numberArrayEqual)
  const jointPositions = useFrameField((frame) => frame.jointPositions, numberArrayEqual)
  const gripperPositions = useFrameField((frame) => frame.gripperPositions, numberArrayEqual)
  const wristCamera = useTelemetryStore((state) =>
    state.frame.cameras.find((camera) => camera.key === (side === 'left' ? 'wrist_right' : 'wrist_left')),
  )
  const hardwareSide = hardwareSideForOperatorSide(side)
  const isHardwareLeft = hardwareSide === 'left'
  const sideSpec = armHardwareSpecs[hardwareSide]
  const label = isHardwareLeft ? '左机械臂' : '右机械臂'
  const cardNo = `Card ${sideSpec.cardNo}`
  const axisOrder = sideSpec.axisOrder.join(' / ')
  const axisOffset = sideSpec.stateOffset
  const forceValues = isHardwareLeft ? forceLeft : forceRight
  const forceState = diagnosticState(diagnostics, isHardwareLeft ? 'ati-left' : 'ati-right')
  const sideGripperStatus = gripperStatus?.sides?.[hardwareSide]
  const usePgea = isPgeaGripper(config)
  const gripperState: ConnectionState = usePgea && sideGripperStatus
    ? sideGripperStatus.thermalState === 'critical' || sideGripperStatus.ok === false
      ? 'error'
      : sideGripperStatus.thermalState === 'warning' || sideGripperStatus.thermalState === 'derated' || sideGripperStatus.disableLatched
        ? 'warn'
        : sideGripperStatus.ok === true
          ? 'ok'
          : 'pending'
    : diagnosticState(diagnostics, 'gripper')
  const usePico = isPicoTeleop(config)
  const picoHand = picoTeleop ? (side === 'left' ? picoTeleop.left : picoTeleop.right) : undefined
  const teleopState: ConnectionState = usePico
    ? !picoTeleop?.running
      ? 'pending'
      : picoTeleop.estopLatched || picoTeleop.forceLatched
        ? 'error'
        : picoHand?.tracked
          ? 'ok'
          : 'warn'
    : teleopHandState({ teleopHands } as TelemetryFrame, diagnostics, side)
  const motionState: ConnectionState = halOk ? 'ok' : 'error'
  const forceReady = live && forceSampleReady(forceStatus, hardwareSide)
  const forceNorm = forceMagnitude(forceValues)
  const levels = forceValues.map((value, axis) => forceChannelLevel(value, forceChannelLimits(safety, axis)))
  const safetyState: ConnectionState = requested || forceStatus?.safety?.latched ? 'error'
    : !forceReady || voltage ? 'pending'
    : levels.includes('error') || (dangerIndex !== null && dangerIndex >= 1) ? 'error'
    : levels.includes('warn') || (dangerIndex !== null && dangerIndex > 0.7) ? 'warn' : dangerIndex === null || levels.includes('pending') ? 'pending' : 'ok'
  const baseGripperValue = formatGripperValue(gripperPositions[isHardwareLeft ? 0 : 1])
  const motorTemp = sideGripperStatus?.motorTempC
  const gripperValue = typeof motorTemp === 'number' && Number.isFinite(motorTemp)
    ? `${baseGripperValue} · ${motorTemp.toFixed(0)}°C`
    : baseGripperValue
  const forceModel = forceSensorModelLabel(forceSource)
  const forceUnit = voltage ? 'V' : 'mN'
 /** 描述当前方法的功能边界。 */
 const go = (hash: string) => navigate(`/settings#${hash}`)

  return (
    <section className="hardware-panel arm-hardware-panel">
      <div className="hardware-section-title">
        <span><Bot size={17} />{label}</span>
        <UiSpace size={6} wrap>
          <UiTag tone={stateTone(motionState)}>运动控制卡 {cardNo}</UiTag>
          {/* 型号用中性色，力传感器状态由圆点和单独的状态标签表达。 */}
          <UiTag className="metric-pill" tone="muted"><span className={`status-dot status-dot-${forceState}`} />{forceModel}</UiTag>
          {forceState !== 'ok' && <UiTag tone={stateTone(forceState)}>{stateText(forceState)}</UiTag>}
          <MetricPill state={safetyState} label="安全" />
        </UiSpace>
      </div>

      <div className="device-chip-row">
        <DeviceChip label="运动控制卡" state={motionState} value={cardNo} icon={<Cpu size={14} />} onClick={() => go(side === 'left' ? 'motion-left' : 'motion-right')} />
        <DeviceChip label="物理轴号" state={motionState} value={axisOrder} icon={<MapPinned size={14} />} onClick={() => go(side === 'left' ? 'motion-left' : 'motion-right')} />
        <DeviceChip label={forceModel} state={forceState} value={forceUnit} icon={<Waves size={14} />} onClick={() => go(side === 'left' ? 'force-left' : 'force-right')} />
        <DeviceChip label={usePgea ? 'PGEA 夹爪' : '夹爪'} state={gripperState} value={gripperValue} icon={<Hand size={14} />} onClick={() => go(side === 'left' ? 'gripper-left' : 'gripper-right')} />
        <DeviceChip
          label={usePico ? 'PICO-4 手柄' : '主手'}
          state={teleopState}
          value={
            usePico
              ? !picoTeleop?.running
                ? '未连接'
                : picoHand?.tracked
                  ? picoHand.clutch
                    ? '离合按住'
                    : '追踪就绪'
                  : '未追踪'
              : teleopHandValue({ teleopHands } as TelemetryFrame, side)
          }
          icon={<Gamepad2 size={14} />}
          onClick={() => go(usePico ? 'teleop-pico' : side === 'left' ? 'teleop-left' : 'teleop-right')}
        />
      </div>

      <div className="arm-hardware-layout">
        <div className="arm-camera-block">
          {wristCamera && <CameraPreview camera={wristCamera} compact onClick={() => go(side === 'left' ? 'camera-left' : 'camera-right')} />}
        </div>
        <div className="arm-axis-monitor">
          <div className="axis-readout-compact">
            {axisReadoutGroups.map((group) => (
              <div className="axis-readout-row" key={group.key}>
                <small>{group.label}</small>
                {group.axes.map((axis, groupIndex) => {
                  const axisIndex = group.start + groupIndex
                  return (
                    <span key={axis}>
                      <b>{axis}</b>
                      <em>{formatAxisValue(jointPositions[axisOffset + axisIndex], axisIndex)}</em>
                    </span>
                  )
                })}
              </div>
            ))}
          </div>
          <div className="axis-chart-pair">
            <button className="axis-chart-card" type="button" onClick={() => go(side === 'left' ? 'motion-left' : 'motion-right')}>
              <UiText strong>平移轴位置 · µm</UiText>
              <AxisGroupChart history={history} side={hardwareSide} group="translation" />
            </button>
            <button className="axis-chart-card" type="button" onClick={() => go(side === 'left' ? 'motion-left' : 'motion-right')}>
              <UiText strong>旋转轴角度 · °</UiText>
              <AxisGroupChart history={history} side={hardwareSide} group="rotation" />
            </button>
          </div>
        </div>
      </div>

      <div className="arm-force-layout">
        <button className="force-chart-card" type="button" onClick={() => go(side === 'left' ? 'force-left' : 'force-right')}>
          <UiText strong>{forceModel} {voltage ? '未标定电压' : '六维力觉'}</UiText>
          <ForceChart history={history} side={hardwareSide} height={116} voltage={voltage} />
        </button>
        <div className="force-summary-card">
          <b>{!forceReady ? '力觉反馈不可用' : voltage ? '未标定 · V' : `|F| ${(forceNorm * 1000).toFixed(0)} mN`}</b>
          <div className="force-readout-compact force-readout-grouped">
            {forceReadoutGroups.map((group) => (
              <div className="force-readout-column" key={group.key}>
                <small>{voltage ? '电压 · V' : `${group.label} · ${group.start === 0 ? 'mN' : 'mN·m'}`}</small>
                {group.channels.map((channel, groupIndex) => {
                  const channelIndex = group.start + groupIndex
                  return (
                    <span key={channel}>
                      <b>{channel}</b>
                      <em>{forceReady ? formatForceReadout(forceValues[channelIndex], channelIndex, voltage) : '—'}</em>
                    </span>
                  )
                })}
              </div>
            ))}
          </div>
          <UiTag tone={stateTone(forceState)}>{stateText(forceState)}</UiTag>
        </div>
      </div>
    </section>
  )
}
/** 渲染当前界面单元，并连接所需数据。 */
export function DashboardView() {
  const history = useTelemetryStore((state) => state.history)
  const diagnostics = useTelemetryStore((state) => state.diagnostics)

  return (
    <div className="view-stack hardware-dashboard-page">
      <GlobalHardwarePanel diagnostics={diagnostics} />
      <section className="arm-hardware-grid">
        <ArmHardwarePanel side="right" history={history} diagnostics={diagnostics} />
        <ArmHardwarePanel side="left" history={history} diagnostics={diagnostics} />
      </section>
    </div>
  )
}
