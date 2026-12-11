import type { Participation } from '../types'
/*
 * 阅读导航 02｜前端契约与状态
 * 职责：Zustand 全局状态中枢；处理配置保存队列、WebSocket、遥测节流、手动控制与录制状态。
 * 先看：useTelemetryStore → queueConfigSave。
 * 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。
 */
import { create } from 'zustand'
import { forceSampleReady, isForceVoltage } from '../forceDisplay'
import {
  installControlSessionProvider,
  acknowledgeSafety as acknowledgeSafetyApi,
  autoConfigurePicoNetwork as autoConfigurePicoNetworkApi,
  applyParameterSnapshotApi,
  createParameterSnapshot as createParameterSnapshotApi,
  createSession as createRecordSessionApi,
  deleteParameterSnapshotApi,
  discardEpisode as discardRecordEpisodeApi,
  disableMotionSide,
  emergencyStop as emergencyStopApi,
  enableMotionSide,
  fetchConfig,
  fetchHardwareStatus,
  fetchParameterSnapshots,
  fetchRecordStatus,
  finishSession as finishRecordSessionApi,
  gripperCommand as gripperCommandApi,
  installControlCommandGuard,
  installForceSelfCheckGuard,
  manualAxisMove as manualAxisMoveApi,
  mockMode,
  returnMotionOriginSide as returnMotionOriginSideApi,
  saveEpisode as saveRecordEpisodeApi,
  sendSettingsLogCommand,
  setSpeedMode as setRecordSpeedModeApi,
  startAutoExecution,
  skipReset as skipRecordResetApi,
  stopAutoExecution,
  tareForceSensors as tareForceSensorsApi,
  toggleClutch as toggleClutchApi,
  putConfig,
  type PicoNetworkInfo,
  type RecordEpisodeSaveApi,
  type RecordStatusApi,
  wsUrl,
} from '../api/index'
import { defaultConfig, defaultDiagnostics, logChannels, operatorSideForHardwareSide, operatorSideLabel } from '../data'
import { telemetryStaleAfterMs } from '../hardwareStatus'
import { manualAxisStepLimitFromPulse } from '../manualMotionLimits'
import { manualMaxVelocity } from '../manualSpeed'
import { motionSideReturnOriginReady } from '../motionReturnReady'
import { initialGripperCommandProgress, type GripperCommandProgress } from '../gripperDisplay'
import {
  createMotionCommandController,
  initialMotionCommand,
  motionDeviceState,
  motionEnableOutcome,
  type MotionCommands,
} from './motionCommands'
import { isWireRecord, parseLogEntry, parseTelemetryFrame, wireFrameIsLatched } from './telemetryIngress'
import { canAcknowledgeControlSafety, controlSafetyBlockReason, forceSelfCheckBlockReason, initialControlSafety, type ControlSafetyState } from '../utils/controlSafety'
import { createControlLeaseSession, initialControlLease, type ControlLeaseState } from './controlLease'
import type {
  AppConfig,
  ConnectionState,
  DiagnosticItem,
  EpisodeRecord,
  LogEntry,
  LogLevel,
  ManualControlAction,
  ManualControlAxis,
  ManualControlSide,
  ManualControlState,
  ManualGripperCommand,
  ManualSpeedMode,
  MotionCardSnapshotConfig,
  ParameterSnapshot,
  ParameterSnapshotScope,
  ProcessStatus,
  QualityReport,
  RecordQualityReport,
  RecordSessionState,
  TelemetryFrame,
  TelemetryLinkStatus,
  TelemetrySample,
} from '../types'

const maxLogEntries = 5000
export const uiFrameIntervalMs = 66
// 页面不可见时降低 UI 提交频率，避免后台标签页持续整树重渲染。
export const uiFrameIntervalHiddenMs = 400
export const chartHistoryIntervalMs = 100
export const mockTelemetryIntervalMs = 33
// Keep mock history short enough for smooth chart rendering during long demos.
const maxHistorySamples = 120
const parameterSnapshotStorageKey = 'appstation.parameterSnapshots.v1'
const emergencyIntentStorageKey = 'appstation.emergencyRequested.v1'

function persistEmergencyIntent(requested: boolean) {
  if (mockMode) return
  try {
    if (requested) window.sessionStorage.setItem(emergencyIntentStorageKey, '1')
    else window.sessionStorage.removeItem(emergencyIntentStorageKey)
  } catch {
    // 存储不可用不能阻断急停发送；当前页面的内存门闩仍保持生效。
  }
}

// 急停后各侧“首次随动使能只使能不动作”的标记；随会话保存，刷新页面后仍要求先单独完成一次使能。
const enableOnlyAfterEmergencyStorageKey = 'appstation.motionEnableOnlyAfterEmergency.v1'

function readEnableOnlyAfterEmergency(): Record<ManualControlSide, boolean> {
  const flags = { left: false, right: false }
  if (mockMode) return flags
  try {
    const stored: unknown = JSON.parse(window.sessionStorage.getItem(enableOnlyAfterEmergencyStorageKey) ?? 'null')
    if (stored && typeof stored === 'object') {
      flags.left = (stored as Record<string, unknown>).left === true
      flags.right = (stored as Record<string, unknown>).right === true
    }
  } catch {
    // 存储不可用或内容损坏时只保留内存标记；急停意图本身另有持久化。
  }
  return flags
}

function persistEnableOnlyAfterEmergency(flags: Record<ManualControlSide, boolean>) {
  if (mockMode) return
  try {
    if (flags.left || flags.right) window.sessionStorage.setItem(enableOnlyAfterEmergencyStorageKey, JSON.stringify(flags))
    else window.sessionStorage.removeItem(enableOnlyAfterEmergencyStorageKey)
  } catch {
    // 存储不可用不影响当前页面内的标记。
  }
}

function initialSessionControlSafety(): ControlSafetyState {
  const safety = initialControlSafety()
  if (mockMode) return safety
  try {
    safety.emergencyRequested = window.sessionStorage.getItem(emergencyIntentStorageKey) === '1'
  } catch {
    // 沙箱或隐私模式可能禁止持久化，继续使用内存门闩。
  }
  return safety
}
const cameraLabels = {
  global: '全局相机',
  wrist_left: '左腕相机',
  wrist_right: '右腕相机',
  microscope: '显微相机',
} as const
type RecordResetSide = ManualControlState['selectedSide']
const defaultRecordResetRequiredSides: RecordResetSide[] = ['left']
function normalizedRecordResetSides(value: unknown, fallback: RecordResetSide[]): RecordResetSide[] {
  if (!Array.isArray(value)) return fallback.slice()
  const sides = value.filter((side): side is RecordResetSide => side === 'left' || side === 'right')
  return sides.length > 0 ? Array.from(new Set(sides)) : fallback.slice()
}
function returnedRecordResetState(session: RecordSessionState, side: RecordResetSide) {
  const required = session.participation ? session.participation.arms.map((side) => side === 'left' ? 'right' : 'left') : normalizedRecordResetSides(session.resetRequiredSides, defaultRecordResetRequiredSides)
  const returned = normalizedRecordResetSides(session.resetReturnedSides, [])
  if (!returned.includes(side)) returned.push(side)
  return {
    resetReturnedSides: returned,
    resetReady: required.every((requiredSide) => returned.includes(requiredSide)),
  }
}
// 配置请求共用保存队列；追踪录制启动时，应同时检查它是否等待最近一次配置落盘。
let configSaveQueue: Promise<{ active: AppConfig; draft: AppConfig }> | undefined
type ConfigEdit = (config: AppConfig) => AppConfig
const pendingConfigEdits = new Set<ConfigEdit>()
let rejectedEditsUndo: ConfigEdit | undefined

// 仍显示为被拒值的字段换回拒绝前的生效值；之后又改过或已被后端刷新的字段保持当前值。
function restoreRejectedValue(rejected: unknown, confirmed: unknown, current: unknown): unknown {
  const record = (value: unknown): value is Record<string, unknown> =>
    value !== null && typeof value === 'object' && !Array.isArray(value)
  if (record(rejected) && record(confirmed) && record(current)) {
    const result = { ...current }
    for (const key of Object.keys(rejected)) result[key] = restoreRejectedValue(rejected[key], confirmed[key], current[key])
    return result
  }
  return JSON.stringify(current) === JSON.stringify(rejected) ? confirmed : current
}
const manualAxisOrder: ManualControlAxis[] = ['X', 'Y', 'Z', 'Roll', 'Pitch', 'Yaw']
const manualAxisKeys = ['x', 'y', 'z', 'roll', 'pitch', 'yaw'] as const
const manualAxisDirectionSign = {
  left: [1, 1, 1, 1, 1, 1],
  right: [1, 1, 1, 1, 1, 1],
} as const
/** Key used to lock one manual jog button until the estimated HAL move settles. */
function manualAxisBusyKey(side: ManualControlState['selectedSide'], axis: ManualControlAxis) {
  return `${side}-${axis}`
}

/** 排队中的写入可取前一项生效的配置。队列清空后，下一次操作使用当时的草稿。 */
export function queueSettingsWrite(
  write: (active: AppConfig, draft: AppConfig) => Promise<AppConfig | undefined>,
  rejectedDraft?: ConfigEdit,
) {
  const current = useTelemetryStore.getState().config
  // 队列已排空时，被后端明确拒绝的值仍留在草稿里；单项编辑以拒绝前的生效值为基准，避免连带失败。
  const base = rejectedEditsUndo ? rejectedEditsUndo(current) : current
  const previous = configSaveQueue ?? Promise.resolve({ active: base, draft: current })
  const next = previous.then(({ active, draft }) => write(active, draft))
  // 后续单项编辑从生效值开始。显式应用或录制前保存仍可重试刚才的草稿。
  const tail = next.then(
    (saved) => {
      if (!saved) return previous
      rejectedEditsUndo = undefined
      return { active: saved, draft: saved }
    },
    () => previous.then(({ active }) => ({ active, draft: rejectedDraft ? rejectedDraft(active) : active })),
  )
  configSaveQueue = tail
  const clear = () => {
    if (configSaveQueue === tail) configSaveQueue = undefined
  }
  void tail.then(clear)
  return next
}

function withPendingConfigEdits(config: AppConfig) {
  for (const edit of pendingConfigEdits) config = edit(config)
  return config
}

function publishSavedConfig(active: AppConfig) {
  const visible = withPendingConfigEdits(active)
  const draft = useTelemetryStore.getState().config
  // 相同内容的保存应答无须替换草稿，否则会清掉设置页对本次应用的提示。
  if (JSON.stringify(visible) === JSON.stringify(draft)) return pendingConfigEdits.size === 0 ? draft : active
  useTelemetryStore.setState({ config: visible })
  return active
}

function queueConfigSave(edit: ConfigEdit, optimistic: boolean, confirmMappingSide?: 'left' | 'right') {
  const write = queueSettingsWrite(async (previous) => {
    const candidate = edit(previous)
    let active: AppConfig
    try {
      active = normalizeConfig(confirmMappingSide ? await putConfig(candidate, confirmMappingSide) : await putConfig(candidate))
    } catch (error) {
      // 后端明确拒绝（校验失败或 HAL 拒绝）时记住拒绝前的生效值；写锁冲突、租约或网络等暂时失败仍随下次保存重试。
      const { status, code } = error as { status?: number; code?: string }
      if (optimistic && (status === 400 || status === 422 || code === 'HAL_REJECTED')) {
        const earlier = rejectedEditsUndo
        rejectedEditsUndo = (config) => restoreRejectedValue(candidate, previous, earlier ? earlier(config) : config) as AppConfig
      }
      throw error
    } finally {
      pendingConfigEdits.delete(edit)
    }
    useTelemetryStore.setState({ configSaveError: null })
    return publishSavedConfig(active)
  }, optimistic ? edit : undefined)
  if (optimistic) {
    pendingConfigEdits.add(edit)
    useTelemetryStore.setState((state) => ({ config: edit(state.config) }))
  }
  return write
}
/** Convert UI units to pulse units for per-axis jog safety limits. */
function manualAxisPulsePerUiUnit(
  config: AppConfig,
  side: ManualControlState['selectedSide'],
  axisIndex: number,
) {
  const kinematics = config.motion.kinematics
  const signed = side === 'left' ? kinematics.leftSignedPulsePerUnit : kinematics.rightSignedPulsePerUnit
  const unsigned = side === 'left' ? kinematics.leftPulsePerUnit : kinematics.rightPulsePerUnit
  const pulsePerUnit = Math.abs(Number(signed?.[axisIndex] ?? unsigned?.[axisIndex] ?? 0))
  if (!Number.isFinite(pulsePerUnit) || pulsePerUnit <= 0) return 0
  return axisIndex < 3 ? pulsePerUnit / 1000 : pulsePerUnit
}
/** Clamp frontend jog steps to the same pulse-derived limits as the backend. */
function manualAxisStepLimit(
  config: AppConfig,
  side: ManualControlState['selectedSide'],
  axis: ManualControlAxis,
  speedMode: ManualSpeedMode,
) {
  const axisIndex = manualAxisOrder.indexOf(axis)
  if (axisIndex < 0) return Number.POSITIVE_INFINITY
  const pulsePerUiUnit = manualAxisPulsePerUiUnit(config, side, axisIndex)
  return manualAxisStepLimitFromPulse(pulsePerUiUnit, axisIndex >= 3, speedMode)
}
/** 计算对应的业务值或展示值。 */
function clampManualAxisStep(
  config: AppConfig,
  side: ManualControlState['selectedSide'],
  axis: ManualControlAxis,
  step: number,
  speedMode: ManualSpeedMode,
) {
  return Math.min(Math.max(0, step), manualAxisStepLimit(config, side, axis, speedMode))
}

/** Apply side-specific sign conventions before sending a manual jog command. */
function manualAxisEffectiveDirection(
  side: ManualControlState['selectedSide'],
  axisIndex: number,
  direction: number,
) {
  const sign = manualAxisDirectionSign[side][axisIndex] ?? 1
  return direction * sign >= 0 ? 1 : -1
}
/** 计算或执行手动控制的对应逻辑。 */
function manualAxisLockMs(
  config: AppConfig,
  side: ManualControlState['selectedSide'],
  axis: ManualControlAxis,
  step: number,
  speedMode: ManualSpeedMode,
) {
  // 前端先按运动参数估算轴占用时间，避免用户连点时堆积多条点动命令。
  const axisIndex = manualAxisOrder.indexOf(axis)
  const profile = side === 'left' ? config.motion.leftProfile : config.motion.rightProfile
  const group = axisIndex < 3 ? profile.translation : profile.rotation
  const velocityCap = axisIndex < 3 ? 20000 : 30
  const maxVelocity = manualMaxVelocity(group.maxSpeed, velocityCap, speedMode)
  const accTimeMs = Math.min(Math.max(group.accTimeSec, 0.001), 5) * 500
  const decTimeMs = Math.min(Math.max(group.decTimeSec, 0.001), 5) * 500
  const travelMs = (Math.abs(step) / maxVelocity) * 1000
  return Math.min(Math.max(travelMs + accTimeMs + decTimeMs + 400, 500), 30000)
}

const initialManualState: ManualControlState = {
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
}

const initialRecordSession: RecordSessionState = {
  startError: null,
  datasetName: 'micro_assembly_v1',
  task: 'Assemble ICF target component',
  targetEpisodes: 50,
  episodeTimeS: 30,
  resetTimeS: 10,
  currentEpisode: 0,
  savedEpisodes: 0,
  sessionSavedEpisodes: 0,
  episodeHistory: [],
  latestQualityReport: null,
  phase: 'idle',
  phaseStartedAt: null,
  recorderFps: 0,
  recorderFrameCount: 0,
  recorderLateFrames: 0,
  recorderElapsedS: 0,
  recorderTotalS: -1,
  resetPending: false,
  resetRequiredSides: defaultRecordResetRequiredSides,
  resetReturnedSides: [],
  resetReady: false,
  returnOriginInFlight: false,
  forceTareActive: false,
  speedMode: 'fine',
}
/** 读取对应的本地状态或存储数据。 */
function cloneConfig<T>(value: T): T {
  return structuredClone(value)
}
/** 描述当前方法的功能边界。 */
function isParameterSnapshotScope(value: unknown): value is ParameterSnapshotScope {
  return value === 'all' || value === 'motion-left' || value === 'motion-right'
}
/** 构建当前流程需要的数据结构。 */
function makeMotionCardSnapshotConfig(config: AppConfig, scope: Exclude<ParameterSnapshotScope, 'all'>): MotionCardSnapshotConfig {
  const side = scope === 'motion-left' ? 'left' : 'right'
  const fallbackRotationWorkLimits = {
    roll: { min: -100, max: 100 },
    pitch: { min: -100, max: 100 },
    yaw: { min: -7, max: 7 },
  }
  return {
    cardNo: side === 'left' ? config.motion.leftCardNo : config.motion.rightCardNo,
    motionThreadHz: config.motion.motionThreadHz,
    yawSoftLimitDeg: config.motion.yawSoftLimitDeg,
    positionSource: config.motion.positionSource,
    profile: cloneConfig(side === 'left' ? config.motion.leftProfile : config.motion.rightProfile),
    softLimits: cloneConfig(side === 'left' ? config.motion.leftSoftLimits : config.motion.rightSoftLimits),
    rotationWorkLimitEnabled: Boolean(config.motion.rotationWorkLimits?.enabled),
    rotationWorkLimits: cloneConfig(config.motion.rotationWorkLimits?.[side] ?? fallbackRotationWorkLimits),
  }
}

/** 应用对应配置或状态。 */
function applyMotionCardSnapshotConfig(config: AppConfig, scope: Exclude<ParameterSnapshotScope, 'all'>, snapshot: MotionCardSnapshotConfig): AppConfig {
  if (scope === 'motion-left') {
    return {
      ...config,
      motion: {
        ...config.motion,
        leftCardNo: snapshot.cardNo,
        motionThreadHz: snapshot.motionThreadHz,
        yawSoftLimitDeg: snapshot.yawSoftLimitDeg,
        positionSource: snapshot.positionSource,
        leftProfile: cloneConfig(snapshot.profile),
        leftSoftLimits: cloneConfig(snapshot.softLimits),
        rotationWorkLimits: {
          ...config.motion.rotationWorkLimits,
          enabled: snapshot.rotationWorkLimitEnabled ?? config.motion.rotationWorkLimits.enabled,
          left: cloneConfig(snapshot.rotationWorkLimits ?? config.motion.rotationWorkLimits.left),
        },
      },
    }
  }
  return {
    ...config,
    motion: {
      ...config.motion,
      rightCardNo: snapshot.cardNo,
      motionThreadHz: snapshot.motionThreadHz,
      yawSoftLimitDeg: snapshot.yawSoftLimitDeg,
      positionSource: snapshot.positionSource,
      rightProfile: cloneConfig(snapshot.profile),
      rightSoftLimits: cloneConfig(snapshot.softLimits),
      rotationWorkLimits: {
        ...config.motion.rotationWorkLimits,
        enabled: snapshot.rotationWorkLimitEnabled ?? config.motion.rotationWorkLimits.enabled,
        right: cloneConfig(snapshot.rotationWorkLimits ?? config.motion.rotationWorkLimits.right),
      },
    },
  }
}

