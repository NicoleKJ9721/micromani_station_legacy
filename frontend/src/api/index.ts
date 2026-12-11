import type { Participation } from '../types'
/*
 * 阅读导航 02｜前端契约与状态
 * 职责：封装后端 HTTP 请求、错误信息、相机 URL 与页面生命周期命令。
 * 先看：sendRuntimeLifecycleCommand → installRuntimeLifecycleOnClose → installRuntimeReleaseOnClose → installAutoShutdownOnClose。
 * 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。
 */
import { defaultConfig } from '../data'
import { askOriginContinuity } from '../stores/originContinuity'
import type {
  AppConfig,
  CameraTelemetry,
  DatasetApi,
  DatasetEpisodeApi,
  DatasetEpisodeStatusApi,
  LogEntry,
  ManualControlAxis,
  ManualControlSide,
  ManualGripperCommand,
  ManualSpeedMode,
  MotionHomeReferenceConfig,
  MotionOriginConfig,
  MotionWorkOriginOffsetConfig,
  ParameterSnapshot,
  ParameterSnapshotScope,
  PhysicalCameraKey,
  PicoTeleopStatus,
  RecordQualityAssessment,
  RecordTrainingQuality,
} from '../types'

export const apiBase = import.meta.env.VITE_API_BASE
  || `${window.location.protocol}//${window.location.hostname}:${import.meta.env.VITE_BACKEND_PORT || '18082'}`
export const wsUrl = import.meta.env.VITE_WS_URL || `${apiBase.replace(/^http/, 'ws')}/ws`
export const mockMode = import.meta.env.MODE === 'test'

let controlCommandBlockedReason: () => string | null = () => null
let forceSelfCheckBlockedReason: () => string | null = () => '力觉自检控制状态尚未就绪'
let forceSelfCheckPending = false
let controlSessionId: () => string | null = () => null
let returnOriginPending = false
export function installControlSessionProvider(read: () => string | null) { controlSessionId = read }
function commandHeaders() {
  return { 'Content-Type': 'application/json', 'X-Control-Session': controlSessionId() ?? '' }
}
/** 注入只读门闩，避免 API 层反向依赖 Zustand；覆盖页面直接调用的控制入口。 */
export function installControlCommandGuard(read: () => string | null) {
  controlCommandBlockedReason = read
}

export function installForceSelfCheckGuard(read: () => string | null) {
  forceSelfCheckBlockedReason = read
}

function isConfirmedForceSelfCheck(path: string, body: unknown): boolean {
  return path === '/api/sensors/tare' && Boolean(body && typeof body === 'object'
    && 'unloadedConfirmed' in body && body.unloadedConfirmed === true)
}

function commandRequiresSafetyClear(path: string, body: unknown): boolean {
  if (path === '/api/policy/action') {
    return !(body && typeof body === 'object' && 'dryRun' in body && body.dryRun === true)
  }
  if (/^\/api\/datasets\/[^/]+\/episodes\/[^/]+\/replay\/start$/.test(path)) return true
  if (/^\/api\/motion\/(?:(left|right)\/)?origin\/(capture|restore_previous|clear)$/.test(path)) return true
  if (/^\/api\/(sensors\/tare|force\/(left|right)\/tare)$/.test(path)) return true
  if (/^\/api\/motion\/(manual_axis_move|home_all|(left|right)\/(enable_all|home|positive_limit_reference|return_origin|return_home_reference))$/.test(path)) return true
  if (/^\/api\/gripper\/(left|right)\/command$/.test(path)) {
    const command = body && typeof body === 'object' && 'command' in body ? body.command : undefined
    return command !== 'stop' && command !== 'disable' && command !== 'clear_error'
  }
  if (/^\/api\/teleop\/(clutch_toggle|(left|right)\/connect|pico\/connect)$/.test(path)) return true
  if (/^\/api\/teleop\/(left|right)\/gravity_compensation$/.test(path)) {
    return !(body && typeof body === 'object' && 'enabled' in body && body.enabled === false)
  }
  return /^\/api\/(auto\/(start|action|dispatch_next)|record\/(session\/create|reset\/skip))$/.test(path)
}

const runtimeReleasePath = '/api/runtime/release_handles'
const runtimeShutdownPath = '/api/runtime/shutdown'
let runtimeReleaseListenerInstalled = false
let runtimeShutdownListenerInstalled = false

function sendRuntimeLifecycleCommand(path: string, reason: string) {
  if (mockMode || typeof window === 'undefined') return
  const url = `${apiBase}${path}`
  const body = JSON.stringify({ reason, controlSessionId: controlSessionId() })
  try {
    if (typeof navigator !== 'undefined' && typeof navigator.sendBeacon === 'function') {
      const blob = new Blob([body], { type: 'application/json' })
      if (navigator.sendBeacon(url, blob)) return
    }
  } catch {
    // Keep page teardown best-effort; fetch keepalive below is the fallback.
  }
  if (typeof fetch !== 'function') return
  void fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body,
    keepalive: true,
  }).catch(() => undefined)
}

function installRuntimeLifecycleOnClose(
  path: string,
  reason: string,
  installed: () => boolean,
  markInstalled: () => void,
) {
  if (mockMode || typeof window === 'undefined' || installed()) return
  markInstalled()
  let sent = false
  const release = () => {
    if (sent) return
    sent = true
    sendRuntimeLifecycleCommand(path, reason)
  }
  window.addEventListener('pagehide', release, { capture: true })
  window.addEventListener('beforeunload', release, { capture: true })
}

