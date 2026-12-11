/*
 * 阅读导航 02｜前端契约与状态
 * 职责：从当前配置和遥测推导硬件状态行；遥测过期后撤销实时成功状态。
 * 先看：HardwareStatusTone → HardwareStatusRow → telemetryLinkIsLive → telemetryLinkLabel。
 * 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。
 */
import { isPicoTeleop, microscopeCaptureFps } from './data'
import type {
  AppConfig,
  CameraTelemetry,
  ForceSideStatus,
  GripperSideStatus,
  TelemetryFrame,
  TelemetryLinkStatus,
} from './types'

export type HardwareStatusTone = 'ok' | 'warn' | 'error' | 'unknown'

export interface HardwareStatusRow {
  key: string
  name: string
  value: string
  tone: HardwareStatusTone
}

export const telemetryStaleAfterMs = 2_000

export function telemetryLinkIsLive(link: TelemetryLinkStatus) {
  return link.state === 'live'
}

export function telemetryLinkLabel(link: TelemetryLinkStatus, now = Date.now()) {
  if (link.state === 'connecting') return '连接中'
  if (link.state === 'offline') return '遥测中断'
  if (link.state === 'stale') {
    const ageMs = link.lastFrameReceivedAt === null ? 0 : Math.max(0, now - link.lastFrameReceivedAt)
    return `遥测停滞 · ${(ageMs / 1000).toFixed(1)} s`
  }
  const ageMs = link.lastFrameReceivedAt === null ? 0 : Math.max(0, now - link.lastFrameReceivedAt)
  return `实时 · ${(ageMs / 1000).toFixed(1)} s`
}

function configuredHalPort(config: AppConfig) {
  try {
    const url = new URL(config.hal.baseUrl)
    if (url.port) return url.port
    return url.protocol === 'https:' ? '443' : '80'
  } catch {
    return '未配置'
  }
}

/** 硬件状态行只依赖这些 frame 字段，便于细粒度订阅。 */
export type HardwareStatusFrameInput = Pick<
  TelemetryFrame,
  'halOk' | 'wsOk' | 'cameras' | 'forceStatus' | 'gripperStatus' | 'teleopHands' | 'picoTeleop'
>

function unknownRows(frame: HardwareStatusFrameInput, config: AppConfig): HardwareStatusRow[] {
  const port = configuredHalPort(config)
  const forceIsHkvl = config.force.source === 'hkvl_serial' || frame.forceStatus?.source === 'hkvl_serial'
  const rows: HardwareStatusRow[] = [
    { key: 'hal', name: 'HAL Service', value: `${port} · 状态未知`, tone: 'unknown' },
    { key: 'force-left', name: forceIsHkvl ? 'HKVL 左臂' : 'ATI 左臂', value: '--', tone: 'unknown' },
    { key: 'force-right', name: forceIsHkvl ? 'HKVL 右臂' : 'ATI 右臂', value: '--', tone: 'unknown' },
    { key: 'camera-global', name: '相机 全局', value: '--', tone: 'unknown' },
    { key: 'camera-wrist-left', name: '相机 左腕', value: '--', tone: 'unknown' },
    { key: 'camera-wrist-right', name: '相机 右腕', value: '--', tone: 'unknown' },
  ]
  if (config.cameras.microscopeEnabled) {
    rows.push({ key: 'camera-microscope', name: '相机 显微', value: '--', tone: 'unknown' })
  }
  rows.push(
    isPicoTeleop(config)
      ? { key: 'pico-teleop', name: 'PICO-4 遥操作', value: '--', tone: 'unknown' }
      : { key: 'omega7', name: 'Omega.7 左/右', value: '--', tone: 'unknown' },
    { key: 'gripper', name: '夹爪 左/右', value: '--', tone: 'unknown' },
  )
  return rows
}

function forceRow(
  key: 'force-left' | 'force-right',
  name: string,
  configuredValue: string,
  side: ForceSideStatus | undefined,
): HardwareStatusRow {
  const port = side?.port || configuredValue
  const value = side?.sampleHz === undefined ? port : `${port} · ${Math.round(side.sampleHz)} Hz`
  if (!side) return { key, name, value, tone: 'unknown' }
  if (side.connected === false || side.healthy === false) return { key, name, value, tone: 'error' }
  if (side.healthy === true) return { key, name, value, tone: 'ok' }
  return { key, name, value, tone: 'warn' }
}

function cameraRow(key: string, name: string, camera: CameraTelemetry | undefined, targetFps = 30): HardwareStatusRow {
  if (!camera) return { key, name, value: '--', tone: 'error' }
  const value = `${camera.fps.toFixed(1)} Hz`
  if (camera.health === 'error') return { key, name, value, tone: 'error' }
  if (camera.health !== 'ok') return { key, name, value, tone: 'unknown' }
  const minOkFps = 25 * (targetFps / 30)
  return { key, name, value, tone: camera.fps >= minOkFps ? 'ok' : 'warn' }
}

function picoTeleopRow(frame: Pick<TelemetryFrame, 'picoTeleop'>): HardwareStatusRow {
  const pico = frame.picoTeleop
  if (!pico) return { key: 'pico-teleop', name: 'PICO-4 遥操作', value: '待连接', tone: 'unknown' }
  if (pico.estopLatched || pico.forceLatched) {
    return { key: 'pico-teleop', name: 'PICO-4 遥操作', value: '安全锁存', tone: 'error' }
  }
  if (pico.error) {
    return { key: 'pico-teleop', name: 'PICO-4 遥操作', value: '异常', tone: 'error' }
  }
  if (!pico.running && !pico.active) {
    return { key: 'pico-teleop', name: 'PICO-4 遥操作', value: '未连接', tone: 'warn' }
  }
  if (pico.watchdogTripped || !pico.connected) {
    return { key: 'pico-teleop', name: 'PICO-4 遥操作', value: `${pico.source} · 等待手柄`, tone: 'warn' }
  }
  return {
    key: 'pico-teleop',
    name: 'PICO-4 遥操作',
    value: `${pico.gearName || `档位${pico.gearIndex + 1}`}${pico.rotationLocked ? ' · 锁旋' : ''}`,
    tone: 'ok',
  }
}