/** 描述当前方法的功能边界。 */
function parameterSnapshotScopeLabel(scope: ParameterSnapshotScope) {
  if (scope === 'all') return '全局硬件'
  return `${operatorSideLabel(operatorSideForHardwareSide(scope === 'motion-left' ? 'left' : 'right'))}运动控制卡`
}

/** 读取对应的本地状态或存储数据。 */
function readParameterSnapshots(): ParameterSnapshot[] {
  try {
    if (typeof window === 'undefined') return []
    const raw = window.localStorage.getItem(parameterSnapshotStorageKey)
    if (!raw) return []
    const parsed = JSON.parse(raw)
    if (!Array.isArray(parsed)) return []
    return parsed.filter((item): item is ParameterSnapshot =>
      typeof item?.id === 'string'
      && typeof item.name === 'string'
      && typeof item.createdAt === 'number'
      && isParameterSnapshotScope(item.scope)
      && typeof item.config === 'object'
      && item.config !== null,
    )
  } catch {
    return []
  }
}
/** 读取对应的本地状态或存储数据。 */
function persistParameterSnapshots(snapshots: ParameterSnapshot[]) {
  try {
    if (typeof window === 'undefined') return
    window.localStorage.setItem(parameterSnapshotStorageKey, JSON.stringify(snapshots))
  } catch {
    // 说明当前代码块的功能用途。
  }
}

interface TelemetryStore {
  tick: number
  frame: TelemetryFrame
  history: TelemetrySample[]
  logs: LogEntry[]
  diagnostics: DiagnosticItem[]
  config: AppConfig
  picoConnection: { state: ConnectionState; message: string; checkedAt: number | null }
  picoNetworkInfo: PicoNetworkInfo | null
  recording: boolean
  autoRunning: boolean
  clutchActive: boolean
  episodeCount: number
  frameCount: number
  logPanelOpen: boolean
  dangerOverride: number | null
  /** 最近一次单项设置自动保存失败的原因；下次保存成功后清除。 */
  configSaveError: string | null
  controlSafety: ControlSafetyState
  controlLease: ControlLeaseState
  observerMode: boolean
  setObserverMode: (observe: boolean) => void
  qualityReport: QualityReport | null
  recordSession: RecordSessionState
  manualControl: ManualControlState
  motionCommand: MotionCommands
  setMotionEnabled: (side: ManualControlState['selectedSide'], enabled: boolean) => void
  /** 点动 / 连接主手前随动使能；返回 null 表示本侧已获遥测确认全部使能，否则为未完成原因。 */
  ensureMotionEnabled: (side: ManualControlState['selectedSide']) => Promise<string | null>
  /** 急停后该侧下一次随动使能只完成使能、不连带动作；该侧在急停解除后确认已使能即清除。 */
  motionEnableOnlyAfterEmergency: Record<ManualControlSide, boolean>
  gripperCommand: Record<ManualControlState['selectedSide'], GripperCommandProgress>
  parameterSnapshots: ParameterSnapshot[]
  mockTimer: number | null
  backendWs: WebSocket | null
  backendReconnectTimer: number | null
  backendReconnectAttempts: number
  telemetryLink: TelemetryLinkStatus
  startMock: () => void
  stopMock: () => void
  startBackend: () => void
  stopBackend: () => void
  setLogPanelOpen: (open: boolean) => void
  startRecording: () => void
  pauseRecording: () => void
  saveEpisode: () => void
  discardEpisode: () => void
  setRecordDatasetName: (name: string) => void
  setRecordTask: (task: string) => void
  setRecordParticipation: (value: Participation) => void
  setRecordTargetEpisodes: (n: number) => void
  setRecordEpisodeTimes: (episodeS: number, resetS: number) => void
  startRecordSession: (datasetName: string, task: string) => void
  saveRecordEpisode: () => void
  discardRecordEpisode: () => void
  acceptRecordQualityReport: () => void
  rejectRecordQualityReport: () => void
  finishRecordSession: () => void
  skipRecordReset: () => void
  tareRecordForceSensors: () => void
  toggleRecordClutch: () => void
  setRecordSpeedMode: (mode: ManualSpeedMode) => void
  homeRecordArms: () => void
  returnRecordMotionOrigin: (side: ManualControlState['selectedSide']) => Promise<void>
  triggerEmergencyStop: () => void
  clearRecordSession: () => void
  setClutchActive: (active: boolean) => void
  setAutoRunning: (running: boolean) => void
  setDangerOverride: (danger: number | null) => void
  acknowledgeSafety: () => void
  injectLog: (level: LogLevel, msg: string, channel?: LogEntry['channel']) => void
  sendBackendCommandLog: (level: LogLevel, msg: string, channel?: LogEntry['channel']) => void
  refreshHardwareStatus: () => Promise<void>
  runDiagnostics: () => Promise<void>
  setPicoConnectionStatus: (state: ConnectionState, message: string) => void
  autoConfigurePicoNetwork: (picoIp?: string) => Promise<PicoNetworkInfo>
  updateConfig: (patch: Partial<AppConfig>, confirmMappingSide?: 'left' | 'right') => void
  saveForceAxisSigns: (side: 'left' | 'right', signs: number[]) => Promise<void>
  saveParameterSnapshot: (scope: ParameterSnapshotScope, name: string) => void
  applyParameterSnapshot: (id: string) => void
  deleteParameterSnapshot: (id: string) => void
  selectManualAxis: (side: ManualControlState['selectedSide'], axis: ManualControlAxis) => void
  setManualAxisStep: (unit: 'um' | '°', value: number) => void
  setManualSpeedMode: (mode: ManualSpeedMode) => void
  issueManualAxisMove: (side: ManualControlState['selectedSide'], axis: ManualControlAxis, direction: -1 | 1) => void
  issueManualGripperMove: (
    side: ManualControlState['selectedSide'],
    command: ManualGripperCommand,
    targetMm?: number,
    options?: { forcePct?: number; speedPct?: number; fullCalibration?: boolean },
  ) => void
  startManualRecording: () => void
  stopManualRecording: () => void
  saveManualMemory: (name?: string) => void
  replayManualMemory: (id: number) => void
  pauseManualReplay: () => void
  deleteManualMemory: (id: number) => void
  closeQualityReport: () => void
}

const emptyFrame: TelemetryFrame = {
  timestamp: Date.now(),
  elapsedSec: 0,
  jointPositions: Array.from({ length: 12 }, () => 0),
  gripperPositions: [-1, -1],
  motionEnabled: { left: null, right: null },
  motionAxisEnabled: { left: Array.from({ length: 6 }, () => null), right: Array.from({ length: 6 }, () => null) },
  motionAxisEnabledConfirmed: { left: Array.from({ length: 6 }, () => false), right: Array.from({ length: 6 }, () => false) },
  forceLeft: [0, 0, 0, 0, 0, 0],
  forceRight: [0, 0, 0, 0, 0, 0],
  forceStatus: {
    source: defaultConfig.force.source,
    sides: {
      left: { connected: false, healthy: false },
      right: { connected: false, healthy: false },
    },
    safety: { latched: false, reason: '', canAcknowledge: false },
    compliance: { enabled: false },
  },
  dangerIndex: 0,
  recording: false,
  episodeCount: 0,
  frameCount: 0,
  halOk: true,
  wsOk: true,
  cameras: [
    { key: 'global', label: cameraLabels.global, fps: 0, timestampSkewMs: 0, frameAgeMs: 9999, health: 'pending' },
    { key: 'wrist_left', label: cameraLabels.wrist_left, fps: 0, timestampSkewMs: 0, frameAgeMs: 9999, health: 'pending' },
    { key: 'wrist_right', label: cameraLabels.wrist_right, fps: 0, timestampSkewMs: 0, frameAgeMs: 9999, health: 'pending' },
  ],
  queueDepth: { left: 20, right: 18 },
  resource: { uiFps: 60, wsHz: 30, cpuPct: 18, memMb: 386 },
  processStatus: [],
  teleopHands: [
    {
      side: 'left',
      connected: false,
      calibrated: false,
      openId: 0,
      deviceId: -1,
      serial: '',
      systemName: '',
      leftHanded: null,
      pose: [0, 0, 0, 0, 0, 0],
      clutchPressed: false,
      gripperPressed: false,
      gripperGapMm: null,
      lastReadOk: false,
      message: '',
    },
    {
      side: 'right',
      connected: false,
      calibrated: false,
      openId: 1,
      deviceId: -1,
      serial: '',
      systemName: '',
      leftHanded: null,
      pose: [0, 0, 0, 0, 0, 0],
      clutchPressed: false,
      gripperPressed: false,
      gripperGapMm: null,
      lastReadOk: false,
      message: '',
    },
  ],
}
/** Build deterministic process rows for mock telemetry mode. */
function nextProcessStatus(t: number, autoRunning: boolean): ProcessStatus[] {
  return [
    {
      name: 'hal',
      label: 'HalServer.exe',
      status: 'running',
      pid: 4128,
      cpuPct: 2.5 + Math.sin(t * 0.6) * 0.8,
      memMb: 48,
      autoRestart: true,
    },
    {
      name: 'backend',
      label: 'FastAPI Backend',
      status: 'running',
      pid: 5204,
      cpuPct: 12 + Math.sin(t * 0.8) * 4,
      memMb: 420 + Math.sin(t * 0.3) * 18,
      autoRestart: true,
    },
    {
      name: 'policy',
      label: 'PolicyServer',
      status: autoRunning ? 'running' : 'not_running',
      pid: autoRunning ? 6810 : undefined,
      cpuPct: autoRunning ? 44 + Math.sin(t) * 10 : 0,
      memMb: autoRunning ? 1650 : 0,
      vramGb: autoRunning ? 5.2 + Math.sin(t * 0.4) * 0.3 : undefined,
    },
    {
      name: 'recorder',
      label: 'DataRecorder',
      status: 'running',
      pid: 5222,
      cpuPct: 8 + Math.cos(t * 0.5) * 2,
      memMb: 310,
    },
    {
      name: 'wsl',
      label: 'WSL2 Bridge',
      status: autoRunning ? 'running' : 'degraded',
      pid: autoRunning ? 6932 : undefined,
      cpuPct: autoRunning ? 16 : 0,
      memMb: autoRunning ? 940 : 0,
    },
  ]
}
/** Synthesize one mock telemetry frame that exercises dashboard edge states. */
function buildFrame(state: TelemetryStore): TelemetryFrame {
  // The mock signal is deterministic so tests and visual checks stay stable.
  const tick = state.tick + 1
  const t = tick / 50
  const jointPositions = Array.from({ length: 12 }, (_, index) => {
    const linearScale = index % 6 < 3 ? 520 : 85
    const side = index < 6 ? 'left' : 'right'
    const axis = manualAxisOrder[index % 6]
    const offset = state.manualControl.axisOffsets[`${side}-${axis}`] ?? 0
    return Math.sin(t * (0.22 + index * 0.015) + index * 0.74) * linearScale + offset
  })
  const forceLeftRaw = [
    Math.sin(t * 1.8) * 0.8,
    Math.cos(t * 1.3) * 0.5,
    1.4 + Math.sin(t * 0.9) * 0.45,
    Math.sin(t * 1.2) * 0.012,
    Math.cos(t * 1.1) * 0.01,
    Math.sin(t * 0.7) * 0.009,
  ]
  const forceRightRaw = [
    Math.cos(t * 1.1) * 0.6,
    Math.sin(t * 1.6) * 0.7,
    0.95 + Math.cos(t * 0.8) * 0.35,
    Math.cos(t * 0.9) * 0.011,
    Math.sin(t * 1.4) * 0.013,
    Math.cos(t * 0.6) * 0.007,
  ]
  const forceLeft = state.recordSession.forceTareActive
    ? [
        Math.sin(t * 0.9) * 0.035,
        Math.cos(t * 0.8) * 0.028,
        Math.sin(t * 0.7) * 0.045,
        Math.sin(t * 0.6) * 0.003,
        Math.cos(t * 0.55) * 0.003,
        Math.sin(t * 0.5) * 0.002,
      ]
    : forceLeftRaw
  const forceRight = state.recordSession.forceTareActive
    ? [
        Math.cos(t * 0.75) * 0.033,
        Math.sin(t * 0.85) * 0.03,
        Math.cos(t * 0.65) * 0.042,
        Math.cos(t * 0.5) * 0.003,
        Math.sin(t * 0.58) * 0.003,
        Math.cos(t * 0.48) * 0.002,
      ]
    : forceRightRaw
  const pulse = Math.sin(t * 0.18) > 0.92 ? 0.38 : 0
  const computedDanger = Math.min(1.16, Math.max(0, Math.sin(t * 0.31) * 0.48 + pulse))
  const dangerIndex = state.dangerOverride ?? (state.recordSession.forceTareActive ? Math.min(0.18, computedDanger) : computedDanger)
  const recordActive = state.recordSession.phase === 'recording'
  const frameCount = recordActive ? state.recordSession.recorderFrameCount : state.recording ? state.frameCount + 1 : state.frameCount
  const queueLeft = Math.round(45 + Math.sin(t * 1.1) * 22 + (state.autoRunning ? 18 : -24))
  const queueRight = Math.round(42 + Math.cos(t * 1.05) * 20 + (state.autoRunning ? 16 : -22))
  const leftTeleopConnected = state.config.teleop.leftConnected
  const rightTeleopConnected = state.config.teleop.rightConnected

  return {
    timestamp: Date.now(),
    elapsedSec: t,
    jointPositions,
    gripperPositions: [
      clamp(state.config.gripper.targetLeftMm + Math.sin(t * 0.5) * 0.25, 0, state.config.gripper.strokeMm),
      clamp(state.config.gripper.targetRightMm + Math.cos(t * 0.55) * 0.25, 0, state.config.gripper.strokeMm),
    ],
    motionEnabled: { left: false, right: false },
    motionAxisEnabled: {
      left: Array.from({ length: 6 }, () => false),
      right: Array.from({ length: 6 }, () => false),
    },
    motionAxisEnabledConfirmed: {
      left: Array.from({ length: 6 }, () => false),
      right: Array.from({ length: 6 }, () => false),
    },
    forceLeft,
    forceRight,
    forceStatus: {
      source: state.config.force.source,
      sampleVoltage: state.config.force.source === 'nidaq' && !state.config.force.calibrationEnabled,
      protocol: state.config.force.serial.protocol,
      sides: {
        left: { port: state.config.force.serial.leftPort, connected: true, healthy: true, sampleAgeMs: 1, sampleHz: 1000, crcErrors: 0 },
        right: { port: state.config.force.serial.rightPort, connected: true, healthy: true, sampleAgeMs: 1, sampleHz: 1000, crcErrors: 0 },
      },
      safety: { latched: dangerIndex >= 1, reason: dangerIndex >= 1 ? '模拟安全锁存' : '', canAcknowledge: dangerIndex >= 1 },
      compliance: { enabled: state.config.force.compliance.enabled },
    },
    dangerIndex,
    recording: state.recording || recordActive,
    episodeCount: state.recordSession.currentEpisode || state.episodeCount,
    frameCount,
    halOk: true,
    wsOk: true,
    cameras: [
      {
        key: 'global',
        label: cameraLabels.global,
        fps: 29.8 + Math.sin(t * 0.4) * 0.2,
        timestampSkewMs: 3 + Math.sin(t) * 2,
        frameAgeMs: 26 + Math.sin(t * 1.3) * 6,
        health: 'ok',
      },
      {
        key: 'wrist_left',
        label: cameraLabels.wrist_left,
        fps: 29.6 + Math.cos(t * 0.5) * 0.25,
        timestampSkewMs: 5 + Math.cos(t * 1.2) * 3,
        frameAgeMs: 31 + Math.cos(t * 1.1) * 7,
        health: 'ok',
      },
      {
        key: 'wrist_right',
        label: cameraLabels.wrist_right,
        fps: 29.7 + Math.sin(t * 0.7) * 0.2,
        timestampSkewMs: 4 + Math.sin(t * 0.9) * 3,
        frameAgeMs: 29 + Math.sin(t * 1.5) * 5,
        health: 'ok',
      },
    ],
    teleopHands: [
      {
        side: 'left',
        connected: leftTeleopConnected,
        physicalConnected: true,
        calibrated: false,
        openId: state.config.teleop.leftOpenId,
        deviceId: 0,
        serial: 'test-left',
        systemName: 'test Omega.7',
        leftHanded: true,
        pose: leftTeleopConnected
          ? [
              Math.sin(t * 0.6) * 0.025,
              Math.cos(t * 0.5) * 0.018,
              Math.sin(t * 0.45 + 0.8) * 0.022,
              0,
              0,
              Math.sin(t * 0.4) * 4.5,
            ]
          : [0, 0, 0, 0, 0, 0],
        clutchPressed: leftTeleopConnected && Math.sin(t * 0.8) > 0.4,
        gripperPressed: leftTeleopConnected && Math.cos(t * 0.7) > 0.45,
        gripperGapMm: null,
        lastReadOk: leftTeleopConnected,
        message: leftTeleopConnected ? 'test fixture' : 'logical teleop hand disconnected',
      },
      {
        side: 'right',
        connected: rightTeleopConnected,
        physicalConnected: true,
        calibrated: false,
        openId: state.config.teleop.rightOpenId,
        deviceId: 1,
        serial: 'test-right',
        systemName: 'test Omega.7',
        leftHanded: false,
        pose: rightTeleopConnected
          ? [
              Math.sin(t * 0.6 + 1) * 0.025,
              Math.cos(t * 0.5 + 1) * 0.018,
              Math.sin(t * 0.45 + 1.8) * 0.022,
              0,
              0,
              Math.sin(t * 0.4 + 1) * 4.5,
            ]
          : [0, 0, 0, 0, 0, 0],
        clutchPressed: rightTeleopConnected && Math.sin(t * 0.8 + 1) > 0.4,
        gripperPressed: rightTeleopConnected && Math.cos(t * 0.7 + 1) > 0.45,
        gripperGapMm: null,
        lastReadOk: rightTeleopConnected,
        message: rightTeleopConnected ? 'test fixture' : 'logical teleop hand disconnected',
      },
    ],
    queueDepth: {
      left: Math.max(0, Math.min(100, queueLeft)),
      right: Math.max(0, Math.min(100, queueRight)),
    },
    resource: {
      uiFps: 59.4 + Math.sin(t) * 0.4,
      wsHz: 30,
      cpuPct: 22 + Math.sin(t * 0.6) * 8,
      memMb: 520 + Math.cos(t * 0.25) * 30,
    },
    processStatus: nextProcessStatus(t, state.autoRunning),
  }
}