export function installRuntimeReleaseOnClose(reason = 'browser-close') {
  installRuntimeLifecycleOnClose(
    runtimeReleasePath,
    reason,
    () => runtimeReleaseListenerInstalled,
    () => {
      runtimeReleaseListenerInstalled = true
    },
  )
}

export function installAutoShutdownOnClose(reason = 'browser-close') {
  installRuntimeLifecycleOnClose(
    runtimeShutdownPath,
    reason,
    () => runtimeShutdownListenerInstalled,
    () => {
      runtimeShutdownListenerInstalled = true
    },
  )
}

type ApiErrorPayload = {
  detail?: {
    code?: unknown
    message?: unknown
    drift?: unknown
    confirmation?: unknown
  }
}

export interface MotionOriginDriftAxis {
  axis: string
  deltaPulse: number
  deltaUi: number
  absDeltaUi: number
  unit: 'um' | 'deg'
  threshold: number
}

export interface MotionOriginDriftSide {
  side: ManualControlSide
  baseline: 'current' | 'previous'
  axes: MotionOriginDriftAxis[]
}

export interface MotionOriginCaptureDrift {
  requiresConfirmation: boolean
  thresholds: {
    translationUm: number
    rotationDeg: number
  }
  sides: MotionOriginDriftSide[]
}

export interface ApiCommandError extends Error {
  status?: number
  code?: string
  payload?: unknown
  drift?: MotionOriginCaptureDrift
}

export type {
  DatasetApi,
  DatasetCameraKeyApi,
  DatasetCameraResolutionApi,
  DatasetEpisodeApi,
  DatasetEpisodeSampleApi,
  DatasetEpisodeStatusApi,
  DatasetFeatureApi,
  DatasetFeatureSummaryApi,
} from '../types'

export interface PolicyModelApi {
  id: string
  name: string
  status: string
  note: string
  latencyMs: number
  updatedAt: number
}

export interface FineTuneJobApi {
  id: string
  datasetId: string
  baseModel: string
  outputDir: string
  status: string
  createdAt: number
  updatedAt?: number
  message: string
}

const localizedApiErrorMessages: Record<string, string> = {
  DATASET_DIRECTORY_CONFLICT: '同名目录已包含非本应用数据集文件，请更换数据集名称。',
  DATASET_CONTRACT_INCOMPATIBLE: '同名数据集的数据契约缺失或不兼容，无法续录，请更换数据集名称。',
  DATASET_PARQUET_INVALID: '已有数据集的 Parquet 文件损坏、不完整或格式无效，无法续录。请更换数据集名称开始新录制，并保留原目录以便排查和恢复。',
  RECORDING_BUSY: '录制会话已在运行，请先结束当前会话后再开始新的录制。',
  WORK_ORIGIN_MISSING: '目标硬件臂工作原点未设置，请先在设置页记录工作原点后再连接遥操作。',
}
/** 格式化对应数值用于界面展示。 */
export function formatApiErrorMessage(status: number, payload?: unknown, fallback = 'command failed') {
  const detail = (payload as ApiErrorPayload | undefined)?.detail
  const code = typeof detail?.code === 'string' ? detail.code : ''
  const message = typeof detail?.message === 'string' ? detail.message : ''
  const localizedMessage = code ? localizedApiErrorMessages[code] : ''
  if (localizedMessage) return `${localizedMessage}（${status} ${code}）`
  const suffix = [code, message].filter(Boolean).join(': ')
  return suffix ? `${fallback}: ${status} ${suffix}` : `${fallback}: ${status}`
}
/** Build a typed command error while preserving backend detail payloads. */
async function commandErrorFromResponse(response: Response, fallback = 'command failed') {
  let payload: unknown
  try {
    payload = await response.clone().json()
  } catch {
    payload = undefined
  }
  const error = new Error(formatApiErrorMessage(response.status, payload, fallback)) as ApiCommandError
  const detail = (payload as ApiErrorPayload | undefined)?.detail
  error.status = response.status
  error.payload = payload
  if (typeof detail?.code === 'string') error.code = detail.code
  if (isMotionOriginCaptureDrift(detail?.drift)) error.drift = detail.drift
  return error
}
/** Narrow backend drift metadata before attaching it to command errors. */
function isMotionOriginCaptureDrift(value: unknown): value is MotionOriginCaptureDrift {
  if (!value || typeof value !== 'object') return false
  const drift = value as MotionOriginCaptureDrift
  return (
    typeof drift.requiresConfirmation === 'boolean' &&
    Boolean(drift.thresholds) &&
    typeof drift.thresholds.translationUm === 'number' &&
    typeof drift.thresholds.rotationDeg === 'number' &&
    Array.isArray(drift.sides)
  )
}
/** Load persisted runtime settings; mock mode returns an isolated copy. */
export async function fetchConfig(): Promise<AppConfig> {
  if (mockMode) return structuredClone(defaultConfig)
  const response = await fetch(`${apiBase}/api/settings`)
  if (!response.ok) throw new Error(`settings fetch failed: ${response.status}`)
  return response.json() as Promise<AppConfig>
}