function omegaRow(frame: Pick<TelemetryFrame, 'teleopHands'>): HardwareStatusRow {
  const hands = frame.teleopHands
  if (hands.length < 2) return { key: 'omega7', name: 'Omega.7 左/右', value: '--', tone: 'unknown' }
  const ready = hands.filter((hand) => hand.connected && hand.lastReadOk).length
  const logicalDisconnected = hands.some((hand) => hand.message.toLowerCase().includes('logical'))
  const physicallyDisconnected = hands.some((hand) => !hand.connected && !hand.message.toLowerCase().includes('logical'))
  const tone: HardwareStatusTone = physicallyDisconnected
    ? 'error'
    : logicalDisconnected || hands.some((hand) => !hand.lastReadOk)
      ? 'warn'
      : 'ok'
  return {
    key: 'omega7',
    name: 'Omega.7 左/右',
    value: logicalDisconnected && ready === 0 ? '逻辑未连接' : `读取 ${ready}/2`,
    tone,
  }
}

/** HAL worker 入队即置 ok=true，该消息尚不代表串口执行或位置反馈。 */
export function gripperFeedbackIsQueued(side: GripperSideStatus | undefined) {
  return side?.message === 'queued native gripper command'
}

function gripperRow(frame: Pick<TelemetryFrame, 'gripperStatus'>): HardwareStatusRow {
  const status = frame.gripperStatus
  const sides: Array<GripperSideStatus | undefined> = [status?.sides?.left, status?.sides?.right]
  const ready = sides.filter((side) => side?.ok === true && !gripperFeedbackIsQueued(side)).length
  if (status?.pgeaManaged) {
    const anyCritical = sides.some((side) => side?.thermalState === 'critical' || side?.ok === false || (side?.errorCode ?? 0) !== 0)
    const anyWarn = sides.some((side) => side?.thermalState === 'warning' || side?.thermalState === 'derated' || side?.disableLatched)
    if (anyCritical) {
      return { key: 'gripper', name: 'PGEA 夹爪 左/右', value: `异常 · 反馈 ${ready}/2`, tone: 'error' }
    }
    if (status.running === true && ready === 2) {
      return {
        key: 'gripper',
        name: 'PGEA 夹爪 左/右',
        value: anyWarn ? '反馈 2/2 · 温度/锁存注意' : '反馈 2/2',
        tone: anyWarn ? 'warn' : 'ok',
      }
    }
    return {
      key: 'gripper',
      name: 'PGEA 夹爪 左/右',
      value: status.running ? `反馈 ${ready}/2 · 待确认` : '未连接',
      tone: 'warn',
    }
  }
  if (sides.some((side) => side?.ok === false)) {
    return { key: 'gripper', name: '夹爪 左/右', value: `反馈 ${ready}/2`, tone: 'error' }
  }
  // 反馈健康 ≠ 使能：排队接受不能计入两侧正常反馈。
  if (status?.running === true && ready === 2) {
    return { key: 'gripper', name: '夹爪 左/右', value: '反馈 2/2', tone: 'ok' }
  }
  return {
    key: 'gripper',
    name: '夹爪 左/右',
    value: status?.running ? `反馈 ${ready}/2 · 待确认` : '未激活 · 未验证',
    tone: 'warn',
  }
}

export function deriveHardwareStatusRows(
  frame: HardwareStatusFrameInput,
  config: AppConfig,
  link: TelemetryLinkStatus,
): HardwareStatusRow[] {
  if (!telemetryLinkIsLive(link)) return unknownRows(frame, config)

  const forceIsHkvl = config.force.source === 'hkvl_serial' || frame.forceStatus?.source === 'hkvl_serial'
  const leftForce = frame.forceStatus?.sides?.left
  const rightForce = frame.forceStatus?.sides?.right

  const rows: HardwareStatusRow[] = [
    {
      key: 'hal',
      name: 'HAL Service',
      value: configuredHalPort(config),
      tone: frame.halOk ? 'ok' : 'error',
    },
    forceRow(
      'force-left',
      forceIsHkvl ? 'HKVL 左臂' : 'ATI 左臂',
      forceIsHkvl ? config.force.serial.leftPort : config.force.leftIp,
      leftForce,
    ),
    forceRow(
      'force-right',
      forceIsHkvl ? 'HKVL 右臂' : 'ATI 右臂',
      forceIsHkvl ? config.force.serial.rightPort : config.force.rightIp,
      rightForce,
    ),
    cameraRow('camera-global', '相机 全局', frame.cameras.find((camera) => camera.key === 'global')),
    cameraRow('camera-wrist-left', '相机 左腕', frame.cameras.find((camera) => camera.key === 'wrist_left')),
    cameraRow('camera-wrist-right', '相机 右腕', frame.cameras.find((camera) => camera.key === 'wrist_right')),
  ]
  if (config.cameras.microscopeEnabled) {
    rows.push(
      cameraRow(
        'camera-microscope',
        '相机 显微',
        frame.cameras.find((camera) => camera.key === 'microscope'),
        microscopeCaptureFps(config),
      ),
    )
  }
  rows.push(isPicoTeleop(config) ? picoTeleopRow(frame) : omegaRow(frame))
  rows.push(gripperRow(frame))
  return rows
}