let _logIdSeq = 0
let _manualActionIdSeq = 0
let _gripperCommandIdSeq = 0
let _manualMemoryIdSeq = 0
/** Create a bounded in-memory log entry for UI-only events. */
function makeLog(level: LogLevel, msg: string, channel?: LogEntry['channel']): LogEntry {
  const id = ++_logIdSeq
  return {
    id,
    ts: Date.now(),
    channel: channel ?? logChannels[id % logChannels.length],
    level,
    msg,
  }
}
/** 重连重放不占用日志容量；本地与后端编号相同但内容不同的记录仍保留。 */
function appendLog(logs: LogEntry[], entry: LogEntry) {
  if (logs.some((existing) => existing.id === entry.id && existing.ts === entry.ts
    && existing.channel === entry.channel && existing.level === entry.level && existing.msg === entry.msg)) return logs
  return [...logs, entry].slice(-maxLogEntries)
}

/** Strip a backend telemetry frame down to the fields rendered in charts. */
function telemetrySampleFromFrame(frame: TelemetryFrame, config: AppConfig): TelemetrySample {
  // 图表只保留绘制需要的字段，避免历史缓冲持有整帧对象造成渲染压力。
  return {
    time: frame.elapsedSec,
    forceVoltage: isForceVoltage(config.force, frame.forceStatus),
    forceHealthy: {
      left: frame.wsOk && frame.halOk && forceSampleReady(frame.forceStatus, 'left'),
      right: frame.wsOk && frame.halOk && forceSampleReady(frame.forceStatus, 'right'),
    },
    joints: frame.jointPositions,
    forceLeft: frame.forceLeft,
    forceRight: frame.forceRight,
    danger: frame.dangerIndex,
    queueLeft: frame.queueDepth.left,
    queueRight: frame.queueDepth.right,
  }
}
/** Append chart history without retaining old full telemetry frames. */
function appendTelemetryHistory(history: TelemetrySample[], sample: TelemetrySample) {
  const nextHistory = history.length >= maxHistorySamples
    ? history.slice(history.length - maxHistorySamples + 1)
    : history.slice()
  nextHistory.push(sample)
  return nextHistory
}

type TelemetryStorePatch = Partial<TelemetryStore>
type TelemetryStoreSet = (partial: TelemetryStorePatch | ((state: TelemetryStore) => TelemetryStorePatch), replace?: false) => void
type TelemetryStoreGet = () => TelemetryStore

let finishRecordSessionAfterReview = false
let recordSessionStartInFlight = false
let recordMotionOriginInFlight = false
let recordResetSkipInFlight = false
let pendingBackendFrame: TelemetryFrame | null = null
let backendFrameDelayTimer: number | null = null
let backendFrameRaf: number | null = null
let backendStaleWatchdogTimer: number | null = null
let lastBackendFrameReceivedAt: number | null = null
let lastBackendFrameCommitAt = 0
let lastBackendHistoryCommitAt = 0
let backendVisibilityHandler: (() => void) | null = null
let backendConnectionGeneration = 0
let backendObserverMode: boolean | null = null
/** 页面重新可见时立即提交积压 frame，避免切回后仍按隐藏节流。 */
function installBackendVisibilityFlush(set: TelemetryStoreSet, get: TelemetryStoreGet) {
  if (backendVisibilityHandler || typeof document === 'undefined') return
  backendVisibilityHandler = () => {
    if (document.hidden) return
    lastBackendFrameCommitAt = 0
    lastBackendHistoryCommitAt = 0
    if (pendingBackendFrame) {
      flushPendingBackendFrame(set, get, true)
    }
  }
  document.addEventListener('visibilitychange', backendVisibilityHandler)
}
function removeBackendVisibilityFlush() {
  if (!backendVisibilityHandler || typeof document === 'undefined') return
  document.removeEventListener('visibilitychange', backendVisibilityHandler)
  backendVisibilityHandler = null
}
/** Finalize the backend session after the quality-report review flow closes. */
function finishRecordSessionNow(set: TelemetryStoreSet) {
  void finishRecordSessionApi().finally(() => {
    finishRecordSessionAfterReview = false
    set((state) => ({
      recording: false,
      recordSession: {
        ...state.recordSession,
        phase: 'idle',
        phaseStartedAt: null,
        recorderFps: 0,
        recorderFrameCount: 0,
        recorderLateFrames: 0,
        recorderElapsedS: 0,
        recorderTotalS: -1,
        latestQualityReport: null,
        resetPending: false,
        resetReturnedSides: [],
        resetReady: false,
        returnOriginInFlight: false,
      },
      logs: appendLog(state.logs, makeLog('INFO', 'record session finished and finalized', '[LEROBOT]')),
    }))
  })
  set((state) => ({
    recording: false,
    recordSession: {
      ...state.recordSession,
      phase: 'finishing',
      phaseStartedAt: Date.now(),
      recorderElapsedS: 0,
      recorderTotalS: -1,
    },
  }))
}
/** 描述当前方法的功能边界。 */
function recordProgressFromStatus(session: RecordSessionState, status: RecordStatusApi) {
  const count = (value: number | undefined, fallback: number) =>
    typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : fallback
  return {
    currentEpisode: count(status.episodeIndex, session.currentEpisode),
    savedEpisodes: count(status.savedEpisodes, session.savedEpisodes),
    sessionSavedEpisodes: count(status.sessionSavedEpisodes, session.sessionSavedEpisodes),
  }
}
function recordSessionFromStatus(
  state: TelemetryStore,
  status: RecordStatusApi,
  datasetName: string,
  task: string,
  now = Date.now(),
): RecordSessionState {
  const backendElapsedS = typeof status.elapsedS === 'number' && Number.isFinite(status.elapsedS) ? Math.max(0, status.elapsedS) : 0
  const backendFrameCount = typeof status.frameCount === 'number' && Number.isFinite(status.frameCount) ? Math.max(0, status.frameCount) : 0
  const backendFps = typeof status.fps === 'number' && Number.isFinite(status.fps) ? Math.max(0, status.fps) : 30
  const resetRequiredSides = normalizedRecordResetSides(status.resetRequiredSides, defaultRecordResetRequiredSides)
  const resetReturnedSides = normalizedRecordResetSides(status.resetReturnedSides, [])
  const resetPending = Boolean(status.resetPending)
  return {
    ...state.recordSession,
    ...recordProgressFromStatus(state.recordSession, status),
    datasetName: typeof status.datasetName === 'string' ? status.datasetName : datasetName,
    task: typeof status.task === 'string' ? status.task : task,
    latestQualityReport: null,
    phase: status.safetyInterrupted ? 'interrupted' : 'recording',
    phaseStartedAt: status.safetyInterrupted ? null : now - backendElapsedS * 1000,
    recorderFps: backendFps,
    recorderFrameCount: backendFrameCount,
    recorderLateFrames: 0,
    recorderElapsedS: backendElapsedS,
    recorderTotalS: state.recordSession.episodeTimeS,
    resetPending,
    resetRequiredSides,
    participation: status.participation ?? state.recordSession.participation,
    resetReturnedSides,
    resetReady: Boolean(status.resetReady),
  }
}
function backendFrameCommitIsUrgent(previous: TelemetryFrame, next: TelemetryFrame) {
  return previous.wsOk !== next.wsOk
    || previous.forceStatus?.safety?.latched !== next.forceStatus?.safety?.latched
    || previous.forceStatus?.safety?.canAcknowledge !== next.forceStatus?.safety?.canAcknowledge
    || previous.halOk !== next.halOk
    || previous.recording !== next.recording
    || previous.episodeCount !== next.episodeCount
    || previous.motionEnabled.left !== next.motionEnabled.left
    || previous.motionEnabled.right !== next.motionEnabled.right
    || previous.motionAxisEnabled.left.some((value, index) => value !== next.motionAxisEnabled.left[index])
    || previous.motionAxisEnabled.right.some((value, index) => value !== next.motionAxisEnabled.right[index])
    || (previous.motionAxisEnabledConfirmed?.left ?? []).some((value, index) => value !== (next.motionAxisEnabledConfirmed?.left ?? [])[index])
    || (previous.motionAxisEnabledConfirmed?.right ?? []).some((value, index) => value !== (next.motionAxisEnabledConfirmed?.right ?? [])[index])
    || (previous.dangerIndex < 1 && next.dangerIndex >= 1)
}
/** 当前 UI 提交节流间隔：隐藏页降频，可见页约 15Hz。 */
function currentUiFrameIntervalMs() {
  if (typeof document !== 'undefined' && document.hidden) return uiFrameIntervalHiddenMs
  return uiFrameIntervalMs
}
/** 构建当前流程需要的数据结构。 */
function nextRecordSessionFromBackend(state: TelemetryStore, frame: TelemetryFrame): RecordSessionState {
  if (state.recordSession.phase !== 'recording') return state.recordSession
  if (!frame.recording && (frame.forceStatus?.safety?.latched || state.controlSafety.emergencyRequested)) {
    return { ...state.recordSession, phase: 'interrupted', phaseStartedAt: null, recorderFps: 0 }
  }
  return {
    ...state.recordSession,
    recorderFrameCount: Math.max(state.recordSession.recorderFrameCount, frame.frameCount),
    recorderFps: frame.recording ? Math.max(0, frame.resource.wsHz) : state.recordSession.recorderFps,
    recorderElapsedS: state.recordSession.phaseStartedAt
      ? Math.max(0, (Date.now() - state.recordSession.phaseStartedAt) / 1000)
      : state.recordSession.recorderElapsedS,
  }
}
/** 处理对应的用户交互。 */
function commitBackendFrame(set: TelemetryStoreSet, frame: TelemetryFrame, forceHistory: boolean) {
  const now = Date.now()
  let historyCommitted = false
  set((state) => {
    const shouldCommitHistory =
      forceHistory
      || state.history.length === 0
      || lastBackendHistoryCommitAt === 0
      || now - lastBackendHistoryCommitAt >= chartHistoryIntervalMs
    const nextFrame = !mockMode || state.dangerOverride === null ? frame : { ...frame, dangerIndex: state.dangerOverride }
    const acknowledged = state.controlSafety.acknowledgeAfterFrame !== null
      && backendSafetyFrameSequence > state.controlSafety.acknowledgeAfterFrame
      && frame.halOk && frame.wsOk && frame.forceStatus?.safety?.latched === false
    if (acknowledged) persistEmergencyIntent(false)
    historyCommitted = shouldCommitHistory
    return {
      tick: state.tick + 1,
      frame: nextFrame,
      ...(acknowledged ? { controlSafety: { ...initialControlSafety(), generation: state.controlSafety.generation } } : {}),
      telemetryLink: {
        state: 'live',
        lastFrameReceivedAt: lastBackendFrameReceivedAt ?? now,
      },
      recording: !controlSafetyBlockReason(state, false) && nextFrame.recording,
      episodeCount: nextFrame.episodeCount,
      frameCount: nextFrame.frameCount,
      recordSession: nextRecordSessionFromBackend(state, nextFrame),
      ...(shouldCommitHistory ? { history: appendTelemetryHistory(state.history, telemetrySampleFromFrame(frame, state.config)) } : {}),
    }
  })
  lastBackendFrameCommitAt = now
  if (historyCommitted) lastBackendHistoryCommitAt = now
}
/** 描述当前方法的功能边界。 */
function flushPendingBackendFrame(set: TelemetryStoreSet, get: TelemetryStoreGet, force = false) {
  const frame = pendingBackendFrame
  if (!frame) return
  const now = Date.now()
  const intervalMs = currentUiFrameIntervalMs()
  if (!force && lastBackendFrameCommitAt > 0 && now - lastBackendFrameCommitAt < intervalMs) {
    schedulePendingBackendFrame(set, get)
    return
  }
  pendingBackendFrame = null
  commitBackendFrame(set, frame, force)
}
/** 描述当前方法的功能边界。 */
function schedulePendingBackendFrame(set: TelemetryStoreSet, get: TelemetryStoreGet) {
  if (backendFrameDelayTimer !== null || backendFrameRaf !== null) return
  const intervalMs = currentUiFrameIntervalMs()
  const elapsed = lastBackendFrameCommitAt > 0 ? Date.now() - lastBackendFrameCommitAt : intervalMs
  const delayMs = Math.max(0, intervalMs - elapsed)
  backendFrameDelayTimer = window.setTimeout(() => {
    backendFrameDelayTimer = null
   /** 描述当前方法的功能边界。 */
   const flush = () => {
      backendFrameRaf = null
      flushPendingBackendFrame(set, get)
    }
    if (typeof window.requestAnimationFrame === 'function') {
      backendFrameRaf = window.requestAnimationFrame(flush)
      return
    }
    flush()
  }, delayMs)
}
/** 描述当前方法的功能边界。 */
function enqueueBackendFrame(set: TelemetryStoreSet, get: TelemetryStoreGet, frame: TelemetryFrame) {
  const urgent = backendFrameCommitIsUrgent(get().frame, frame)
  pendingBackendFrame = frame
  if (urgent) {
    clearPendingBackendFrameFlush()
    pendingBackendFrame = frame
    flushPendingBackendFrame(set, get, true)
    return
  }
  schedulePendingBackendFrame(set, get)
}
/** 删除对应数据并同步界面状态。 */
function startBackendStaleWatchdog(set: TelemetryStoreSet, get: TelemetryStoreGet) {
  if (backendStaleWatchdogTimer !== null) return
  backendStaleWatchdogTimer = window.setInterval(() => {
    const receivedAt = lastBackendFrameReceivedAt
    if (
      get().telemetryLink.state === 'live'
      && receivedAt !== null
      && Date.now() - receivedAt > telemetryStaleAfterMs
    ) {
      set((state) => ({
        telemetryLink: { state: 'stale', lastFrameReceivedAt: receivedAt },
        frame: { ...state.frame, wsOk: false },
        controlSafety: interruptedControlSafety(state.controlSafety),
      }))
      motionCommands.invalidate('遥测停滞，未获得执行确认')
    }
  }, 250)
}
function stopBackendStaleWatchdog() {
  if (backendStaleWatchdogTimer !== null) window.clearInterval(backendStaleWatchdogTimer)
  backendStaleWatchdogTimer = null
}
function clearPendingBackendFrameFlush() {
  if (backendFrameDelayTimer !== null) {
    window.clearTimeout(backendFrameDelayTimer)
    backendFrameDelayTimer = null
  }
  if (backendFrameRaf !== null && typeof window.cancelAnimationFrame === 'function') {
    window.cancelAnimationFrame(backendFrameRaf)
  }
  backendFrameRaf = null
  pendingBackendFrame = null
  lastBackendFrameCommitAt = 0
  lastBackendHistoryCommitAt = 0
}
/** 读取对应的本地状态或存储数据。 */
function mergeConfig(current: AppConfig, patch: Partial<AppConfig>): AppConfig {
  // 设置页按分组提交补丁；深合并可以保留未编辑分组里的现有参数。
  return {
    ...current,
    ...patch,
    hal: { ...current.hal, ...patch.hal },
    cameras: { ...current.cameras, ...patch.cameras },
    force: { ...current.force, ...patch.force },
    motion: { ...current.motion, ...patch.motion },
    gripper: { ...current.gripper, ...patch.gripper },
    safety: { ...current.safety, ...patch.safety },
    zmq: { ...current.zmq, ...patch.zmq },
    storage: { ...current.storage, ...patch.storage },
    picoVision: { ...current.picoVision, ...patch.picoVision },
    teleop: { ...current.teleop, ...patch.teleop },
    wsl: { ...current.wsl, ...patch.wsl },
  }
}

// 设置卡会展开整组旧值。将实际改动的字段合入前一次写入结果，保留快照的其他字段。
function rebaseConfigValue(before: unknown, edited: unknown, active: unknown): unknown {
  if (edited === before) return active
  if (active === before) return edited
  if (Array.isArray(edited) && Array.isArray(before)) {
    if (JSON.stringify(edited) === JSON.stringify(before)) return active
    if (Array.isArray(active) && edited.length === before.length && active.length === before.length) {
      return edited.map((value, index) => rebaseConfigValue(before[index], value, active[index]))
    }
    return edited
  }
  const record = (value: unknown): value is Record<string, unknown> =>
    value !== null && typeof value === 'object' && !Array.isArray(value)
  if (!record(before) || !record(edited) || !record(active)) return edited
  const result = { ...active }
  for (const key of Object.keys(before)) {
    if (!(key in edited)) delete result[key]
  }
  for (const key of Object.keys(edited)) {
    if (before[key] !== edited[key]) result[key] = rebaseConfigValue(before[key], edited[key], active[key])
  }
  return result
}