export interface HardwareProbeStatus {
  camera?: { ok: boolean; message: string }
  force?: { ok: boolean | null; message: string; source?: 'nidaq' | 'hkvl_serial' | string }
  gripper?: {
    ok: boolean | null
    message: string
    ports?: Array<{ side: string; port: string; slaveId: number; baudrate: number }>
  }
  omega7?: {
    ok: boolean
    message: string
    hands?: Array<{
      side: string
      requestedId: number
      connected: boolean
      lastReadOk: boolean
      deviceId: number | string
      serial: string
    }>
  }
  pico?: { ok: boolean; message: string }
  runtime?: {
    backendDeployment?: {
      restartRequired?: boolean
      message?: string
      latestPath?: string | null
    }
    halDeployment?: {
      restartRequired?: boolean
      message?: string
      components?: Record<string, { pendingNext?: boolean }>
    }
  }
}
/** Probe hardware status without changing device state. */
export async function fetchHardwareStatus(): Promise<HardwareProbeStatus> {
  if (mockMode) return {}
  const response = await fetch(`${apiBase}/api/hardware/status`)
  if (!response.ok) throw new Error(`hardware status fetch failed: ${response.status}`)
  return response.json() as Promise<HardwareProbeStatus>
}

export class CommandTimeoutError extends Error {}

/** 发送或封装对应的后端命令。 */
export async function postCommand(path: string, body?: unknown) {
  // 调用方可以传完整接口路径或短路径，这里统一规范成后端路由。
  const apiPath = path.startsWith('/api/') ? path : `/api${path.startsWith('/') ? path : `/${path}`}`
  const blocked = isConfirmedForceSelfCheck(apiPath, body) ? forceSelfCheckBlockedReason()
    : commandRequiresSafetyClear(apiPath, body) ? controlCommandBlockedReason() : null
  if (blocked) throw new Error(blocked)
  const returningOrigin = /\/motion\/(home_all|(left|right)\/(home|positive_limit_reference|return_origin|return_home_reference))$/.test(apiPath)
  if (returningOrigin && returnOriginPending) throw new Error('已有回原点操作进行中，请等待设备确认')
  if (mockMode) return { ok: true, path, body, ts: Date.now() }
  if (returningOrigin) returnOriginPending = true
  const controller = new AbortController()
  const timeoutMs = returningOrigin
    ? 80_000
    // 首次录制需加载 LeRobot/编码器；等待期间仍由独立租约与遥测保护设备。
    : apiPath === '/api/record/session/create' ? 60_000
    : /\/cameras\/wrists\/(identify|bind)$/.test(apiPath) ? 60_000 : 10_000
  let timer: ReturnType<typeof setTimeout> | undefined
  const exchange = async () => {
    const response = await fetch(`${apiBase}${apiPath}`, {
      method: 'POST',
      headers: commandHeaders(),
      body: JSON.stringify(body),
      signal: controller.signal,
    })
    if (!response.ok) throw await commandErrorFromResponse(response)
    const result: unknown = await response.json()
    if (result && typeof result === 'object' && 'ok' in result && result.ok === false) {
      throw new Error('message' in result && typeof result.message === 'string' ? result.message : '后端拒绝请求')
    }
    return result
  }
  try {
    return await Promise.race([
      exchange(),
      new Promise<never>((_resolve, reject) => {
        timer = setTimeout(() => {
          // 只结束等待并提示，不撤销控制会话；是否停机由后端按“运动中断开才急停”判断。
          controller.abort()
          reject(new CommandTimeoutError('请求超时，执行结果未知；请核对设备状态后再操作，不会自动重发'))
        }, timeoutMs)
      }),
    ])
  } finally {
    if (timer !== undefined) clearTimeout(timer)
    if (returningOrigin) returnOriginPending = false
  }
}

/** Persist the full settings tree through the backend validator. */
export async function putConfig(config: AppConfig, confirmMappingSide?: 'left' | 'right'): Promise<AppConfig> {
  if (mockMode) return structuredClone(config)
  const query = confirmMappingSide ? `?confirmMappingSide=${confirmMappingSide}` : ''
  const response = await fetch(`${apiBase}/api/settings${query}`, {
    method: 'PUT',
    headers: commandHeaders(),
    body: JSON.stringify(config),
  })
  if (!response.ok) throw await commandErrorFromResponse(response, '配置保存失败')
  return response.json() as Promise<AppConfig>
}
/** 应用对应配置或状态。 */
export async function applyConfig(config?: AppConfig) {
  if (mockMode) return { ok: true, data: { config }, ts: Date.now() }
  const response = await fetch(`${apiBase}/api/settings/apply`, {
    method: 'POST',
    headers: commandHeaders(),
    body: config ? JSON.stringify(config) : undefined,
  })
  if (!response.ok) throw await commandErrorFromResponse(response)
  return response.json() as Promise<{ ok: boolean; data: { config: AppConfig } }>
}
/** 从后端读取对应数据。 */
export async function fetchParameterSnapshots(scope?: ParameterSnapshotScope): Promise<ParameterSnapshot[]> {
  if (mockMode) return []
  const suffix = scope ? `?scope=${encodeURIComponent(scope)}` : ''
  const response = await fetch(`${apiBase}/api/settings/snapshots${suffix}`)
  if (!response.ok) throw new Error(`snapshots fetch failed: ${response.status}`)
  return response.json() as Promise<ParameterSnapshot[]>
}
/** 描述当前方法的功能边界。 */
export async function createParameterSnapshot(scope: ParameterSnapshotScope, name: string, config?: unknown) {
  if (mockMode) return { ok: true, data: {}, ts: Date.now() }
  const response = await fetch(`${apiBase}/api/settings/snapshots`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ scope, name, config }),
  })
  if (!response.ok) throw new Error(`snapshot create failed: ${response.status}`)
  return response.json() as Promise<{ ok: boolean; data?: { snapshot?: ParameterSnapshot; snapshots?: ParameterSnapshot[] } }>
}
/** 应用对应配置或状态。 */
export async function applyParameterSnapshotApi(id: string) {
  if (mockMode) return { ok: true, data: {}, ts: Date.now() }
  const response = await fetch(`${apiBase}/api/settings/snapshots/${encodeURIComponent(id)}/apply`, { method: 'POST', headers: commandHeaders() })
  if (!response.ok) throw new Error(`snapshot apply failed: ${response.status}`)
  return response.json() as Promise<{ ok: boolean; data?: { config?: AppConfig; snapshots?: ParameterSnapshot[] } }>
}
/** 删除对应数据并同步界面状态。 */
export async function deleteParameterSnapshotApi(id: string) {
  if (mockMode) return { ok: true, data: {}, ts: Date.now() }
  const response = await fetch(`${apiBase}/api/settings/snapshots/${encodeURIComponent(id)}`, { method: 'DELETE' })
  if (!response.ok) throw new Error(`snapshot delete failed: ${response.status}`)
  return response.json() as Promise<{ ok: boolean; data?: { snapshots?: ParameterSnapshot[] } }>
}
/** 发送或封装对应的后端命令。 */
export async function sendSettingsLogCommand(channel: LogEntry['channel'], msg: string, level: LogEntry['level'] = 'INFO') {
  return postCommand('/settings/log_command', { channel, msg, level })
}
/** 发送或封装对应的后端命令。 */
export const reconnectHal = () => postCommand('/hal/reconnect')
/** 发送或封装对应的后端命令。 */
export const enumerateCamera = (camera: CameraTelemetry['key']) =>
  postCommand(`/cameras/${camera}/enumerate`)