/** 应用当前现场硬件的前端配置迁移与新增字段默认补齐。 */
export function normalizeConfig(config: AppConfig): AppConfig {
  const needsCameraDefaults =
    config.cameras.microscopeCaptureFps === undefined
    || config.cameras.microscopeRoiEnabled === undefined
    || config.cameras.microscopeRoiSize === undefined
    || config.cameras.microscopeRoiCenter === undefined
    || !config.cameras.tuning?.microscope
  const rawPico = config.teleop.pico
  const defaultPico = defaultConfig.teleop.pico!
  const needsTeleopDefaults =
    config.teleop.source === undefined
    || !rawPico
    || !rawPico.clutch
    || !rawPico.gripper
    || !rawPico.deadzone
    || !rawPico.filter
    || rawPico.activePreset === undefined
    || rawPico.watchdogMs === undefined
  const needsGripperDefaults =
    config.gripper.driver === undefined
    || config.gripper.model === undefined
    || config.gripper.derateC === undefined
  const needsStorageDefaults = config.storage.recordStartGripperMm === undefined
  if (needsCameraDefaults || needsTeleopDefaults || needsGripperDefaults || needsStorageDefaults) {
    config = {
      ...config,
      cameras: {
        ...defaultConfig.cameras,
        ...config.cameras,
        tuning: {
          ...defaultConfig.cameras.tuning,
          ...config.cameras.tuning,
        },
      },
      gripper: {
        ...defaultConfig.gripper,
        ...config.gripper,
      },
      storage: {
        ...defaultConfig.storage,
        ...config.storage,
      },
      teleop: {
        ...defaultConfig.teleop,
        ...config.teleop,
        pico: {
          ...defaultPico,
          ...(rawPico ?? {}),
          clutch: {
            ...defaultPico.clutch,
            ...(rawPico?.clutch ?? {}),
          },
          joystick: {
            ...defaultPico.joystick!,
            ...(rawPico?.joystick ?? {}),
          },
          gripper: {
            ...defaultPico.gripper,
            ...(rawPico?.gripper ?? {}),
          },
          deadzone: {
            ...defaultPico.deadzone,
            ...(rawPico?.deadzone ?? {}),
          },
          filter: {
            ...defaultPico.filter,
            ...(rawPico?.filter ?? {}),
          },
        },
      },
    }
  }
  if ('homeOnStartup' in config.motion) {
    const motion = { ...config.motion }
    delete motion.homeOnStartup
    config = { ...config, motion }
  }
  // 只迁移已发布的旧默认路径，保留用户后来确认的稳定绑定。
  const oldGlobalIdentities = [
    'USB\\VID_0ABD&PID_8050&MI_00\\7&1396F44D&0&0000',
    'USB\\VID_0ABD&PID_8050&MI_00\\7&124CCBA8&0&0000',
  ]
  if (oldGlobalIdentities.includes(config.cameras.globalIdentity ?? '')) {
    const cameras = { ...config.cameras, global: defaultConfig.cameras.global, globalIdentity: defaultConfig.cameras.globalIdentity }
    const oldWristIdentities = [
      'USB\\VID_0ABD&PID_8050&MI_00\\7&398F0A3&0&0000',
      'USB\\VID_0ABD&PID_8050&MI_00\\7&7861A93&0&0000',
      'USB\\VID_0ABD&PID_8050&MI_00\\8&3724732E&0&0000',
    ]
    for (const role of ['wristLeft', 'wristRight'] as const) {
      if (oldWristIdentities.includes(cameras[`${role}Identity`] ?? '')) {
        cameras[role] = 'index -1'
        cameras[`${role}Identity`] = ''
      }
    }
    config = { ...config, cameras }
  }
  const hasExplicitCameraIdentity = (['globalIdentity', 'wristLeftIdentity', 'wristRightIdentity'] as const)
    .some((key) => config.cameras[key] && config.cameras[key] !== defaultConfig.cameras[key])
  const hasPreviousImx258CameraDefaults =
    config.cameras.global === 'AR0234 / index 1'
    && config.cameras.wristLeft === 'IMX258 / index 2'
    && config.cameras.wristRight === 'IMX258 / index 0'
  const hasPreviousImx335CameraDefaults =
    config.cameras.global === 'IMX335 / index 1'
    && config.cameras.wristLeft === 'IMX335 / index 2'
    && config.cameras.wristRight === 'IMX335 / index 0'
  const hasLegacyReversedWristCameras =
    config.cameras.global === 'AR0234 / index 2'
    && config.cameras.wristLeft === 'IMX258 / index 1'
    && config.cameras.wristRight === 'IMX258 / index 0'
  const hasLegacyCyclicCameraRoles =
    config.cameras.global === 'AR0234 / index 2'
    && config.cameras.wristLeft === 'IMX258 / index 0'
    && config.cameras.wristRight === 'IMX258 / index 1'
  const hasStalePicoIp = config.picoVision.ip === '10.90.132.51'
  if (
    !hasPreviousImx258CameraDefaults
    && !hasPreviousImx335CameraDefaults
    && !hasLegacyReversedWristCameras
    && !hasLegacyCyclicCameraRoles
    && !hasStalePicoIp
  ) {
    return config
  }
  const next = cloneConfig(config)
  if (!hasExplicitCameraIdentity && (
    hasPreviousImx258CameraDefaults
    || hasPreviousImx335CameraDefaults
    || hasLegacyReversedWristCameras
    || hasLegacyCyclicCameraRoles
  )) {
    next.cameras = {
      ...next.cameras,
      global: defaultConfig.cameras.global,
      globalIdentity: defaultConfig.cameras.globalIdentity,
      wristLeft: defaultConfig.cameras.wristLeft,
      wristLeftIdentity: defaultConfig.cameras.wristLeftIdentity,
      wristRight: defaultConfig.cameras.wristRight,
      wristRightIdentity: defaultConfig.cameras.wristRightIdentity,
    }
  }
  if (hasStalePicoIp) {
    next.picoVision = {
      ...next.picoVision,
      ip: defaultConfig.picoVision.ip,
      gateway: defaultConfig.picoVision.gateway,
      ifIndex: defaultConfig.picoVision.ifIndex,
    }
  }
  return next
}
/** 计算对应的业务值或展示值。 */
export function diagnosticsFromHardwareStatus(
  diagnostics: DiagnosticItem[],
  status: Awaited<ReturnType<typeof fetchHardwareStatus>>,
): DiagnosticItem[] {
  return diagnostics.map((item) => {
    if (item.key === 'hal-health' && (status.runtime?.backendDeployment || status.runtime?.halDeployment)) {
      const backendDeployment = status.runtime?.backendDeployment
      const halDeployment = status.runtime?.halDeployment
      const restartMessages = [backendDeployment, halDeployment]
        .filter((deployment) => deployment?.restartRequired)
        .map((deployment) => deployment?.message)
        .filter((message): message is string => Boolean(message))
      const restartRequired = Boolean(backendDeployment?.restartRequired || halDeployment?.restartRequired)
      return {
        ...item,
        status: restartRequired ? 'warn' : 'ok',
        remediation: restartMessages.join('; ') || halDeployment?.message || backendDeployment?.message || item.remediation,
      }
    }
    if (item.key.startsWith('cam-') && status.camera) {
      return { ...item, status: status.camera.ok ? 'ok' : 'error', remediation: status.camera.message }
    }
    if (item.key.startsWith('ati-') && status.force) {
      if (status.force.source === 'hkvl_serial') {
        return {
          ...item,
          status: 'pending',
          remediation: '当前数据源为 HAL 原生 HKVL-36A；NI-DAQ 探测已跳过',
        }
      }
      return { ...item, status: status.force.ok ? 'ok' : 'error', remediation: status.force.message }
    }
    if (item.key === 'gripper' && status.gripper) {
      return {
        ...item,
        status: status.gripper.ok === true ? 'ok' : status.gripper.ok === null ? 'pending' : 'error',
        remediation: status.gripper.message,
      }
    }
    if (item.key === 'omega7' && status.omega7) {
      return { ...item, status: status.omega7.ok ? 'ok' : 'error', remediation: status.omega7.message }
    }
    return item
  })
}
/** 计算对应的业务值或展示值。 */
function picoConnectionFromHardwareStatus(status: Awaited<ReturnType<typeof fetchHardwareStatus>>) {
  if (!status.pico) return null
  return {
    state: status.pico.ok ? 'ok' : 'warn',
    message: status.pico.message,
    checkedAt: Date.now(),
  } satisfies TelemetryStore['picoConnection']
}

/** 构建当前流程需要的数据结构。 */
function appendManualAction(manual: ManualControlState, action: ManualControlAction): ManualControlState {
  if (!manual.recording) return manual
  return {
    ...manual,
    draftActions: [...manual.draftActions, action],
  }
}
/** 计算对应的业务值或展示值。 */
function clamp(value: number, min: number, max: number) {
  return Math.min(max, Math.max(min, value))
}
/** 计算对应的业务值或展示值。 */
function speedModeText(mode: ManualSpeedMode) {
  if (mode === 'coarse') return '粗调'
  if (mode === 'medium') return '中速'
  return '精调'
}
/** 构建当前流程需要的数据结构。 */
function makeQualityReport(episode: number, frames: number): QualityReport {
  return {
    episode,
    durationSec: Math.max(1, frames / 30),
    frames,
    task: 'Assemble ICF target component',
    maxSkewMs: 8.3,
    jitterMs: 1.2,
    maxForceLeft: 3.2,
    maxForceRight: 5.8,
    warnings: ['左腕相机模拟掉 1 帧，需要在真实采集时检查 USB 带宽', '右臂 Fx 接近警告阈值，建议复核接触力控制'],
  }
}
/** 计算对应的业务值或展示值。 */
function maxAbs(values: number[]) {
  return values.reduce((max, value) => Math.max(max, Math.abs(value)), 0)
}
/** 计算对应的业务值或展示值。 */
function cameraHealthDrops(frame: TelemetryFrame) {
  return {
    global: frame.cameras.find((camera) => camera.key === 'global')?.health === 'ok' ? 0 : 1,
    wristLeft: frame.cameras.find((camera) => camera.key === 'wrist_left')?.health === 'ok' ? 0 : 1,
    wristRight: frame.cameras.find((camera) => camera.key === 'wrist_right')?.health === 'ok' ? 0 : 1,
  }
}
/** 构建当前流程需要的数据结构。 */
function makeRecordQualityReport(state: TelemetryStore): RecordQualityReport {
  const session = state.recordSession
  const frame = state.frame
  const frameCount = Math.max(1, session.recorderFrameCount)
  const durationS = Math.max(1, session.recorderElapsedS || frameCount / 30)
  const cameraDrops = cameraHealthDrops(frame)
  const maxForceLeft = maxAbs(frame.forceLeft)
  const maxForceRight = maxAbs(frame.forceRight)
  const warnings: string[] = []
  if (session.recorderLateFrames > 0) warnings.push(`检测到 ${session.recorderLateFrames} 个迟帧，请复核采集链路`)
  if (Object.values(cameraDrops).some((drops) => drops > 0)) warnings.push('存在相机健康状态异常，请检查预览链路')
  if (maxForceLeft > 4 || maxForceRight > 4) warnings.push('力觉峰值接近安全阈值，请复核操作过程')

  return {
    index: session.currentEpisode,
    frameCount,
    durationS,
    status: 'ok',
    maxForceLeft,
    maxForceRight,
    lateFrames: session.recorderLateFrames,
    cameraDrops,
    warnings,
    passed: warnings.length === 0,
  }
}
/** 构建当前流程需要的数据结构。 */
function reportFromSavedEpisode(fallback: RecordQualityReport, episode?: RecordEpisodeSaveApi): RecordQualityReport {
  if (!episode) return fallback
  const warnings = Array.isArray(episode.warnings) ? episode.warnings : fallback.warnings
  const drops = episode.cameraDrops ?? {}
  return {
    ...fallback,
    index: typeof episode.episodeIndex === 'number' ? episode.episodeIndex : fallback.index,
    frameCount: typeof episode.frames === 'number' ? episode.frames : fallback.frameCount,
    durationS: typeof episode.durationS === 'number' ? episode.durationS : fallback.durationS,
    lateFrames: typeof episode.lateFrames === 'number' ? episode.lateFrames : fallback.lateFrames,
    maxForceLeft: typeof episode.maxForceLeft === 'number' ? episode.maxForceLeft : fallback.maxForceLeft,
    maxForceRight: typeof episode.maxForceRight === 'number' ? episode.maxForceRight : fallback.maxForceRight,
    cameraDrops: {
      global: drops.global ?? fallback.cameraDrops.global,
      wristLeft: drops.wrist_left ?? fallback.cameraDrops.wristLeft,
      wristRight: drops.wrist_right ?? fallback.cameraDrops.wristRight,
      microscope: drops.microscope,
    },
    warnings,
    passed: warnings.length === 0,
    // 后端评估和时序统计原先没带进报告，弹窗只能按前端旧规则推断，后端判"接受"也会显示"建议复核"。
    ...(episode.qualityAssessment ? { qualityAssessment: episode.qualityAssessment } : {}),
    ...(typeof episode.maxSkewMs === 'number' ? { maxSkewMs: episode.maxSkewMs } : {}),
    ...(episode.cameraMinFps ? { cameraMinFps: episode.cameraMinFps } : {}),
    ...(typeof episode.microscopeCaptureFps === 'number' ? { microscopeCaptureFps: episode.microscopeCaptureFps } : {}),
    ...(episode.cameraWorkerFallbacks ? { cameraWorkerFallbacks: episode.cameraWorkerFallbacks } : {}),
    ...(episode.trainingQuality ? { trainingQuality: episode.trainingQuality } : {}),
  }
}
/** 构建当前流程需要的数据结构。 */
function makeDiscardedEpisodeRecord(session: RecordSessionState): EpisodeRecord {
  return {
    index: session.latestQualityReport?.index ?? session.currentEpisode,
    frameCount: session.latestQualityReport?.frameCount ?? Math.max(0, session.recorderFrameCount),
    durationS: session.latestQualityReport?.durationS ?? Math.max(0, session.recorderElapsedS),
    status: 'discarded',
    maxForceLeft: 0,
    maxForceRight: 0,
    lateFrames: session.recorderLateFrames,
    cameraDrops: { global: 0, wristLeft: 0, wristRight: 0 },
  }
}
/** 构建当前流程需要的数据结构。 */
function advanceRecordSession(session: RecordSessionState): RecordSessionState {
  if (session.phase === 'idle') return session

  const now = Date.now()
  const phaseStartedAt = session.phaseStartedAt ?? now
  const elapsedS = Math.max(0, (now - phaseStartedAt) / 1000)
  const totalS =
    session.phase === 'recording'
      ? session.episodeTimeS
      : session.phase === 'resetting'
        ? session.resetTimeS
        : -1
  const recorderFrameCount =
    session.phase === 'recording'
      ? Math.max(session.recorderFrameCount, Math.floor(elapsedS * 30))
      : session.recorderFrameCount
  const recorderFps =
    session.phase === 'recording'
      ? 29.7 + Math.sin(now / 850) * 0.25
      : session.phase === 'saving' || session.phase === 'finishing'
        ? session.recorderFps
        : 0
  const recorderLateFrames =
    session.phase === 'recording' && elapsedS > 12 && Math.floor(elapsedS) % 17 === 0
      ? Math.max(session.recorderLateFrames, 1)
      : session.recorderLateFrames

  return {
    ...session,
    phaseStartedAt,
    recorderElapsedS: elapsedS,
    recorderTotalS: totalS,
    recorderFrameCount,
    recorderFps,
    recorderLateFrames,
  }
}

let backendSafetyFrameSequence = 0
let autoRequestId = 0
let backendLeaseSession: ReturnType<typeof createControlLeaseSession> | null = null

// 随动使能只在点击后短时间内连带动作；超时只保留已发出的使能，动作需重新点击，避免操作员离手后才运动。
export const autoEnableActionWindowMs = 3_000
export const autoEnableEnableOnlyReason = '急停后首次操作只完成使能，请再次点击执行'
// 同侧随动使能期间只保留第一次点动，避免确认后连续补发多次位移。
const autoEnableJogPending = new Set<ManualControlSide>()

function errorText(error: unknown) {
  return error instanceof Error ? error.message : String(error)
}

/** 沿用使能按钮的同一请求通道与安全门槛，等待遥测确认，不绕过后端/HAL 的使能校验。 */
function ensureMotionSideEnabled(side: ManualControlSide): Promise<string | null> {
  if (mockMode) return Promise.resolve(null)
  const state = useTelemetryStore.getState()
  if (motionDeviceState(state.frame, state.telemetryLink, side) === 'enabled') return Promise.resolve(null)
  const enableOnly = state.motionEnableOnlyAfterEmergency[side]
  return new Promise((resolve) => {
    let done = false
    let unsubscribe = () => {}
    let timer: ReturnType<typeof setTimeout> | undefined
    const finish = (reason: string | null) => {
      if (done) return
      done = true
      clearTimeout(timer)
      unsubscribe()
      resolve(reason)
    }
    const check = (current: TelemetryStore) => {
      const command = current.motionCommand[side]
      const outcome = motionEnableOutcome(command)
      if (outcome === 'enabled') finish(enableOnly ? autoEnableEnableOnlyReason : null)
      else if (outcome === 'failed') finish(command.message || '使能未完成')
    }
    try {
      unsubscribe = useTelemetryStore.subscribe(check)
      timer = setTimeout(
        () => finish(`使能未在 ${autoEnableActionWindowMs / 1000} 秒内获确认，动作未执行；确认使能后请重新操作`),
        autoEnableActionWindowMs,
      )
      motionCommands.setEnabled(side, true)
      check(useTelemetryStore.getState())
    } catch (error) {
      // 显示订阅等异常不能让等待永不结束，否则该侧后续点动会被永久吞掉；已发出的使能请求照常完成。
      finish(`使能过程出现异常，动作未执行：${errorText(error)}`)
    }
  })
}

/** 真实模式点动下发；步长与速度档由调用方在点击时锁定。 */
function sendManualAxisMove(
  get: TelemetryStoreGet,
  set: TelemetryStoreSet,
  side: ManualControlSide,
  axis: ManualControlAxis,
  direction: -1 | 1,
  rawStep: number,
  speedMode: ManualSpeedMode,
) {
  const state = get()
  const operatorLabel = operatorSideLabel(operatorSideForHardwareSide(side))
  const axisIndex = manualAxisOrder.indexOf(axis)
  const step = clampManualAxisStep(state.config, side, axis, rawStep, speedMode)
  const busyKey = manualAxisBusyKey(side, axis)
  const now = Date.now()
  const busyUntil = state.manualControl.axisBusyUntil[busyKey] ?? 0
  if (busyUntil > now) {
    // 前端本地节流只影响重复点击，真实安全边界仍由后端和硬件抽象层执行。
    const remainingS = ((busyUntil - now) / 1000).toFixed(1)
    set((current) => ({
      logs: appendLog(
        current.logs,
        makeLog('WARNING', `${operatorLabel} ${axis} jog skipped: axis is still moving (${remainingS}s)`, '[HAL]'),
      ),
    }))
    return
  }
  const lockUntil = now + manualAxisLockMs(state.config, side, axis, step, speedMode)
  const effectiveDirection = manualAxisEffectiveDirection(side, axisIndex, direction)
  // 先标记轴忙，避免网络往返期间再次发出同轴命令。
  set((current) => ({
    manualControl: {
      ...current.manualControl,
      selectedSide: side,
      selectedAxis: axis,
      axisBusyUntil: {
        ...current.manualControl.axisBusyUntil,
        [busyKey]: lockUntil,
      },
    },
  }))
  void manualAxisMoveApi(side, axis, effectiveDirection, step, speedMode)
    .then(() => {
      set((current) => ({
        logs: appendLog(current.logs, makeLog('INFO', `${operatorLabel} ${axis} jog command accepted by HAL`, '[HAL]')),
      }))
    })
    .catch((error) => {
      set((current) => ({
        manualControl: {
          ...current.manualControl,
          axisBusyUntil: {
            ...current.manualControl.axisBusyUntil,
            [busyKey]: Date.now() + 1000,
          },
        },
        logs: appendLog(current.logs, makeLog('ERROR', `manual axis command failed: ${String(error)}`, '[HAL]')),
      }))
    })
}

/** 未使能时先随动使能本侧，获遥测确认后只补发这一次点动；失败、超时、急停或安全事件均不发位移。 */
function autoEnableThenJog(
  get: TelemetryStoreGet,
  set: TelemetryStoreSet,
  side: ManualControlSide,
  axis: ManualControlAxis,
  direction: -1 | 1,
  rawStep: number,
  speedMode: ManualSpeedMode,
) {
  if (autoEnableJogPending.has(side)) return
  autoEnableJogPending.add(side)
  const operatorLabel = operatorSideLabel(operatorSideForHardwareSide(side))
  const axisIndex = manualAxisOrder.indexOf(axis)
  const generation = get().controlSafety.generation
  const warn = (msg: string) => set((latest) => ({ logs: appendLog(latest.logs, makeLog('WARNING', msg, '[HAL]')) }))
  void get().ensureMotionEnabled(side)
    .then((reason) => {
      const blocked = reason
        ?? (get().controlSafety.generation !== generation ? '控制流程已被安全事件取消，请重新操作' : null)
      if (blocked) {
        warn(`${operatorLabel} ${axis} 点动未发送：${blocked}`)
        return
      }
      if (rejectUnsafeControl(get, set)) return
      if (get().frame.motionAxisEnabled?.[side]?.[axisIndex] !== true) {
        warn(`${operatorLabel} ${axis} jog skipped: motion axis is disabled`)
        return
      }
      sendManualAxisMove(get, set, side, axis, direction, rawStep, speedMode)
    })
    .catch((error) => warn(`${operatorLabel} ${axis} 点动未发送：${errorText(error)}`))
    .finally(() => autoEnableJogPending.delete(side))
  set((current) => ({
    logs: appendLog(current.logs, makeLog('INFO', `${operatorLabel}未使能，点动前自动使能`, '[HAL]')),
  }))
}

/** 网络成功只说明请求返回；超时后仍保留急停门闩，允许再次发送急停。 */
async function safetyRequestWithDeadline(request: Promise<unknown>) {
  let timer: ReturnType<typeof setTimeout> | undefined
  try {
    await Promise.race([request, new Promise<never>((_, reject) => {
      timer = setTimeout(() => reject(new Error('安全请求超时，未确认硬件状态')), 5_000)
    })])
  } finally {
    if (timer !== undefined) clearTimeout(timer)
  }
}

function rejectUnsafeControl(get: TelemetryStoreGet, set: TelemetryStoreSet): boolean {
  const reason = controlSafetyBlockReason(get(), !mockMode)
  if (!reason) return false
  set((state) => ({ logs: appendLog(state.logs, makeLog('WARNING', reason, '[SAFETY]')) }))
  return true
}

function rejectRecordingOriginReturn(get: TelemetryStoreGet, set: TelemetryStoreSet): boolean {
  const state = get()
  if (!state.recording && ['idle', 'resetting', 'reviewing'].includes(state.recordSession.phase)) return false
  set((current) => ({
    logs: appendLog(current.logs, makeLog('WARNING', '请先保存或丢弃当前录制片段，等待处理完成后再返回工作原点', '[LEROBOT]')),
  }))
  return true
}

function assertControlGeneration(get: TelemetryStoreGet, generation: number) {
  if (get().controlSafety.generation !== generation) throw new Error('控制流程已被安全事件取消，请重新操作')
  const reason = controlSafetyBlockReason(get(), !mockMode)
  if (reason) throw new Error(reason)
}

function interruptedControlSafety(safety: ControlSafetyState): ControlSafetyState {
  return { ...safety, generation: safety.generation + 1, emergencyPending: false,
    acknowledging: false, acknowledgeAfterFrame: null,
    emergencyError: safety.emergencyRequested ? '遥测中断，未确认硬件状态' : safety.emergencyError }
}