/** 发送或封装对应的后端命令。 */
export const reconnectCamera = (camera: CameraTelemetry['key']) =>
  postCommand(`/cameras/${camera}/reconnect`)
/** 应用对应配置或状态。 */
export const applyCameraTuning = (camera: CameraTelemetry['key'], config?: AppConfig) =>
  postCommand(`/cameras/${camera}/tuning/apply`, config)

export async function microscopeCandidates(): Promise<{ identity: string; name: string }[]> {
  if (mockMode) return []
  const response = await fetch(`${apiBase}/api/cameras/microscope/candidates`)
  if (!response.ok) throw new Error(`显微设备扫描失败（${response.status}）`)
  return (await response.json()).data.devices
}

export interface WristCameraCandidate {
  index: number
  devicePath: string
  identity: string
  name: string
  preview?: string
  error?: string
}

export const identifyWristCameras = () =>
  postCommand('/cameras/wrists/identify') as Promise<{
    ok: boolean
    data: { devices: WristCameraCandidate[] }
  }>

export const bindWristCameras = (left: string, right: string) =>
  postCommand('/cameras/wrists/bind', { left, right }) as Promise<{
    ok: boolean
    data: { cameras: AppConfig['cameras']; connected: boolean; message: string }
  }>

export interface PicoCommandResponse {
  ok: boolean
  data?: {
    ok?: boolean
    message?: string
    stdout?: string
    stderr?: string
  }
  ts?: number
}
export interface PicoNetworkInfo {
  ifIndex: number
  gateway: string
  localIp: string
  interfaceAlias: string
  prefixLength: number
  selection: 'direct-subnet' | 'related-address' | 'system-route' | 'active-interface'
  changed: boolean
}
export interface PicoNetworkAutoConfigureResponse {
  ok: boolean
  data: {
    network: PicoNetworkInfo
    config: AppConfig
  }
  ts?: number
}
/** Detect and persist the PC-side network path used for the configured PICO IP. */
export async function autoConfigurePicoNetwork(picoIp?: string): Promise<PicoNetworkAutoConfigureResponse> {
  if (mockMode) {
    return {
      ok: true,
      data: {
        network: {
          ifIndex: defaultConfig.picoVision.ifIndex,
          gateway: defaultConfig.picoVision.gateway,
          localIp: '10.90.1.42',
          interfaceAlias: 'Ethernet',
          prefixLength: 17,
          selection: 'related-address',
          changed: false,
        },
        config: structuredClone(defaultConfig),
      },
      ts: Date.now(),
    }
  }
  return postCommand('/pico/network/auto-configure', picoIp ? { picoIp } : undefined) as Promise<PicoNetworkAutoConfigureResponse>
}
/** 发送或封装对应的后端命令。 */
export const connectPicoAdb = () => postCommand('/pico/adb/connect') as Promise<PicoCommandResponse>
/** 发送或封装对应的后端命令。 */
export const startPicoVision = () => postCommand('/pico/vision/start') as Promise<PicoCommandResponse>
/** 发送或封装对应的后端命令。 */
export const stopPicoVision = () => postCommand('/pico/vision/stop') as Promise<PicoCommandResponse>
/** 发送或封装对应的后端命令。 */
export const checkPicoStatus = () => postCommand('/pico/status/check') as Promise<PicoCommandResponse>
/** 计算或执行手动控制的对应逻辑。 */
export async function manualAxisMove(
  side: ManualControlSide,
  axis: ManualControlAxis,
  direction: -1 | 1,
  step: number,
  speedMode: ManualSpeedMode,
) {
  return postCommand('/motion/manual_axis_move', { side, axis, direction, step, speedMode })
}
/** 发送或封装对应的后端命令。 */
export const enableMotionSide = (side: ManualControlSide) =>
  postCommand(`/motion/${side}/enable_all`)
/** 发送或封装对应的后端命令。 */
export const disableMotionSide = (side: ManualControlSide) =>
  postCommand(`/motion/${side}/disable_all`)
/** 停止对应流程。 */
export const stopMotionSide = (side: ManualControlSide) =>
  postCommand(`/motion/${side}/stop`)
/** 维护用机械寻零，可能绕圈；必须显式指定轴，日常返回使用 returnHardwareReferenceSide。 */
export const homeMotionSide = (side: ManualControlSide, axes: ManualControlAxis[]) =>
  postCommand(`/motion/${side}/home`, { axes }) as Promise<MotionOriginResponse>

export const referencePositiveLimitSide = (side: ManualControlSide, axes: ManualControlAxis[]) =>
  postCommand(`/motion/${side}/positive_limit_reference`, { axes }) as Promise<MotionOriginResponse>

export const returnHardwareReferenceSide = (side: ManualControlSide, axes: ManualControlAxis[]) =>
  postCommand(`/motion/${side}/return_home_reference`, { axes })
/** 发送或封装对应的后端命令。 */
export async function returnMotionOriginSide(side: ManualControlSide) {
  const path = `/motion/${side}/return_origin`
  const session = controlSessionId()
  try {
    return await postCommand(path)
  } catch (error) {
    const e = error as ApiCommandError
    const confirmation = (e.payload as ApiErrorPayload | undefined)?.detail?.confirmation
    if (e.status !== 409 || e.code !== 'CONFIRM_ORIGIN_CONTINUITY' || typeof confirmation !== 'string') throw error
    returnOriginPending = true
    try {
      if (!await askOriginContinuity(side)) throw new Error('已取消回工作原点；若电脑重启或计数不确定，请重新建参考', { cause: error })
    } finally {
      returnOriginPending = false
    }
    if (session !== controlSessionId()) throw new Error('控制会话已变化，请重新点击回工作原点', { cause: error })
    return postCommand(path, { confirmUnchangedCounts: confirmation })
  }
}

export interface MotionPreviousRestoreStatus {
  available: boolean
  restorable: boolean
  message: string
}

export interface MotionOriginResponse {
  ok: boolean
  data?: {
    origin?: MotionOriginConfig
    homeReference?: MotionHomeReferenceConfig
    workOriginOffset?: MotionWorkOriginOffsetConfig
    config?: AppConfig
    originCaptureDrift?: MotionOriginCaptureDrift
    previousRestore?: MotionPreviousRestoreStatus
  }
}

/** 从后端读取对应数据。 */
export async function fetchMotionOrigin(): Promise<MotionOriginResponse> {
  if (mockMode) {
    return {
      ok: true,
      data: {
        origin: structuredClone(defaultConfig.motion.origin),
        homeReference: structuredClone(defaultConfig.motion.homeReference),
        workOriginOffset: structuredClone(defaultConfig.motion.workOriginOffset),
        previousRestore: {
          available: false,
          restorable: false,
          message: 'previous motion work origin is not available',
        },
      },
    }
  }
  const response = await fetch(`${apiBase}/api/motion/origin`)
  if (!response.ok) throw new Error(`motion origin fetch failed: ${response.status}`)
  return response.json() as Promise<MotionOriginResponse>
}
/** 发送或封装对应的后端命令。 */
export const captureMotionOrigin = (side?: ManualControlSide) =>
  postCommand(side ? `/motion/${side}/origin/capture` : '/motion/origin/capture') as Promise<MotionOriginResponse>

/** 删除对应数据并同步界面状态。 */
export const clearMotionOrigin = (side?: ManualControlSide) =>
  postCommand(side ? `/motion/${side}/origin/clear` : '/motion/origin/clear') as Promise<MotionOriginResponse>
/** 应用对应配置或状态。 */
export const restorePreviousMotionOrigin = () =>
  postCommand('/motion/origin/restore_previous') as Promise<MotionOriginResponse>
/** 发送或封装对应的后端命令。 */
export async function gripperCommand(
  side: ManualControlSide,
  command: ManualGripperCommand,
  targetMm?: number,
  forceLimitN?: number,
  options?: { forcePct?: number; speedPct?: number; fullCalibration?: boolean },
) {
  return postCommand(`/gripper/${side}/command`, {
    side,
    command,
    targetMm,
    forceLimitN,
    ...(options?.forcePct !== undefined ? { forcePct: options.forcePct } : {}),
    ...(options?.speedPct !== undefined ? { speedPct: options.speedPct } : {}),
    ...(options?.fullCalibration !== undefined ? { fullCalibration: options.fullCalibration } : {}),
  })
}

/** 启动对应流程。 */
/** 停止对应流程。 */
/** 从后端读取对应数据。 */

// 说明当前代码块的功能用途。
/** 描述当前方法的功能边界。 */
export const createSession = (datasetName: string, task: string, participation?: Participation) =>
  postCommand('/record/session/create', { dataset_name: datasetName, task, ...(participation ? { participation } : {}) }) as Promise<RecordSessionCommandResponse>

export interface RecordStatusApi {
  participation?: Participation
  safetyInterrupted?: boolean
  active?: boolean
  recording?: boolean
  datasetName?: string
  task?: string
  episodeIndex?: number
  savedEpisodes?: number
  sessionSavedEpisodes?: number
  frameCount?: number
  elapsedS?: number
  fps?: number
  resetPending?: boolean
  resetRequiredSides?: Array<'left' | 'right'>
  resetReturnedSides?: Array<'left' | 'right'>
  resetReady?: boolean
}