export const useTelemetryStore = create<TelemetryStore>((set, get) => ({
  tick: 0,
  frame: emptyFrame,
  history: [],
  logs: [makeLog('INFO', mockMode ? 'M0 test telemetry fixture started at 30Hz' : 'Backend telemetry initializing', '[BACKEND]')],
  diagnostics: defaultDiagnostics,
  config: defaultConfig,
  picoConnection: { state: 'pending', message: '尚未检查 PICO ADB', checkedAt: null },
  picoNetworkInfo: null,
  recording: false,
  autoRunning: false,
  clutchActive: false,
  episodeCount: 42,
  frameCount: 0,
  logPanelOpen: false,
  controlSafety: initialSessionControlSafety(),
  observerMode: false,
  setObserverMode: (observe) => {
    // 沿用关闭控制连接的执行侧保护；只切换租约，不自动解除急停或使能。
    get().stopBackend()
    backendObserverMode = observe
    set({ observerMode: observe })
    get().startBackend()
  },
  controlLease: initialControlLease(!mockMode),
  dangerOverride: null,
  configSaveError: null,
  qualityReport: null,
  recordSession: initialRecordSession,
  manualControl: initialManualState,
  motionCommand: { left: initialMotionCommand(), right: initialMotionCommand() },
  setMotionEnabled: (side, enabled) => motionCommands.setEnabled(side, enabled),
  ensureMotionEnabled: (side) => ensureMotionSideEnabled(side),
  motionEnableOnlyAfterEmergency: readEnableOnlyAfterEmergency(),
  gripperCommand: { left: initialGripperCommandProgress(), right: initialGripperCommandProgress() },
  parameterSnapshots: readParameterSnapshots(),
  mockTimer: null,
  backendWs: null,
  backendReconnectTimer: null,
  backendReconnectAttempts: 0,
  telemetryLink: { state: 'connecting', lastFrameReceivedAt: null },

/** 启动对应流程。 */
startMock: () => {
    if (get().mockTimer) return
    const timer = window.setInterval(() => {
      backendSafetyFrameSequence += 1
      set((state) => {
        const recordSession = advanceRecordSession(state.recordSession)
        const frame = buildFrame({ ...state, recordSession })
        const tick = state.tick + 1
        let logs = state.logs
        if (tick % 25 === 0) {
          logs = appendLog(
            logs,
            makeLog('INFO', `Frame ${frame.frameCount} OK, ws=${frame.resource.wsHz}Hz`, '[BACKEND]'),
          )
        }
        if (frame.dangerIndex > 0.82 && tick % 20 === 0) {
          logs = appendLog(logs, makeLog('WARNING', `danger_index=${frame.dangerIndex.toFixed(2)}`, '[SAFETY]'))
        }
        return {
          tick,
          frame,
          ...(state.controlSafety.acknowledgeAfterFrame !== null
            && backendSafetyFrameSequence > state.controlSafety.acknowledgeAfterFrame
            && frame.forceStatus?.safety?.latched === false
            ? { controlSafety: { ...initialControlSafety(), generation: state.controlSafety.generation } } : {}),
          telemetryLink: { state: 'live', lastFrameReceivedAt: Date.now() },
          recordSession,
          frameCount: frame.frameCount,
          history: state.history.length === 0 || tick % Math.max(1, Math.round(chartHistoryIntervalMs / mockTelemetryIntervalMs)) === 0
            ? appendTelemetryHistory(state.history, telemetrySampleFromFrame(frame, state.config))
            : state.history,
          logs,
        }
      })
      motionCommands.receiveFrame(get().frame)
    }, mockTelemetryIntervalMs)
    set({ mockTimer: timer })
  },

/** 停止对应流程。 */
stopMock: () => {
    const timer = get().mockTimer
    if (timer) window.clearInterval(timer)
    set((state) => ({
      mockTimer: null,
      ...(timer ? {
        frame: { ...state.frame, wsOk: false },
        telemetryLink: { state: 'offline' as const, lastFrameReceivedAt: state.telemetryLink.lastFrameReceivedAt },
      } : {}),
    }))
    if (timer) motionCommands.invalidate('遥测已停止，未获得执行确认')
  },

/** 启动对应流程。 */
startBackend: () => {
    if (get().backendWs) return
    backendObserverMode ??= new URL(wsUrl).searchParams.get('mode') === 'observe'
      || new URLSearchParams(window.location.search).get('mode') === 'observe'
    set({ observerMode: backendObserverMode })
    const connectionGeneration = ++backendConnectionGeneration
    const connectionIsCurrent = () => backendConnectionGeneration === connectionGeneration
    motionCommands.invalidate('遥测连接中，未获得执行确认')
    startBackendStaleWatchdog(set, get)
    installBackendVisibilityFlush(set, get)
    set((state) => ({
      controlLease: initialControlLease(),
      telemetryLink: { state: 'connecting', lastFrameReceivedAt: state.telemetryLink.lastFrameReceivedAt },
    }))
    clearPendingBackendFrameFlush()
    const reconnectTimer = get().backendReconnectTimer
    if (reconnectTimer) {
      window.clearTimeout(reconnectTimer)
      set({ backendReconnectTimer: null })
    }
    let configLoaded = false
    let picoProbeStarted = false
    const configurePicoWhenReady = () => {
      if (!configLoaded || picoProbeStarted || get().observerMode || get().controlLease.status !== 'active') return
      picoProbeStarted = true
      void get().autoConfigurePicoNetwork().catch((error) => {
        if (!connectionIsCurrent()) return
        set((state) => ({
          logs: appendLog(state.logs, makeLog('WARNING', `PICO network detection failed: ${String(error)}`, '[CAMERA]')),
        }))
      })
    }
    // 网页套接字建立前先拉一次静态配置和硬件概况，首屏不会等到下一帧遥测才有数据。
    void fetchConfig()
      .then((config) => {
        if (!connectionIsCurrent()) return
        set({ config: normalizeConfig(config) })
        configLoaded = true
        configurePicoWhenReady()
      })
      .catch((error) => {
        if (!connectionIsCurrent()) return
        set((state) => ({
          logs: appendLog(state.logs, makeLog('ERROR', `settings fetch failed: ${String(error)}`, '[BACKEND]')),
        }))
      })
    void fetchParameterSnapshots()
      .then((snapshots) => { if (connectionIsCurrent()) set({ parameterSnapshots: snapshots }) })
      .catch((error) => {
        if (!connectionIsCurrent()) return
        set((state) => ({
          logs: appendLog(state.logs, makeLog('WARNING', `snapshots fetch failed: ${String(error)}`, '[BACKEND]')),
        }))
      })
    void fetchHardwareStatus()
      .then((status) => {
        if (!connectionIsCurrent()) return
        set((state) => ({
          diagnostics: diagnosticsFromHardwareStatus(state.diagnostics, status),
          picoConnection: picoConnectionFromHardwareStatus(status) ?? state.picoConnection,
          logs: appendLog(state.logs, makeLog('INFO', 'Real hardware status probe completed', '[BACKEND]')),
        }))
      })
      .catch((error) => {
        if (!connectionIsCurrent()) return
        set((state) => ({
          logs: appendLog(state.logs, makeLog('ERROR', `hardware status fetch failed: ${String(error)}`, '[BACKEND]')),
        }))
      })
    let ws: WebSocket
    try {
      const target = new URL(wsUrl)
      if (backendObserverMode) target.searchParams.set('mode', 'observe')
      else target.searchParams.delete('mode')
      ws = new WebSocket(target.toString())
    } catch (error) {
      backendConnectionGeneration += 1
      stopBackendStaleWatchdog()
      removeBackendVisibilityFlush()
      set((state) => ({
        frame: { ...state.frame, wsOk: false },
        telemetryLink: { state: 'offline', lastFrameReceivedAt: state.telemetryLink.lastFrameReceivedAt },
        logs: appendLog(state.logs, makeLog('ERROR', `Backend WebSocket 创建失败：${String(error)}`, '[BACKEND]')),
      }))
      return
    }
    backendLeaseSession?.dispose()
    let transportRestartReason: string | null = null
    const leaseSession = createControlLeaseSession({
      isCurrent: () => connectionIsCurrent() && get().backendWs === ws,
      close: (reason, restartRequired) => {
        if (restartRequired) transportRestartReason = reason
        try {
          set((state) => ({ logs: appendLog(state.logs, makeLog('WARNING', `安全租约关闭连接：${reason}`, '[SAFETY]')) }))
        } finally {
          ws.close()
        }
      },
      publish: (controlLease) => {
        if (!connectionIsCurrent() || get().backendWs !== ws) return
        const invalidated = get().controlLease.status === 'active' && controlLease.status !== 'active'
        set((state) => ({ controlLease,
          ...(invalidated ? { controlSafety: interruptedControlSafety(state.controlSafety), autoRunning: false,
            clutchActive: false, manualControl: { ...state.manualControl, replayingMemoryId: null, recording: false } } : {}),
        }))
        configurePicoWhenReady()
        if (invalidated) motionCommands.invalidate('执行侧安全租约失效，未获得执行确认')
      },
    })
    backendLeaseSession = leaseSession
    if (backendObserverMode) {
      leaseSession.dispose()
      set({ controlLease: { ...initialControlLease(), reason: '只读观察模式，未申请控制权' } })
    }
    ws.onopen = () => {
      if (get().backendWs !== ws) return
      set((state) => ({
        backendReconnectAttempts: 0,
        telemetryLink: { state: 'connecting', lastFrameReceivedAt: state.telemetryLink.lastFrameReceivedAt },
        logs: appendLog(state.logs, makeLog('INFO', `Backend WebSocket connected: ${wsUrl}`, '[BACKEND]')),
      }))
    }
    ws.onmessage = (event) => {
      if (get().backendWs !== ws || !connectionIsCurrent()) return
      let telemetryMessage = false
      try {
        const message: unknown = JSON.parse(String(event.data))
        if (!isWireRecord(message)) throw new Error('WebSocket 消息格式无效')
        if (leaseSession.receive(message)) return
        if (message.type === 'record_status' && isWireRecord(message.data)
          && message.data.active === true && message.data.recording === false && message.data.safetyInterrupted === true) {
          const status = message.data as RecordStatusApi
          set((state) => ['idle', 'recording', 'interrupted'].includes(state.recordSession.phase) ? {
            recording: false,
            recordSession: recordSessionFromStatus(state, status, state.recordSession.datasetName, state.recordSession.task),
          } : {})
          return
        }
        if (message.type === 'telemetry') {
          telemetryMessage = true
          if (wireFrameIsLatched(message.data) && !get().controlSafety.emergencyRequested) {
            persistEmergencyIntent(true)
            set((state) => ({
              controlSafety: { ...initialControlSafety(), generation: state.controlSafety.generation + 1, emergencyRequested: true },
              autoRunning: false,
              clutchActive: false,
              manualControl: { ...state.manualControl, replayingMemoryId: null, recording: false },
              gripperCommand: {
                left: { ...initialGripperCommandProgress(), requestId: ++_gripperCommandIdSeq },
                right: { ...initialGripperCommandProgress(), requestId: ++_gripperCommandIdSeq },
              },
            }))
          }
          const frame = parseTelemetryFrame(message.data)
          backendSafetyFrameSequence += 1
          lastBackendFrameReceivedAt = Date.now()
          motionCommands.receiveFrame(frame)
          enqueueBackendFrame(set, get, frame)
          // 说明当前代码块的功能用途。
          return
        }
        if (message.type === 'log') {
          const entry = parseLogEntry(message.data)
          set((state) => ({ logs: appendLog(state.logs, entry) }))
          return
        }
        if (message.type === 'config') {
          set({ config: normalizeConfig(message.data as AppConfig) })
        }
      } catch (error) {
        if (telemetryMessage) {
          leaseSession.revoke('遥测数据无效，控制租约已撤销')
          clearPendingBackendFrameFlush()
          set((state) => ({
            frame: { ...state.frame, wsOk: false },
            telemetryLink: { state: 'stale', lastFrameReceivedAt: state.telemetryLink.lastFrameReceivedAt },
            controlSafety: interruptedControlSafety(state.controlSafety),
          }))
          motionCommands.invalidate('遥测数据无效，未获得执行确认')
        }
        set((state) => ({
          logs: appendLog(state.logs, makeLog('WARNING', `backend ws message ignored: ${String(error)}`, '[BACKEND]')),
        }))
      }
    }
    ws.onerror = () => {
      if (get().backendWs !== ws) return
      leaseSession.dispose()
      backendConnectionGeneration += 1
      clearPendingBackendFrameFlush()
      set((state) => ({
        frame: { ...state.frame, wsOk: false },
        telemetryLink: { state: 'offline', lastFrameReceivedAt: state.telemetryLink.lastFrameReceivedAt },
        logs: appendLog(state.logs, makeLog('ERROR', 'Backend WebSocket error', '[BACKEND]')),
        controlSafety: interruptedControlSafety(state.controlSafety),
        controlLease: { ...initialControlLease(), status: 'expired', reason: '连接错误，控制租约已撤销' },
      }))
      motionCommands.invalidate('遥测断连，未获得执行确认')
    }
    ws.onclose = (event) => {
      if (get().backendWs !== ws) {
        return
      }
      leaseSession.dispose()
      backendConnectionGeneration += 1
      clearPendingBackendFrameFlush()
      motionCommands.invalidate('遥测断连，未获得执行确认')
      if (event.code === 1008 || transportRestartReason !== null) {
        set((state) => ({
          backendWs: null,
          backendReconnectTimer: null,
          controlSafety: interruptedControlSafety(state.controlSafety),
          controlLease: { ...initialControlLease(), status: 'expired', reason: transportRestartReason ?? '另一页面持有控制权；可切换到观察模式，或稍后显式重连' },
          frame: { ...state.frame, wsOk: false },
          telemetryLink: { state: 'offline', lastFrameReceivedAt: state.telemetryLink.lastFrameReceivedAt },
        }))
        return
      }
      const attempts = get().backendReconnectAttempts + 1
      // 指数退避重连，避免后端重启时前端持续打满连接请求。
      const delayMs = Math.min(1000 * 2 ** Math.min(attempts - 1, 4), 15000)
      const reconnectTimer = window.setTimeout(() => {
        set({ backendReconnectTimer: null })
        get().startBackend()
      }, delayMs)
      set((state) => ({
        backendWs: null,
        backendReconnectTimer: reconnectTimer,
        backendReconnectAttempts: attempts,
        controlSafety: interruptedControlSafety(state.controlSafety),
        controlLease: { ...initialControlLease(), status: 'expired', reason: '连接断开，控制租约已撤销' },
        frame: { ...state.frame, wsOk: false },
        telemetryLink: { state: 'offline', lastFrameReceivedAt: state.telemetryLink.lastFrameReceivedAt },
        logs: appendLog(
          state.logs,
          makeLog(
            'WARNING',
            `Backend WebSocket closed; reconnecting in ${(delayMs / 1000).toFixed(0)}s (code=${event.code})`,
            '[BACKEND]',
          ),
        ),
      }))
    }
    set({ backendWs: ws })
  },

/** 停止对应流程。 */
stopBackend: () => {
    backendLeaseSession?.dispose()
    backendLeaseSession = null
    backendConnectionGeneration += 1
    const ws = get().backendWs
    // 先停止传输，再通知显示订阅；显示层抛错也不能保持旧租约续租。
    if (ws) {
      ws.onopen = null
      ws.onmessage = null
      ws.onerror = null
      ws.onclose = null
      ws.close()
    }
    const timer = get().backendReconnectTimer
    if (timer) window.clearTimeout(timer)
    stopBackendStaleWatchdog()
    removeBackendVisibilityFlush()
    clearPendingBackendFrameFlush()
    set((state) => ({
      backendWs: null,
      backendReconnectTimer: null,
      backendReconnectAttempts: 0,
      telemetryLink: { state: 'offline', lastFrameReceivedAt: state.telemetryLink.lastFrameReceivedAt },
      controlSafety: interruptedControlSafety(state.controlSafety),
      controlLease: { ...initialControlLease(get().controlLease.required), status: 'expired', reason: '连接已停止，控制租约已撤销' },
    }))
    motionCommands.invalidate('遥测已停止，未获得执行确认')
  },

/** 设置当前流程的对应状态。 */
setLogPanelOpen: (open) => set({ logPanelOpen: open }),

/** 启动对应流程。 */
startRecording: () =>
    set((state) => ({
      recording: true,
      logs: appendLog(state.logs, makeLog('INFO', 'Record session started', '[LEROBOT]')),
    })),

/** 停止对应流程。 */
pauseRecording: () =>
    set((state) => ({
      recording: false,
      logs: appendLog(state.logs, makeLog('INFO', 'Record session paused', '[LEROBOT]')),
    })),

/** 描述当前方法的功能边界。 */
saveEpisode: () =>
    set((state) => {
      const nextEpisode = state.episodeCount + 1
      const report = makeQualityReport(state.episodeCount, Math.max(state.frameCount, 1))
      return {
        recording: false,
        episodeCount: nextEpisode,
        frameCount: 0,
        qualityReport: report,
        logs: appendLog(state.logs, makeLog('INFO', `Episode #${state.episodeCount} saved`, '[LEROBOT]')),
      }
    }),

/** 删除对应数据并同步界面状态。 */
discardEpisode: () =>
    set((state) => ({
      recording: false,
      frameCount: 0,
      logs: appendLog(state.logs, makeLog('WARNING', 'Current episode discarded', '[LEROBOT]')),
    })),

/** 设置当前流程的对应状态。 */
setRecordDatasetName: (name) =>
    set((state) => ({
      recordSession: {
        ...state.recordSession,
        datasetName: name,
        ...(name !== state.recordSession.datasetName ? { currentEpisode: 0, savedEpisodes: 0, sessionSavedEpisodes: 0 } : {}),
      },
    })),

/** 设置当前流程的对应状态。 */
setRecordParticipation: (participation) => set((state) => state.recordSession.phase === 'idle' ? ({ recordSession: { ...state.recordSession, participation, resetRequiredSides: participation.arms.map((side) => side === 'left' ? 'right' : 'left') } }) : {}),

setRecordTask: (task) =>
    set((state) => ({
      recordSession: {
        ...state.recordSession,
        task,
      },
    })),

/** 设置当前流程的对应状态。 */
setRecordTargetEpisodes: (n) =>
    set((state) => ({
      recordSession: {
        ...state.recordSession,
        targetEpisodes: Math.max(1, Math.round(n)),
      },
    })),

/** 设置当前流程的对应状态。 */
setRecordEpisodeTimes: (episodeS, resetS) =>
    set((state) => ({
      recordSession: {
        ...state.recordSession,
        episodeTimeS: Math.max(1, episodeS),
        resetTimeS: Math.max(0, resetS),
      },
    })),

/** 启动对应流程。 */
startRecordSession: (datasetName, task) => {
    if (rejectUnsafeControl(get, set)) return
    const generation = get().controlSafety.generation
    if (recordSessionStartInFlight || get().recordSession.phase !== 'idle') {
      set((state) => ({
        logs: appendLog(state.logs, makeLog('WARNING', 'record session start ignored: start is already pending', '[LEROBOT]')),
      }))
      return
    }
    recordSessionStartInFlight = true
    finishRecordSessionAfterReview = false
    const nextDatasetName = datasetName.trim() || initialRecordSession.datasetName
    set((state) => ({
      recording: false,
      frameCount: 0,
      recordSession: {
        ...state.recordSession,
        datasetName: nextDatasetName,
        startError: null,
        task,
        latestQualityReport: null,
        phase: 'starting',
        phaseStartedAt: null,
        recorderFps: 0,
        recorderFrameCount: 0,
        recorderLateFrames: 0,
        recorderElapsedS: 0,
        recorderTotalS: -1,
        resetPending: false,
        resetReturnedSides: [],
        resetReady: false,
        returnOriginInFlight: false,
      },
      logs: appendLog(state.logs, makeLog('INFO', `录制采集会话启动中：${nextDatasetName}`, '[LEROBOT]')),
    }))
    void (async () => {
      const status = await fetchRecordStatus().catch(() => null)
      assertControlGeneration(get, generation)
      if (status?.active && status.safetyInterrupted) {
        set((state) => ({
          recording: false,
          recordSession: recordSessionFromStatus(state, status, nextDatasetName, task),
          logs: appendLog(state.logs, makeLog('WARNING', '存在中断片段，请先保存或丢弃；未自动结束旧会话', '[LEROBOT]')),
        }))
        return
      }
      if (status?.active) {
        set((state) => ({
          logs: appendLog(
            state.logs,
            makeLog('WARNING', 'backend still had an active record session; finalizing it before starting a new one', '[LEROBOT]'),
          ),
        }))
        await finishRecordSessionApi()
      }
      await queueSettingsWrite(async (_, draft) => publishSavedConfig(normalizeConfig(await putConfig(draft))))
      assertControlGeneration(get, generation)
      const createResponse = await createRecordSessionApi(nextDatasetName, task, get().recordSession.participation)
      assertControlGeneration(get, generation)
      set((state) => {
        const now = Date.now()
        const backendStatus = createResponse.data ?? {}
        const nextSession = recordSessionFromStatus(state, backendStatus, nextDatasetName, task, now)
        return {
          recording: true,
          frameCount: 0,
          recordSession: nextSession,
          logs: appendLog(state.logs, makeLog('INFO', `录制采集会话已开始：${nextSession.datasetName}`, '[LEROBOT]')),
        }
      })
    })()
      .catch(async (error) => {
        if (get().controlSafety.generation !== generation || controlSafetyBlockReason(get(), !mockMode)) {
          set((state) => ({ recording: false, recordSession: { ...state.recordSession, phase: 'idle' } }))
          return
        }
        const backendStatus = await fetchRecordStatus().catch(() => null)
        if (get().controlSafety.generation !== generation || controlSafetyBlockReason(get(), !mockMode)) return
        if (backendStatus?.recording) {
          set((state) => {
            const nextSession = recordSessionFromStatus(state, backendStatus, nextDatasetName, task)
            return {
              recording: true,
              frameCount: 0,
              recordSession: nextSession,
              logs: appendLog(
                state.logs,
                makeLog('WARNING', `record session start reported conflict; synced active backend session: ${String(error)}`, '[LEROBOT]'),
              ),
            }
          })
          return
        }
        set((state) => ({
          recording: false,
          recordSession: {
            ...state.recordSession,
            phase: 'idle',
            startError: error instanceof Error ? error.message : String(error),
            phaseStartedAt: null,
            recorderFps: 0,
            recorderFrameCount: 0,
            recorderLateFrames: 0,
            recorderElapsedS: 0,
            recorderTotalS: -1,
          },
          logs: appendLog(state.logs, makeLog('ERROR', `record session start failed: ${String(error)}`, '[LEROBOT]')),
        }))
      })
      .finally(() => {
        recordSessionStartInFlight = false
      })
  },

/** 描述当前方法的功能边界。 */
saveRecordEpisode: () => {
    let pendingReport: RecordQualityReport | null = null
    set((state) => {
      if (state.recordSession.phase !== 'recording' && state.recordSession.phase !== 'interrupted') return state
      pendingReport = makeRecordQualityReport(state)
      const report = pendingReport
      return {
        recording: false,
        recordSession: {
          ...state.recordSession,
          phase: 'saving',
          phaseStartedAt: Date.now(),
          recorderElapsedS: 0,
          recorderTotalS: -1,
          latestQualityReport: null,
        },
        logs: appendLog(state.logs, makeLog('INFO', `Episode #${report.index} save started; waiting for LeRobot files`, '[LEROBOT]')),
      }
    })
    if (!pendingReport) return
    const reportSnapshot = pendingReport

    void saveRecordEpisodeApi()
      .then((payload) => {
        set((state) => {
          if (state.recordSession.phase !== 'saving') return state
          const report = reportFromSavedEpisode(reportSnapshot, payload.data?.episode)
          const progress = recordProgressFromStatus({
            ...state.recordSession,
            savedEpisodes: state.recordSession.savedEpisodes + 1,
            sessionSavedEpisodes: state.recordSession.sessionSavedEpisodes + 1,
            currentEpisode: report.index + 1,
          }, payload.data?.status ?? {})
          return {
            recording: false,
            recordSession: {
              ...state.recordSession,
              ...progress,
              latestQualityReport: report,
              phase: 'reviewing',
              phaseStartedAt: Date.now(),
              recorderElapsedS: 0,
              recorderTotalS: -1,
              resetPending: true,
              resetRequiredSides: defaultRecordResetRequiredSides,
              resetReturnedSides: [],
              resetReady: false,
              episodeHistory: [report, ...state.recordSession.episodeHistory].slice(0, 20),
            },
            logs: appendLog(state.logs, makeLog('INFO', `Episode #${report.index} save completed; quality report ready`, '[LEROBOT]')),
          }
        })
        if (finishRecordSessionAfterReview) {
          set((state) => ({
            logs: appendLog(state.logs, makeLog('WARNING', 'record session finish is waiting for quality report acceptance', '[LEROBOT]')),
          }))
        }
      })
      .catch(async (error) => {
        const backendStatus = await fetchRecordStatus().catch(() => null)
        set((state) => {
          if (state.recordSession.phase !== 'saving') {
            return {
              recording: false,
              logs: appendLog(state.logs, makeLog('ERROR', `record episode save failed: ${String(error)}`, '[LEROBOT]')),
            }
          }
          const backendRecording = Boolean(backendStatus?.recording)
          const backendActive = Boolean(backendStatus?.active)
          return {
            recording: backendRecording,
            recordSession: {
              ...state.recordSession,
              phase: backendRecording ? 'recording' : backendActive ? 'resetting' : 'idle',
              phaseStartedAt: backendRecording || backendActive ? Date.now() : null,
              recorderFps: backendRecording ? state.recordSession.recorderFps : 0,
              recorderFrameCount: backendRecording ? state.recordSession.recorderFrameCount : 0,
              recorderLateFrames: backendRecording ? state.recordSession.recorderLateFrames : 0,
              recorderElapsedS: 0,
              recorderTotalS: backendRecording
                ? state.recordSession.episodeTimeS
                : backendActive
                  ? state.recordSession.resetTimeS
                  : -1,
              latestQualityReport: null,
              resetPending: backendActive ? Boolean(backendStatus?.resetPending ?? true) : false,
              resetRequiredSides: normalizedRecordResetSides(
                backendStatus?.resetRequiredSides,
                defaultRecordResetRequiredSides,
              ),
              resetReturnedSides: normalizedRecordResetSides(backendStatus?.resetReturnedSides, []),
              resetReady: backendActive ? Boolean(backendStatus?.resetReady) : false,
            },
            logs: appendLog(state.logs, makeLog('ERROR', `record episode save failed: ${String(error)}`, '[LEROBOT]')),
          }
        })
        // 保存失败时保留会话，不能继续 finalize 丢弃待处理片段。
        finishRecordSessionAfterReview = false
      })
  },

/** 删除对应数据并同步界面状态。 */
discardRecordEpisode: () => {
    const session = get().recordSession
    if (!['recording', 'interrupted', 'reviewing'].includes(session.phase)) return
    const discardingSavedEpisode = session.latestQualityReport !== null
    const record = makeDiscardedEpisodeRecord(session)
    set((state) => ({ recording: false, recordSession: { ...state.recordSession,
      phase: 'discarding', phaseStartedAt: Date.now(), resetPending: false, resetReady: false } }))
    void discardRecordEpisodeApi().then((payload) => set((state) => {
      if (state.recordSession.phase !== 'discarding') return state
      return {
        recording: false,
        recordSession: {
          ...state.recordSession,
          ...recordProgressFromStatus({
            ...state.recordSession,
            savedEpisodes: Math.max(0, state.recordSession.savedEpisodes - (discardingSavedEpisode ? 1 : 0)),
            sessionSavedEpisodes: Math.max(0, state.recordSession.sessionSavedEpisodes - (discardingSavedEpisode ? 1 : 0)),
          }, payload.data ?? {}),
          phase: 'resetting',
          phaseStartedAt: Date.now(),
          recorderFps: 0,
          recorderFrameCount: 0,
          recorderLateFrames: 0,
          recorderElapsedS: 0,
          recorderTotalS: state.recordSession.resetTimeS,
          latestQualityReport: null,
          resetPending: true,
          resetRequiredSides: defaultRecordResetRequiredSides,
          resetReturnedSides: [],
          resetReady: false,
          episodeHistory: [record, ...state.recordSession.episodeHistory.filter((item) => item.index !== record.index)].slice(0, 20),
        },
        logs: appendLog(state.logs, makeLog('WARNING', `Episode #${record.index} 已丢弃，等待复位`, '[LEROBOT]')),
      }
    })).catch((error) => {
      set((state) => ({
        recordSession: state.recordSession.phase === 'discarding'
          ? { ...state.recordSession, phase: discardingSavedEpisode ? 'reviewing' : 'interrupted', resetPending: false, resetReady: false }
          : state.recordSession,
        logs: appendLog(state.logs, makeLog('ERROR', `record episode discard failed; pending review: ${String(error)}`, '[LEROBOT]')),
      }))
    })
  },

/** 描述当前方法的功能边界。 */
acceptRecordQualityReport: () => {
    let shouldFinish = false
    set((state) => {
      if (!state.recordSession.latestQualityReport) return state
      shouldFinish = finishRecordSessionAfterReview
      if (shouldFinish) {
        return {
          recordSession: {
            ...state.recordSession,
            latestQualityReport: null,
          },
          logs: appendLog(state.logs, makeLog('INFO', '质量报告已接受，结束录制会话', '[LEROBOT]')),
        }
      }
      return {
        recordSession: {
          ...state.recordSession,
          latestQualityReport: null,
          phase: 'resetting',
          phaseStartedAt: Date.now(),
          recorderFps: 0,
          recorderElapsedS: 0,
          recorderTotalS: state.recordSession.resetTimeS,
          resetPending: true,
        },
        logs: appendLog(state.logs, makeLog('INFO', '质量报告已接受，进入复位等待', '[LEROBOT]')),
      }
    })
    if (shouldFinish) finishRecordSessionNow(set)
  },

/** 描述当前方法的功能边界。 */
rejectRecordQualityReport: () => {
    if (get().recordSession.phase !== 'reviewing' || !get().recordSession.latestQualityReport) return
    finishRecordSessionAfterReview = false
    get().discardRecordEpisode()
  },

/** 描述当前方法的功能边界。 */
finishRecordSession: () => {
    const phase = get().recordSession.phase
    if (phase === 'discarding') return
    if (phase === 'recording' || phase === 'interrupted') {
      finishRecordSessionAfterReview = true
      get().saveRecordEpisode()
      return
    }
    if (phase === 'saving' || phase === 'reviewing') {
      finishRecordSessionAfterReview = true
      set((state) => ({
        logs: appendLog(state.logs, makeLog('WARNING', 'record session finish queued until quality report is accepted', '[LEROBOT]')),
      }))
      return
    }
    finishRecordSessionNow(set)
  },

/** 描述当前方法的功能边界。 */
skipRecordReset: () => {
    if (rejectUnsafeControl(get, set)) return
    const generation = get().controlSafety.generation
    if (recordResetSkipInFlight) {
      set((state) => ({
        logs: appendLog(state.logs, makeLog('WARNING', 'record reset skip ignored: request is already pending', '[LEROBOT]')),
      }))
      return
    }
    const session = get().recordSession
    if (session.phase !== 'resetting') {
      set((state) => ({
        logs: appendLog(state.logs, makeLog('WARNING', 'record reset skip ignored: reset is not pending', '[LEROBOT]')),
      }))
      return
    }
    if (!session.resetReady || session.returnOriginInFlight) {
      set((state) => ({
        logs: appendLog(state.logs, makeLog('WARNING', 'record reset skip ignored: work origin is not ready', '[LEROBOT]')),
      }))
      return
    }
    recordResetSkipInFlight = true
    set((state) => ({ recordSession: { ...state.recordSession, startError: null } }))
    void skipRecordResetApi()
      .then((payload) => {
        assertControlGeneration(get, generation)
        const status = payload && typeof payload === 'object' && 'data' in payload ? payload.data as RecordStatusApi : {}
        set((state) => ({
          recording: true,
          recordSession: {
            ...state.recordSession,
            ...recordProgressFromStatus(state.recordSession, status),
            phase: 'recording',
            phaseStartedAt: Date.now(),
            recorderFps: typeof status.fps === 'number' ? status.fps : 30,
            recorderFrameCount: 0,
            recorderLateFrames: 0,
            recorderElapsedS: 0,
            recorderTotalS: state.recordSession.episodeTimeS,
            resetPending: false,
            resetReturnedSides: [],
            resetReady: false,
          },
          logs: appendLog(state.logs, makeLog('INFO', '已跳过复位，开始下一条录制', '[LEROBOT]')),
        }))
      })
      .catch((error) => {
        // 只写日志时按钮看起来"没反应"；把后端拒绝原因留在复位面板上。
        set((state) => ({
          recording: false,
          recordSession: { ...state.recordSession, startError: error instanceof Error ? error.message : String(error) },
          logs: appendLog(state.logs, makeLog('ERROR', `record reset skip failed: ${String(error)}`, '[LEROBOT]')),
        }))
      })
      .finally(() => {
        recordResetSkipInFlight = false
      })
  },

/** 发送或封装对应的后端命令。 */
tareRecordForceSensors: () => {
    void tareForceSensorsApi().then(() => {
      set((state) => ({
        recordSession: { ...state.recordSession, forceTareActive: true },
        logs: appendLog(state.logs, makeLog('INFO', '力觉 Tare 请求已接受，等待传感器反馈', '[FORCE]')),
      }))
    }).catch((error) => {
      set((state) => ({ logs: appendLog(state.logs, makeLog('ERROR', `力觉 Tare 失败：${String(error)}`, '[FORCE]')) }))
    })
  },

/** 发送或封装对应的后端命令。 */
toggleRecordClutch: () => {
    if (rejectUnsafeControl(get, set)) return
    const generation = get().controlSafety.generation
    void toggleClutchApi().then(() => {
      assertControlGeneration(get, generation)
      set((state) => ({
        clutchActive: !state.clutchActive,
        logs: appendLog(state.logs, makeLog('INFO', `离合器${state.clutchActive ? '释放' : '切换'}`, '[HAL]')),
      }))
    }).catch((error) => {
      set((state) => ({ logs: appendLog(state.logs, makeLog('ERROR', `离合请求失败：${String(error)}`, '[HAL]')) }))
    })
  },

/** 设置当前流程的对应状态。 */
setRecordSpeedMode: (mode) => {
    void setRecordSpeedModeApi(mode).catch((error) => {
      set((state) => ({ logs: appendLog(state.logs, makeLog('ERROR', `速度请求失败：${String(error)}`, '[HAL]')) }))
    })
    set((state) => ({
      manualControl: {
        ...state.manualControl,
        speedMode: mode,
      },
      recordSession: {
        ...state.recordSession,
        speedMode: mode,
      },
      logs: appendLog(state.logs, makeLog('INFO', `遥操作速度切换为 ${speedModeText(mode)}`, '[HAL]')),
    }))
  },

/** 发送或封装对应的后端命令。 */
homeRecordArms: () => {
    if (rejectRecordingOriginReturn(get, set)) return
    if (rejectUnsafeControl(get, set)) return
    const generation = get().controlSafety.generation
    if (recordMotionOriginInFlight) {
      set((state) => ({
        logs: appendLog(state.logs, makeLog('WARNING', 'record arms return-to-work-origin ignored: request is already pending', '[HAL]')),
      }))
      return
    }
    const snapshot = get()
    const requiredSides: RecordResetSide[] = snapshot.recordSession.participation
      ? snapshot.recordSession.participation.arms.map((side) => side === 'left' ? 'right' : 'left')
      : normalizedRecordResetSides(snapshot.recordSession.resetRequiredSides, defaultRecordResetRequiredSides)
    const blockedSide = requiredSides.find(
      (side) => !motionSideReturnOriginReady(side, snapshot.frame.motionEnabled, snapshot.frame.motionAxisEnabled),
    )
    if (blockedSide) {
      set((state) => ({
        logs: appendLog(state.logs, makeLog('WARNING', `${blockedSide} slave arm return-to-work-origin ignored: motion side is disabled`, '[HAL]')),
      }))
      return
    }
    recordMotionOriginInFlight = true
    set((state) => ({
      recordSession: {
        ...state.recordSession,
        returnOriginInFlight: true,
      },
    }))
    void (async () => {
      try {
        for (const side of requiredSides) {
          assertControlGeneration(get, generation)
          await returnMotionOriginSideApi(side)
        }
        assertControlGeneration(get, generation)
        set((state) => ({
          manualControl: {
            ...state.manualControl,
            axisOffsets: {},
          },
          recordSession: requiredSides.reduce(
            (session, side) => ({
              ...session,
              ...returnedRecordResetState(session, side),
            }),
            state.recordSession,
          ),
          logs: appendLog(state.logs, makeLog('INFO', 'record arms returned to work origin', '[HAL]')),
        }))
      } catch (error) {
        set((state) => ({
          logs: appendLog(state.logs, makeLog('ERROR', `record arms return-to-work-origin failed: ${String(error)}`, '[HAL]')),
        }))
      } finally {
        recordMotionOriginInFlight = false
        set((state) => ({
          recordSession: {
            ...state.recordSession,
            returnOriginInFlight: false,
          },
        }))
      }
    })()
  },

/** 描述当前方法的功能边界。 */
returnRecordMotionOrigin: async (side) => {
    if (rejectRecordingOriginReturn(get, set)) return
    if (rejectUnsafeControl(get, set)) return
    const generation = get().controlSafety.generation
    const operatorLabel = operatorSideLabel(operatorSideForHardwareSide(side))
    if (recordMotionOriginInFlight) {
      set((state) => ({
        logs: appendLog(state.logs, makeLog('WARNING', `${operatorLabel} slave arm return-to-work-origin ignored: request is already pending`, '[HAL]')),
      }))
      return
    }
    const frame = get().frame
    if (!motionSideReturnOriginReady(side, frame.motionEnabled, frame.motionAxisEnabled)) {
      set((state) => ({
        logs: appendLog(state.logs, makeLog('WARNING', `${operatorLabel} slave arm return-to-work-origin ignored: motion side is disabled`, '[HAL]')),
      }))
      return
    }
    recordMotionOriginInFlight = true
    set((state) => ({
      recordSession: {
        ...state.recordSession,
        returnOriginInFlight: true,
      },
    }))
    try {
      await returnMotionOriginSideApi(side)
      assertControlGeneration(get, generation)
      set((state) => ({
        recordSession: {
          ...state.recordSession,
          ...returnedRecordResetState(state.recordSession, side),
        },
        logs: appendLog(state.logs, makeLog('INFO', `${operatorLabel} slave arm returned to work origin`, '[HAL]')),
      }))
    } catch (error) {
      set((state) => ({
        logs: appendLog(state.logs, makeLog('ERROR', `${operatorLabel} slave arm return-to-work-origin failed: ${String(error)}`, '[HAL]')),
      }))
    } finally {
      recordMotionOriginInFlight = false
      set((state) => ({
        recordSession: {
          ...state.recordSession,
          returnOriginInFlight: false,
        },
      }))
    }
  },

/** 鎻忚堪褰撳墠鏂规硶鐨勫姛鑳借竟鐣屻€?*/
triggerEmergencyStop: () => {
    const generation = get().controlSafety.generation + 1
    // 先发急停并接住失败；显示订阅或存储异常不能使硬件请求根本没有发送。
    void safetyRequestWithDeadline(emergencyStopApi()).then(() => {
      if (get().controlSafety.generation !== generation) return
      set((state) => ({
        controlSafety: { ...state.controlSafety, emergencyPending: false },
        logs: appendLog(state.logs, makeLog('WARNING', '急停请求已返回；保持保护，核查硬件反馈后再确认安全态', '[SAFETY]')),
      }))
    }).catch((error) => {
      if (get().controlSafety.generation !== generation) return
      set((state) => ({
        controlSafety: { ...state.controlSafety, emergencyPending: false, emergencyError: String(error) },
        logs: appendLog(state.logs, makeLog('ERROR', `急停未确认：${String(error)}；请使用实体急停并检查设备`, '[SAFETY]')),
      }))
    })
    persistEmergencyIntent(true)
    set((state) => ({
      controlSafety: { ...initialControlSafety(), generation, emergencyRequested: true, emergencyPending: true },
      recording: false,
      autoRunning: false,
      clutchActive: false,
      manualControl: { ...state.manualControl, replayingMemoryId: null, recording: false },
      gripperCommand: {
        left: { ...initialGripperCommandProgress(), requestId: ++_gripperCommandIdSeq },
        right: { ...initialGripperCommandProgress(), requestId: ++_gripperCommandIdSeq },
      },
      logPanelOpen: true,
      recordSession: {
        ...state.recordSession,
        phase: state.recordSession.phase === 'recording' || state.recordSession.phase === 'interrupted' ? 'interrupted' : state.recordSession.phase === 'starting' ? 'idle' : state.recordSession.phase,
        phaseStartedAt: null,
        recorderFps: 0,
        recorderElapsedS: state.recordSession.recorderElapsedS,
        recorderTotalS: -1,
        resetPending: false,
        resetReturnedSides: [],
        resetReady: false,
        returnOriginInFlight: false,
      },
      logs: appendLog(state.logs, makeLog('ERROR', '操作员请求急停，禁止新运动；尚未确认硬件停止', '[SAFETY]')),
    }))
    motionCommands.blockEnabling('操作员请求急停，使能请求已取消')
  },

/** 删除对应数据并同步界面状态。 */
clearRecordSession: () => {
    recordResetSkipInFlight = false
    set((state) => ({
      recordSession: {
        ...initialRecordSession,
        datasetName: state.recordSession.datasetName,
        task: state.recordSession.task,
        targetEpisodes: state.recordSession.targetEpisodes,
        episodeTimeS: state.recordSession.episodeTimeS,
        resetTimeS: state.recordSession.resetTimeS,
      },
      logs: appendLog(state.logs, makeLog('INFO', '录制采集会话状态已清空', '[LEROBOT]')),
    }))
  },

/** 设置当前流程的对应状态。 */
setClutchActive: (active) =>
    set((state) => ({
      clutchActive: active,
      logs: appendLog(state.logs, makeLog(active ? 'INFO' : 'DEBUG', `Clutch ${active ? 'enabled' : 'released'}`, '[HAL]')),
    })),

/** 设置当前流程的对应状态。 */
setAutoRunning: (running) => {
    if (running && rejectUnsafeControl(get, set)) return
    const requestId = ++autoRequestId
    const generation = get().controlSafety.generation
    if (!running) set({ autoRunning: false })
    void (running ? startAutoExecution() : stopAutoExecution()).then(() => {
      if (requestId !== autoRequestId) return
      if (running) assertControlGeneration(get, generation)
      set((state) => ({
        autoRunning: running,
        logs: appendLog(state.logs, makeLog(running ? 'INFO' : 'WARNING', running ? 'Auto policy loop started' : 'Auto policy loop stopped', '[POLICY]')),
      }))
    }).catch((error) => {
      if (requestId !== autoRequestId) return
      set((state) => ({
        autoRunning: false,
        logs: appendLog(state.logs, makeLog('ERROR', `auto command failed: ${String(error)}`, '[POLICY]')),
      }))
    })
  },

/** 设置当前流程的对应状态。 */
setDangerOverride: (danger) => {
    if (!mockMode) return
    set((state) => ({
      dangerOverride: danger,
      frame: {
        ...state.frame,
        dangerIndex: danger ?? state.frame.dangerIndex,
      },
    }))
  },

/** 应用对应配置或状态。 */
acknowledgeSafety: () => {
    if (!canAcknowledgeControlSafety(get())) return
    const generation = get().controlSafety.generation
    set((state) => ({ controlSafety: { ...state.controlSafety, acknowledging: true, emergencyError: null } }))
    void safetyRequestWithDeadline(acknowledgeSafetyApi())
      .then(() => {
        if (get().controlSafety.generation !== generation) return
        const acknowledgeAfterFrame = backendSafetyFrameSequence
        set((state) => ({
          controlSafety: { ...state.controlSafety, acknowledgeAfterFrame },
          logs: appendLog(state.logs, makeLog('INFO', '安全确认请求已返回，等待新的未锁存反馈；不会自动恢复运动', '[SAFETY]')),
        }))
        setTimeout(() => {
          const safety = get().controlSafety
          if (safety.generation !== generation || !safety.acknowledging || safety.acknowledgeAfterFrame !== acknowledgeAfterFrame) return
          set((state) => ({ controlSafety: { ...state.controlSafety, acknowledging: false, acknowledgeAfterFrame: null,
            emergencyError: '未获得安全解除反馈，请检查硬件后重试确认' } }))
        }, 5_000)
      })
      .catch((error) => {
        if (get().controlSafety.generation !== generation) return
        set((state) => ({
          controlSafety: { ...state.controlSafety, acknowledging: false, acknowledgeAfterFrame: null, emergencyError: String(error) },
          logs: appendLog(state.logs, makeLog('ERROR', `safety acknowledge failed: ${String(error)}`, '[SAFETY]')),
        }))
      })
  },

/** 描述当前方法的功能边界。 */
injectLog: (level, msg, channel) =>
    set((state) => ({
      logs: appendLog(state.logs, makeLog(level, msg, channel)),
    })),

/** 发送或封装对应的后端命令。 */
sendBackendCommandLog: (level, msg, channel) => {
    if (!mockMode) {
      void sendSettingsLogCommand(channel ?? '[BACKEND]', msg, level).catch((error) => {
        set((state) => ({
          logs: appendLog(state.logs, makeLog('ERROR', `settings log command failed: ${String(error)}`, '[BACKEND]')),
        }))
      })
      return
    }
    set((state) => ({
      logs: appendLog(state.logs, makeLog(level, `${msg} · test fixture`, channel)),
    }))
  },

 /** 从后端读取对应数据。 */
 refreshHardwareStatus: async () => {
    try {
      const status = await fetchHardwareStatus()
      set((state) => ({
        diagnostics: diagnosticsFromHardwareStatus(state.diagnostics, status),
        picoConnection: picoConnectionFromHardwareStatus(status) ?? state.picoConnection,
        logs: appendLog(state.logs, makeLog('INFO', 'Real hardware status probe completed', '[BACKEND]')),
      }))
    } catch (error) {
      set((state) => ({
        logs: appendLog(state.logs, makeLog('ERROR', `hardware status fetch failed: ${String(error)}`, '[BACKEND]')),
      }))
    }
  },

 /** 描述当前方法的功能边界。 */
 runDiagnostics: async () => {
    set((state) => ({
      diagnostics: state.diagnostics.map((item) => ({ ...item, status: item.status === 'pending' ? 'checking' : item.status })),
    }))
    await new Promise((resolve) => window.setTimeout(resolve, 600))
    set((state) => ({
      diagnostics: state.diagnostics.map((item) => {
        if (!item.suspect) return { ...item, status: 'ok' }
        if (item.key.includes('ati')) return { ...item, status: 'warn' }
        return { ...item, status: 'pending' }
      }),
      logs: appendLog(state.logs, makeLog('INFO', 'Diagnostics completed with backend hardware markers', '[BACKEND]')),
    }))
  },

 /** 设置当前流程的对应状态。 */
 setPicoConnectionStatus: (state, message) => {
    set({ picoConnection: { state, message, checkedAt: Date.now() } })
  },

/** Detect the active PC network path and accept the config already persisted by the backend. */
autoConfigurePicoNetwork: async (picoIp) => {
    if (get().observerMode) throw new Error('观察模式不能修改 PICO 网络配置')
    const connectionGeneration = backendConnectionGeneration
    const requestedPicoConfig = get().config.picoVision
    const response = await autoConfigurePicoNetworkApi(picoIp)
    const network = response.data?.network
    const config = response.data?.config
    if (!network || !config) throw new Error('PICO network detection returned an incomplete response')
    if (connectionGeneration !== backendConnectionGeneration || get().config.picoVision !== requestedPicoConfig) return network
    set((state) => ({
      // 网络检测仅拥有 PICO 配置，不能回写旧响应中的运动、相机或存储参数。
      config: { ...state.config, picoVision: normalizeConfig(config).picoVision },
      picoNetworkInfo: network,
      logs: appendLog(
        state.logs,
        makeLog(
          'INFO',
          `PICO network: ${network.interfaceAlias} IF ${network.ifIndex}, ${network.localIp}/${network.prefixLength}`,
          '[CAMERA]',
        ),
      ),
    }))
    return network
  },

/** 描述当前方法的功能边界。 */
updateConfig: (patch, confirmMappingSide) => {
    const before = get().config
    const draft = mergeConfig(before, patch)
    if (mockMode) {
      set({ config: draft })
      return
    }
    const replayLimitsChanged = before.safety.replayTrackingLimitUm !== draft.safety.replayTrackingLimitUm
      || before.safety.replayTrackingLimitDeg !== draft.safety.replayTrackingLimitDeg
    void queueConfigSave((active) => rebaseConfigValue(before, draft, active) as AppConfig, !replayLimitsChanged, confirmMappingSide).catch((error) => {
      set((state) => ({
        configSaveError: error instanceof Error ? error.message : String(error),
        logs: appendLog(state.logs, makeLog('ERROR', `settings save failed: ${String(error)}`, '[BACKEND]')),
      }))
    })
  },

  saveForceAxisSigns: async (side, signs) => {
    const edit = (config: AppConfig) => {
      const force = config.force
      const axisSign = { ...force.axisSign, [side]: signs }
      return { ...config, force: { ...force, axisSign } }
    }
    if (mockMode) {
      const current = get().config
      const next = edit(current)
      if ([0, 2].some((axis) => signs[axis] !== current.force.axisSign[side][axis])) {
        const compliance = current.force.compliance
        next.force.compliance = { ...compliance, enabled: false, [side]: { ...compliance[side], mappingConfirmed: false } }
      }
      set({ config: next })
      return
    }
    await queueConfigSave(edit, false)
  },

/** 描述当前方法的功能边界。 */
saveParameterSnapshot: (scope, name) => {
    if (!mockMode) {
      const config = scope === 'all' ? cloneConfig(get().config) : makeMotionCardSnapshotConfig(get().config, scope)
      void createParameterSnapshotApi(scope, name, config)
        .then((response) => {
          const data = response.data as { snapshots?: ParameterSnapshot[] } | undefined
          if (data?.snapshots) set({ parameterSnapshots: data.snapshots })
        })
        .catch((error) => {
          set((state) => ({
            logs: appendLog(state.logs, makeLog('ERROR', `snapshot save failed: ${String(error)}`, '[BACKEND]')),
          }))
        })
    }
    set((state) => {
      const snapshot: ParameterSnapshot = scope === 'all'
        ? {
            id: `${scope}-${Date.now()}`,
            name,
            createdAt: Date.now(),
            scope,
            config: cloneConfig(state.config),
          }
        : {
            id: `${scope}-${Date.now()}`,
            name,
            createdAt: Date.now(),
            scope,
            config: makeMotionCardSnapshotConfig(state.config, scope),
          }
      const snapshots = [snapshot, ...state.parameterSnapshots].slice(0, 40)
      persistParameterSnapshots(snapshots)
      return {
        parameterSnapshots: snapshots,
        logs: appendLog(state.logs, makeLog('INFO', `${parameterSnapshotScopeLabel(scope)}快照已保存：${name}`, '[BACKEND]')),
      }
    })
  },

/** 应用对应配置或状态。 */
applyParameterSnapshot: (id) => {
    if (!mockMode) {
      void queueSettingsWrite(async () => {
        const response = await applyParameterSnapshotApi(id)
        const data: { config?: AppConfig; snapshots?: ParameterSnapshot[] } | undefined = response.data
        const patch: Partial<TelemetryStore> = {}
        const active = data?.config && normalizeConfig(data.config)
        if (active) patch.config = withPendingConfigEdits(active)
        if (data?.snapshots) patch.parameterSnapshots = data.snapshots
        if (Object.keys(patch).length > 0) set(patch)
        return active
      }).catch((error) => {
        set((state) => ({
          logs: appendLog(state.logs, makeLog('ERROR', `snapshot apply failed: ${String(error)}`, '[BACKEND]')),
        }))
      })
      return
    }
    set((state) => {
      const snapshot = state.parameterSnapshots.find((item) => item.id === id)
      if (!snapshot) return state
      const config = snapshot.scope === 'all'
        ? cloneConfig(snapshot.config)
        : applyMotionCardSnapshotConfig(state.config, snapshot.scope, snapshot.config)
      if (snapshot.scope === 'all') {
        for (const side of ['left', 'right'] as const) {
          const previous = state.config.force.compliance[side]
          const next = config.force.compliance[side]
          if (!previous.mappingConfirmed || next.matrix.some((value, index) => value !== previous.matrix[index])) {
            next.mappingConfirmed = false
            config.force.compliance.enabled = false
          }
        }
      }
      return {
        config,
        logs: appendLog(state.logs, makeLog('INFO', `${parameterSnapshotScopeLabel(snapshot.scope)}快照已应用：${snapshot.name}`, '[BACKEND]')),
      }
    })
  },

/** 删除对应数据并同步界面状态。 */
deleteParameterSnapshot: (id) => {
    if (!mockMode) {
      void deleteParameterSnapshotApi(id)
        .then((response) => {
          const data = response.data as { snapshots?: ParameterSnapshot[] } | undefined
          if (data?.snapshots) set({ parameterSnapshots: data.snapshots })
        })
        .catch((error) => {
          set((state) => ({
            logs: appendLog(state.logs, makeLog('ERROR', `snapshot delete failed: ${String(error)}`, '[BACKEND]')),
          }))
        })
    }
    set((state) => {
      const snapshots = state.parameterSnapshots.filter((item) => item.id !== id)
      persistParameterSnapshots(snapshots)
      return {
        parameterSnapshots: snapshots,
        logs: appendLog(state.logs, makeLog('INFO', '参数快照已删除', '[BACKEND]')),
      }
    })
  },

/** 描述当前方法的功能边界。 */
selectManualAxis: (side, axis) =>
    set((state) => ({
      manualControl: {
        ...state.manualControl,
        selectedSide: side,
        selectedAxis: axis,
      },
    })),

/** 设置当前流程的对应状态。 */
setManualAxisStep: (unit, value) =>
    set((state) => ({
      manualControl: {
        ...state.manualControl,
        [unit === 'um' ? 'axisStepUm' : 'axisStepDeg']: Math.max(0, value),
      },
    })),

/** 设置当前流程的对应状态。 */
setManualSpeedMode: (mode) =>
    set((state) => ({
      manualControl: {
        ...state.manualControl,
        speedMode: mode,
      },
    })),

/** 计算或执行手动控制的对应逻辑。 */
issueManualAxisMove: (side, axis, direction) => {
    if (rejectUnsafeControl(get, set)) return
    const operatorLabel = operatorSideLabel(operatorSideForHardwareSide(side))
    if (!mockMode) {
      const state = get()
      const axisIndex = manualAxisOrder.indexOf(axis)
      // 点击时锁定步长与速度档；随动使能后补发也按按钮上显示的数值执行。
      const rawStep = axisIndex < 3 ? state.manualControl.axisStepUm : state.manualControl.axisStepDeg
      const speedMode = state.manualControl.speedMode
      if (state.frame.motionAxisEnabled?.[side]?.[axisIndex] !== true) {
        autoEnableThenJog(get, set, side, axis, direction, rawStep, speedMode)
        return
      }
      sendManualAxisMove(get, set, side, axis, direction, rawStep, speedMode)
      return
    }
    set((state) => {
      const axisIndex = manualAxisOrder.indexOf(axis)
      if (axisIndex < 0) return state
      const axisKey = manualAxisKeys[axisIndex]
      const unit = axisIndex < 3 ? 'um' : '°'
      const stateIndex = (side === 'left' ? 0 : 6) + axisIndex
      const current = state.frame.jointPositions[stateIndex] ?? 0
      const rawStep = unit === 'um' ? state.manualControl.axisStepUm : state.manualControl.axisStepDeg
      const rawDelta = clampManualAxisStep(state.config, side, axis, rawStep, state.manualControl.speedMode)
      const effectiveDirection = manualAxisEffectiveDirection(side, axisIndex, direction)
      const limits = side === 'left' ? state.config.motion.leftSoftLimits[axisKey] : state.config.motion.rightSoftLimits[axisKey]
      // 说明当前代码块的功能用途。
      const nextPosition = clamp(current + rawDelta * effectiveDirection, limits.min, limits.max)
      const appliedDelta = nextPosition - current
      const offsetKey = `${side}-${axis}`
      const nextManual = {
        ...state.manualControl,
        selectedSide: side,
        selectedAxis: axis,
        axisOffsets: {
          ...state.manualControl.axisOffsets,
          [offsetKey]: (state.manualControl.axisOffsets[offsetKey] ?? 0) + appliedDelta,
        },
      }
      const action: ManualControlAction = {
        id: ++_manualActionIdSeq,
        type: 'arm-axis',
        ts: Date.now(),
        side,
        axis,
        delta: appliedDelta,
        unit,
        speedMode: state.manualControl.speedMode,
        positionAfter: nextPosition,
      }
      const jointPositions = state.frame.jointPositions.map((value, index) => (index === stateIndex ? nextPosition : value))
      return {
        manualControl: appendManualAction(nextManual, action),
        frame: { ...state.frame, jointPositions },
        logs: appendLog(
          state.logs,
            makeLog(
              'INFO',
              `${operatorLabel} ${axis} ${appliedDelta >= 0 ? '+' : ''}${appliedDelta.toFixed(unit === 'um' ? 1 : 3)}${unit} · ${speedModeText(state.manualControl.speedMode)} · test fixture`,
              '[HAL]',
            ),
        ),
      }
    })
  },

/** 计算或执行手动控制的对应逻辑。 */
issueManualGripperMove: (side, command, targetMm, options) => {
    if (command !== 'stop' && command !== 'disable' && command !== 'clear_error' && rejectUnsafeControl(get, set)) return
    const operatorSide = operatorSideForHardwareSide(side)
    const operatorLabel = operatorSideLabel(operatorSide)
    const operatorGripperLabel = operatorSide === 'left' ? '左夹爪' : '右夹爪'
    const gripperRequestId = ++_gripperCommandIdSeq
    const setGripperProgress = (
      phase: GripperCommandProgress['phase'],
      message = '',
      patchCommand: ManualGripperCommand | null = command,
    ) => {
      set((current) => ({
        gripperCommand: {
          ...current.gripperCommand,
          [side]: { phase, command: patchCommand, requestId: gripperRequestId, message },
        },
      }))
    }
    if (!mockMode) {
      const enabledKey = side === 'left' ? 'leftEnabled' : 'rightEnabled'
      const previousEnabled = Boolean(get().config.gripper[enabledKey])
      // 请求启停写入配置标志；命令进度单独跟踪，不把 API 接受写成设备已使能。
      if (command === 'enable' || command === 'disable') {
        set((current) => ({
          config: {
            ...current.config,
            gripper: {
              ...current.config.gripper,
              [enabledKey]: command === 'enable',
            },
          },
        }))
      }
      setGripperProgress('sending')
      void gripperCommandApi(side, command, targetMm, get().config.gripper.commandForceLimitN, options)
        .then(() => {
          if (get().gripperCommand[side].requestId !== gripperRequestId) return
          const cmdLabel = command === 'enable' ? '使能' : command === 'disable' ? '断使能' : command === 'open' ? '打开' : command === 'close' ? '闭合' : command === 'home' ? '回零' : command === 'target' ? '目标' : command === 'stop' ? '停止' : command === 'initialize' ? '初始化' : command === 'clear_error' ? '清错' : ''
          setGripperProgress('accepted', `${operatorLabel}夹爪${cmdLabel}命令已接受`)
          set((current) => ({
            logs: appendLog(current.logs, makeLog('INFO', `${operatorLabel} gripper ${command} accepted by backend`, '[GRIPPER]')),
          }))
          if (command === 'enable' || command === 'disable') {
            const configAtRefresh = get().config
            void fetchConfig()
              .then((config) => {
                // 全量回读只归属当前请求，不能覆盖期间另一侧命令或配置更新。
                if (get().gripperCommand[side].requestId !== gripperRequestId || get().config !== configAtRefresh) return
                set({ config: normalizeConfig(config) })
              })
              .catch(() => undefined)
          }
        })
        .catch((error) => {
          if (get().gripperCommand[side].requestId !== gripperRequestId) return
          setGripperProgress('failed', `命令失败：${error instanceof Error ? error.message : String(error)}`)
          set((current) => ({
            config: command === 'enable' || command === 'disable'
              ? {
                  ...current.config,
                  gripper: {
                    ...current.config.gripper,
                    [enabledKey]: previousEnabled,
                  },
                }
              : current.config,
            logs: appendLog(current.logs, makeLog('ERROR', `gripper command failed: ${String(error)}`, '[GRIPPER]')),
          }))
        })
      return
    }
    // 模拟路径也经过 sending，避免 UI 把本地 fixture 直接当成已接受。
    setGripperProgress('sending')
    set((state) => {
      const enabledKey = side === 'left' ? 'leftEnabled' : 'rightEnabled'
      const targetKey = side === 'left' ? 'targetLeftMm' : 'targetRightMm'
      const currentTarget = state.config.gripper[targetKey]
      const commandTarget =
        command === 'open'
          ? state.config.gripper.strokeMm
          : command === 'close' || command === 'home'
            ? 0
            : command === 'target'
              ? clamp(targetMm ?? currentTarget, 0, state.config.gripper.strokeMm)
              : currentTarget
      const nextEnabled = command === 'enable' ? true : command === 'disable' ? false : state.config.gripper[enabledKey]
      const nextConfig = {
        ...state.config,
        gripper: {
          ...state.config.gripper,
          [enabledKey]: nextEnabled,
          [targetKey]: commandTarget,
        },
      }
      const action: ManualControlAction = {
        id: ++_manualActionIdSeq,
        type: 'gripper',
        ts: Date.now(),
        side,
        command,
        targetMm: commandTarget,
        forceLimitN: state.config.gripper.commandForceLimitN,
        enabled: nextEnabled,
      }
      const nextManual = appendManualAction(state.manualControl, action)
      const commandText: Record<ManualGripperCommand, string> = {
        enable: '使能',
        disable: '断使能',
        open: '打开',
        close: '闭合',
        home: '回零',
        target: `目标 ${commandTarget.toFixed(1)}mm`,
        stop: '停止',
        initialize: '初始化',
        clear_error: '清错',
      }
      return {
        config: nextConfig,
        manualControl: nextManual,
        logs: appendLog(state.logs, makeLog('INFO', `${operatorGripperLabel} ${commandText[command]} · gripper test fixture`, '[GRIPPER]')),
      }
    })
    setTimeout(() => {
      if (get().gripperCommand[side].requestId === gripperRequestId) {
        setGripperProgress('accepted', '模拟命令已接受')
      }
    }, 0)
  },

/** 启动对应流程。 */
startManualRecording: () =>
    set((state) => ({
      manualControl: {
        ...state.manualControl,
        recording: true,
        recordingStartedAt: Date.now(),
        draftActions: [],
      },
      logs: appendLog(state.logs, makeLog('INFO', 'Manual action recording started', '[HAL]')),
    })),

/** 停止对应流程。 */
stopManualRecording: () =>
    set((state) => ({
      manualControl: {
        ...state.manualControl,
        recording: false,
      },
      logs: appendLog(state.logs, makeLog('INFO', 'Manual action recording stopped', '[HAL]')),
    })),

/** 描述当前方法的功能边界。 */
saveManualMemory: (name) =>
    set((state) => {
      const actions = state.manualControl.draftActions
      if (actions.length === 0) {
        return {
          logs: appendLog(state.logs, makeLog('WARNING', 'Manual memory save skipped: no recorded actions', '[HAL]')),
        }
      }
      const createdAt = Date.now()
      const firstTs = actions[0]?.ts ?? createdAt
      const lastTs = actions.at(-1)?.ts ?? createdAt
      const memory = {
        id: ++_manualMemoryIdSeq,
        name: name?.trim() || `动作记忆 ${state.manualControl.memories.length + 1}`,
        createdAt,
        durationMs: Math.max(0, lastTs - firstTs),
        actions,
      }
      return {
        manualControl: {
          ...state.manualControl,
          recording: false,
          recordingStartedAt: null,
          draftActions: [],
          memories: [memory, ...state.manualControl.memories].slice(0, 12),
        },
        logs: appendLog(state.logs, makeLog('INFO', `Manual memory saved: ${memory.name}, ${actions.length} actions`, '[HAL]')),
      }
    }),

/** 描述当前方法的功能边界。 */
replayManualMemory: (id) => {
    if (rejectUnsafeControl(get, set)) return
    set((state) => {
      const memory = state.manualControl.memories.find((item) => item.id === id)
      if (!memory) return state
      return {
        manualControl: {
          ...state.manualControl,
          replayingMemoryId: id,
        },
        logs: appendLog(state.logs, makeLog('INFO', `Manual memory replay queued: ${memory.name} (${memory.actions.length} actions)`, '[HAL]')),
      }
    })
  },

/** 停止对应流程。 */
pauseManualReplay: () =>
    set((state) => ({
      manualControl: {
        ...state.manualControl,
        replayingMemoryId: null,
      },
      logs: appendLog(state.logs, makeLog('WARNING', 'Manual memory replay paused', '[HAL]')),
    })),

/** 删除对应数据并同步界面状态。 */
deleteManualMemory: (id) =>
    set((state) => ({
      manualControl: {
        ...state.manualControl,
        memories: state.manualControl.memories.filter((item) => item.id !== id),
        replayingMemoryId: state.manualControl.replayingMemoryId === id ? null : state.manualControl.replayingMemoryId,
      },
      logs: appendLog(state.logs, makeLog('INFO', 'Manual memory deleted', '[HAL]')),
    })),

/** 描述当前方法的功能边界。 */
closeQualityReport: () => set({ qualityReport: null }),
}))