export interface RecordSessionCommandResponse {
  ok?: boolean
  data?: RecordStatusApi
  ts?: number
}
/** 从后端读取对应数据。 */
export async function fetchRecordStatus(): Promise<RecordStatusApi> {
  if (mockMode) return { active: false, recording: false }
  const response = await fetch(`${apiBase}/api/record/status`)
  if (!response.ok) throw await commandErrorFromResponse(response, 'record status fetch failed')
  const payload = await response.json() as { data?: RecordStatusApi }
  return payload.data ?? {}
}

export interface RecordEpisodeSaveApi {
  id?: string
  episodeIndex?: number
  frames?: number
  durationS?: number
  lateFrames?: number
  maxForceLeft?: number
  maxForceRight?: number
  cameraDrops?: Partial<Record<PhysicalCameraKey, number>>
  cameraMinFps?: Partial<Record<PhysicalCameraKey, number>>
  microscopeCaptureFps?: number
  cameraWorkerFallbacks?: string[]
  maxSkewMs?: number
  warnings?: string[]
  trainingQuality?: RecordTrainingQuality
  qualityAssessment?: RecordQualityAssessment
}

export interface SaveEpisodeResponse {
  ok?: boolean
  data?: {
    episode?: RecordEpisodeSaveApi
    status?: RecordStatusApi
  }
  ts?: number
}
/** 描述当前方法的功能边界。 */
export const saveEpisode = () =>
  postCommand('/record/episode/save') as Promise<SaveEpisodeResponse>
/** 删除对应数据并同步界面状态。 */
export const discardEpisode = () => postCommand('/record/episode/discard') as Promise<RecordSessionCommandResponse>

/** 描述当前方法的功能边界。 */
export const finishSession = () => postCommand('/record/session/finish')
/** 描述当前方法的功能边界。 */
export const skipReset = () => postCommand('/record/reset/skip')

/**
 * 读取本地数据集列表。
 *
 * 业务背景：复核页依赖该列表展示可见片段、结构摘要和本地数据集状态。
 *
 * 返回数据集摘要数组；模拟模式下返回空数组。
 * 当响应状态非成功状态时抛出错误。
 */
export async function fetchDatasets(): Promise<DatasetApi[]> {
  if (mockMode) return []
  const response = await fetch(`${apiBase}/api/datasets`)
  if (!response.ok) throw new Error(`datasets fetch failed: ${response.status}`)
  const payload = await response.json() as { data?: { datasets?: DatasetApi[] } }
  return payload.data?.datasets ?? []
}

/**
 * 读取指定片段的复核详情。
 *
 * 业务背景：复核页需要按需查看特征形状、抽样轨迹和相机分辨率来源，
 * 该函数保留后端响应外层结构，只向调用方暴露数据里的片段。
 *
 * 第一个参数是本地数据集编号，必须是后端可解析的安全目录名。
 * 第二个参数是片段编号，例如“片段_000001”。
 * 返回后端片段详情；模拟模式下返回空值。
 * 当响应状态非成功状态时抛出错误。
 */
export async function fetchDatasetEpisodeApi(datasetId: string, episodeId: string): Promise<DatasetEpisodeApi | null> {
  if (mockMode) return null
  const response = await fetch(`${apiBase}/api/datasets/${encodeURIComponent(datasetId)}/episodes/${encodeURIComponent(episodeId)}`)
  if (!response.ok) throw new Error(`episode fetch failed: ${response.status}`)
  const payload = await response.json() as { data?: { episode?: DatasetEpisodeApi } }
  return payload.data?.episode ?? null
}
/** 描述当前方法的功能边界。 */
export async function createDatasetApi(name: string) {
  if (mockMode) return { ok: true, data: {}, ts: Date.now() }
  const response = await fetch(`${apiBase}/api/datasets`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name }),
  })
  if (!response.ok) throw new Error(`dataset create failed: ${response.status}`)
  return response.json() as Promise<unknown>
}
/** 描述当前方法的功能边界。 */
export async function renameDatasetApi(datasetId: string, name: string) {
  if (mockMode) return { ok: true, data: {}, ts: Date.now() }
  const response = await fetch(`${apiBase}/api/datasets/${encodeURIComponent(datasetId)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name }),
  })
  if (!response.ok) throw new Error(`dataset rename failed: ${response.status}`)
  return response.json() as Promise<unknown>
}
/** 描述当前方法的功能边界。 */
export async function saveDatasetReviewApi(datasetId: string) {
  if (mockMode) return { ok: true, data: {}, ts: Date.now() }
  const response = await fetch(`${apiBase}/api/datasets/${encodeURIComponent(datasetId)}/review/save`, { method: 'POST' })
  if (!response.ok) throw new Error(`dataset review save failed: ${response.status}`)
  return response.json() as Promise<unknown>
}
/** 描述当前方法的功能边界。 */
export async function exportDatasetApi(datasetId: string) {
  if (mockMode) return { ok: true, data: {}, ts: Date.now() }
  const response = await fetch(`${apiBase}/api/datasets/${encodeURIComponent(datasetId)}/export`, { method: 'POST' })
  if (!response.ok) throw new Error(`dataset export failed: ${response.status}`)
  return response.json() as Promise<unknown>
}

export async function updateDatasetHubApi(pushToHub: boolean) {
  if (mockMode) return { ok: true, data: { pushToHub }, ts: Date.now() }
  const response = await fetch(`${apiBase}/api/datasets/hub`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ pushToHub }),
  })
  if (!response.ok) throw new Error(`dataset hub update failed: ${response.status}`)
  return response.json() as Promise<unknown>
}
/** 从后端读取对应数据。 */
export async function fetchDatasetStatsApi(datasetId: string) {
  if (mockMode) return { ok: true, data: {}, ts: Date.now() }
  const response = await fetch(`${apiBase}/api/datasets/${encodeURIComponent(datasetId)}/stats`)
  if (!response.ok) throw new Error(`dataset stats failed: ${response.status}`)
  return response.json() as Promise<unknown>
}
/** 描述当前方法的功能边界。 */
export async function splitDatasetApi(datasetId: string, ratios: { train: number; val: number; test: number }) {
  if (mockMode) return { ok: true, data: {}, ts: Date.now() }
  const response = await fetch(`${apiBase}/api/datasets/${encodeURIComponent(datasetId)}/split`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ratios }),
  })
  if (!response.ok) throw new Error(`dataset split failed: ${response.status}`)
  return response.json() as Promise<unknown>
}
/** 描述当前方法的功能边界。 */
export async function cleanDatasetApi(datasetId: string, apply = false) {
  if (mockMode) return { ok: true, data: {}, ts: Date.now() }
  const response = await fetch(`${apiBase}/api/datasets/${encodeURIComponent(datasetId)}/clean`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ apply, minFrames: 2 }),
  })
  if (!response.ok) throw new Error(`dataset clean failed: ${response.status}`)
  return response.json() as Promise<unknown>
}
/** 描述当前方法的功能边界。 */
export interface DatasetHubUploadRequest {
  repoId: string
  localPath?: string
  token?: string
  private?: boolean
  dryRun?: boolean
}

export async function pushDatasetApi(datasetId: string, request: DatasetHubUploadRequest) {
  if (mockMode) return { ok: true, data: {}, ts: Date.now() }
  const response = await fetch(`${apiBase}/api/datasets/${encodeURIComponent(datasetId)}/push`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(request),
  })
  if (!response.ok) throw new Error(`dataset push failed: ${response.status}`)
  return response.json() as Promise<unknown>
}
/** 删除对应数据并同步界面状态。 */
export async function deleteDatasetApi(datasetId: string) {
  if (mockMode) return { ok: true, data: {}, ts: Date.now() }
  const response = await fetch(`${apiBase}/api/datasets/${encodeURIComponent(datasetId)}`, { method: 'DELETE' })
  if (!response.ok) throw new Error(`dataset delete failed: ${response.status}`)
  return response.json() as Promise<unknown>
}
/** 描述当前方法的功能边界。 */
export async function updateDatasetEpisodeApi(datasetId: string, episodeId: string, patch: { name?: string; status?: DatasetEpisodeStatusApi }) {
  if (mockMode) return { ok: true, data: {}, ts: Date.now() }
  const response = await fetch(`${apiBase}/api/datasets/${encodeURIComponent(datasetId)}/episodes/${encodeURIComponent(episodeId)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
  })
  if (!response.ok) throw new Error(`episode update failed: ${response.status}`)
  return response.json() as Promise<unknown>
}
/** 删除对应数据并同步界面状态。 */
export async function deleteDatasetEpisodeApi(datasetId: string, episodeId: string) {
  if (mockMode) return { ok: true, data: {}, ts: Date.now() }
  const response = await fetch(`${apiBase}/api/datasets/${encodeURIComponent(datasetId)}/episodes/${encodeURIComponent(episodeId)}`, { method: 'DELETE' })
  if (!response.ok) throw new Error(`episode delete failed: ${response.status}`)
  return response.json() as Promise<unknown>
}

// 说明当前代码块的功能用途。
/** 发送或封装对应的后端命令。 */
export const tareForceSensors = () => postCommand('/sensors/tare')
/** 仅在操作者明确确认双侧卸载后调用；结果等待 HAL 遥测核验，不自动 ACK。 */
export async function runHkvlStartupSelfCheck() {
  if (forceSelfCheckPending) throw new Error('双侧力觉自检正在进行，请等待结果')
  forceSelfCheckPending = true
  try {
    return await postCommand('/sensors/tare', { unloadedConfirmed: true })
  } finally {
    forceSelfCheckPending = false
  }
}
/** 发送或封装对应的后端命令。 */
export const tareForceSensor = (side: ManualControlSide) => postCommand(`/force/${side}/tare`)

// 说明当前代码块的功能用途。
/** 发送或封装对应的后端命令。 */
export const toggleClutch = () => postCommand('/teleop/clutch_toggle')
/** 设置当前流程的对应状态。 */
export const setSpeedMode = (mode: 'coarse' | 'medium' | 'fine') =>
  postCommand('/teleop/speed', { mode })
/** 发送或封装对应的后端命令。 */
export const connectTeleopHand = (side: ManualControlSide) =>
  postCommand(`/teleop/${side}/connect`)
/** 发送或封装对应的后端命令。 */
export const disconnectTeleopHand = (side: ManualControlSide) =>
  postCommand(`/teleop/${side}/disconnect`)
/** 从后端读取对应数据。 */
export const fetchTeleopMappingStatus = () => fetch(`${apiBase}/api/teleop/mapping/status`).then((r) => r.json())
/** 设置当前流程的对应状态。 */
export const setTeleopGravityCompensation = (
  side: ManualControlSide,
  value: boolean | { enabled: boolean; scale?: number },
) => postCommand(`/teleop/${side}/gravity_compensation`, typeof value === 'boolean' ? { enabled: value } : value)