const motionCommands = createMotionCommandController(
  useTelemetryStore.getState,
  (side, command) => useTelemetryStore.setState((state) => ({
    motionCommand: { ...state.motionCommand, [side]: command },
    ...(state.motionCommand[side].phase !== command.phase && command.phase !== 'idle' ? {
      logs: appendLog(state.logs, makeLog(
        command.phase === 'failed' ? 'ERROR' : command.phase === 'timeout' ? 'WARNING' : 'INFO',
        `${operatorSideLabel(operatorSideForHardwareSide(side))}：${command.message}`,
        '[HAL]',
      )),
    } : {}),
  })),
  (side, enabled) => enabled ? enableMotionSide(side) : disableMotionSide(side),
  () => controlSafetyBlockReason(useTelemetryStore.getState(), false),
)

// 急停（含遥测锁存）置位两侧标记；急停解除后某侧确认已使能（随动或运动卡“使能全部”）即清除该侧。
function nextEnableOnlyAfterEmergency(state: TelemetryStore, emergencyStarted: boolean) {
  const current = state.motionEnableOnlyAfterEmergency
  if (state.controlSafety.emergencyRequested) {
    return emergencyStarted && !(current.left && current.right) ? { left: true, right: true } : current
  }
  let next = current
  for (const side of ['left', 'right'] as const) {
    if (next[side] && motionDeviceState(state.frame, state.telemetryLink, side) === 'enabled') next = { ...next, [side]: false }
  }
  return next
}
function syncEnableOnlyAfterEmergency(state: TelemetryStore, emergencyStarted: boolean) {
  const next = nextEnableOnlyAfterEmergency(state, emergencyStarted)
  if (next === state.motionEnableOnlyAfterEmergency) return
  persistEnableOnlyAfterEmergency(next)
  useTelemetryStore.setState({ motionEnableOnlyAfterEmergency: next })
}
syncEnableOnlyAfterEmergency(useTelemetryStore.getState(), useTelemetryStore.getState().controlSafety.emergencyRequested)
useTelemetryStore.subscribe((state, previous) => {
  syncEnableOnlyAfterEmergency(state, state.controlSafety.emergencyRequested && !previous.controlSafety.emergencyRequested)
})

installControlCommandGuard(() => controlSafetyBlockReason(useTelemetryStore.getState(), !mockMode))
installForceSelfCheckGuard(() => forceSelfCheckBlockReason(useTelemetryStore.getState(), !mockMode))
installControlSessionProvider(() => useTelemetryStore.getState().controlLease.sessionId)