/** 发送或封装对应的后端命令。 */
export const zeroTeleopForceFeedback = (side: ManualControlSide) =>
  postCommand(`/teleop/${side}/zero_force_feedback`)

/** PICO-4 遥操作接口（优先轻量级 XRoboToolkit SDK，兼容 UDP 与 mock）。 */
export async function fetchPicoTeleopStatus(): Promise<PicoTeleopStatus | null> {
  if (mockMode) return null
  const response = await fetch(`${apiBase}/api/teleop/pico/status`)
  if (!response.ok) throw await commandErrorFromResponse(response, 'PICO-4 状态读取失败')
  const payload = await response.json() as { data?: PicoTeleopStatus }
  return payload.data ?? null
}

export const connectPicoTeleop = (payload?: { side?: 'left' | 'right' | 'both' }) =>
  postCommand('/teleop/pico/connect', payload ?? {}) as Promise<{ ok: boolean; data?: PicoTeleopStatus }>

export const disconnectPicoTeleop = (payload?: { side?: 'left' | 'right' | 'both' }) =>
  postCommand('/teleop/pico/disconnect', payload ?? {}) as Promise<{ ok: boolean; data?: PicoTeleopStatus }>

export async function updatePicoTeleopConfig(
  patch: Record<string, unknown>,
): Promise<{ ok: boolean; data?: { pico?: Record<string, unknown>; status?: PicoTeleopStatus } }> {
  if (mockMode) return { ok: true, data: { pico: patch } }
  const response = await fetch(`${apiBase}/api/teleop/pico/config`, {
    method: 'PUT',
    headers: commandHeaders(),
    body: JSON.stringify(patch),
  })
  if (!response.ok) throw await commandErrorFromResponse(response, 'PICO-4 配置更新失败')
  return response.json() as Promise<{ ok: boolean; data?: { pico?: Record<string, unknown>; status?: PicoTeleopStatus } }>
}

export const setPicoTeleopGear = (presetOrIndex: string | number) =>
  postCommand(
    '/teleop/pico/gear',
    typeof presetOrIndex === 'string' ? { preset: presetOrIndex } : { gearIndex: presetOrIndex },
  ) as Promise<{ ok: boolean; data?: PicoTeleopStatus }>

export const setPicoTeleopRotationLock = (locked: boolean) =>
  postCommand('/teleop/pico/rotation_lock', { locked }) as Promise<{ ok: boolean; data?: PicoTeleopStatus }>

export const setPicoTeleopFilter = (method: string, params?: Record<string, unknown>) =>
  postCommand('/teleop/pico/filter', { method, ...(params ? { params } : {}) }) as Promise<{ ok: boolean; data?: PicoTeleopStatus }>

// 说明当前代码块的功能用途。
/** 发送或封装对应的后端命令。 */
export const emergencyStop = () => postCommand('/motion/emergency_stop')
/** 应用对应配置或状态。 */
export const acknowledgeSafety = () => postCommand('/motion/safety/acknowledge')
/** 发送或封装对应的后端命令。 */
export const homeAll = () => postCommand('/motion/home_all')
/** 从后端读取对应数据。 */
export async function fetchModels(): Promise<{ models: PolicyModelApi[]; activeModelId: string }> {
  if (mockMode) return { models: [], activeModelId: '' }
  const response = await fetch(`${apiBase}/api/models`)
  if (!response.ok) throw new Error(`models fetch failed: ${response.status}`)
  const payload = await response.json() as { data?: { models?: PolicyModelApi[]; activeModelId?: string } }
  return { models: payload.data?.models ?? [], activeModelId: payload.data?.activeModelId ?? '' }
}
/** 发送或封装对应的后端命令。 */
export const importModelApi = (name: string, path = '') =>
  postCommand('/models/import', { name, path })
/** 启动对应流程。 */
export const startModelApi = (modelId: string) =>
  postCommand(`/models/${encodeURIComponent(modelId)}/start`)
/** 停止对应流程。 */
export const stopModelApi = (modelId: string) =>
  postCommand(`/models/${encodeURIComponent(modelId)}/stop`)
/** 启动对应流程。 */
export const startAutoExecution = (modelId?: string) =>
  postCommand('/auto/start', { modelId })
/** 停止对应流程。 */
export const stopAutoExecution = () =>
  postCommand('/auto/stop')
/** 发送或封装对应的后端命令。 */
export const queueAutoAction = (payload: unknown) =>
  postCommand('/auto/action', payload)
/** 发送或封装对应的后端命令。 */
export const dispatchNextAutoAction = () =>
  postCommand('/auto/dispatch_next')
/** 从后端读取对应数据。 */
export async function fetchFineTuneJobs(): Promise<FineTuneJobApi[]> {
  if (mockMode) return []
  const response = await fetch(`${apiBase}/api/fine_tune/jobs`)
  if (!response.ok) throw new Error(`fine-tune jobs fetch failed: ${response.status}`)
  const payload = await response.json() as { data?: { jobs?: FineTuneJobApi[] } }
  return payload.data?.jobs ?? []
}
/** 启动对应流程。 */
export const startFineTuneJobApi = (datasetId: string, baseModel: string, outputDir?: string) =>
  postCommand('/fine_tune/jobs', { datasetId, baseModel, outputDir })
/** 停止对应流程。 */
export const cancelFineTuneJobApi = (jobId: string) =>
  postCommand(`/fine_tune/jobs/${encodeURIComponent(jobId)}/cancel`)
