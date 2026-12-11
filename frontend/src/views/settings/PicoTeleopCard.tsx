/*
 * PICO-4 双手柄 6-DoF 遥操作设置卡（默认优先轻量级 XRoboToolkit SDK，兼容 UDP 与 mock）。
 */
import { useState } from 'react'
import { Gamepad2, Lock, PlugZap, Unlock } from 'lucide-react'
import {
  connectPicoTeleop,
  disconnectPicoTeleop,
  setPicoTeleopFilter,
  setPicoTeleopGear,
  setPicoTeleopRotationLock,
  updatePicoTeleopConfig,
} from '../../api'
import {
  UiButton,
  UiField,
  UiInput,
  UiNumber,
  UiSelect,
  UiSpace,
  UiSwitch,
  UiTag,
} from '../../components/ui'
import { isPicoTeleop, PICO_TELEOP_FILTERS, PICO_TELEOP_PRESETS } from '../../data'
import { useTelemetryStore } from '../../stores/telemetry'
import { controlSafetyBlockReason } from '../../utils/controlSafety'
import type { AppConfig, ConnectionState, LogEntry, PicoTeleopStatus } from '../../types'
import { HardwareConfigCard, MetricBox } from './shared'
import { commandLog } from './sharedHelpers'

const TRANSPORT_OPTIONS = [
  { value: 'xrobotoolkit', label: 'XRoboToolkit SDK（轻量优先）' },
  { value: 'udp', label: '轻量 UDP 桥接（49100）' },
  { value: 'mock', label: '本地 Mock 仿真' },
]

const MODE_OPTIONS = [
  { value: 'hybrid', label: 'Hybrid（离合位姿 + 摇杆微调）' },
  { value: 'pose_clutch', label: 'Pose Clutch（仅离合位姿）' },
  { value: 'joystick_incremental', label: 'Joystick（仅摇杆增量）' },
]

const INPUT_FRAME_OPTIONS = [
  { value: 'openxr', label: 'OpenXR（XRoboToolkit 默认）' },
  { value: 'unity_lhs', label: 'Unity 左手系' },
  { value: 'ros_enu', label: 'ROS ENU（直通）' },
]

export function PicoTeleopCard({
  config,
  picoTeleop,
  updateConfig,
  focusHash,
  injectLog,
}: {
  config: AppConfig
  picoTeleop?: PicoTeleopStatus
  updateConfig: (patch: Partial<AppConfig>) => void
  focusHash: string
  injectLog: (level: 'DEBUG' | 'INFO' | 'WARNING' | 'ERROR', msg: string, channel?: LogEntry['channel']) => void
}) {
  const [busy, setBusy] = useState(false)
  const [statusNotice, setStatusNotice] = useState('')
  const controlBlockReason = useTelemetryStore((state) => controlSafetyBlockReason(state))

  const usePico = isPicoTeleop(config)
  const picoCfg = config.teleop.pico!
  const running = Boolean(picoTeleop?.running || picoTeleop?.active)
  const activePreset =
    picoTeleop?.gearPreset
    ?? PICO_TELEOP_PRESETS[picoTeleop?.gearIndex ?? -1]?.key
    ?? picoCfg.activePreset
    ?? 'normal'
  const activePresetMeta = PICO_TELEOP_PRESETS.find((item) => item.key === activePreset) ?? PICO_TELEOP_PRESETS[2]
  const rotationLocked = picoTeleop?.rotationLocked ?? picoCfg.rotationLocked ?? false
  const filterType = picoTeleop?.filterType ?? picoCfg.filter?.method ?? 'one_euro'
  const leftHand = picoTeleop?.left
  const rightHand = picoTeleop?.right

  const cardState: ConnectionState = !usePico
    ? 'pending'
    : picoTeleop?.estopLatched || picoTeleop?.forceLatched || Boolean(picoTeleop?.error)
      ? 'error'
      : running && picoTeleop?.connected && !picoTeleop?.watchdogTripped
        ? 'ok'
        : running
          ? 'warn'
          : 'pending'

  const updatePicoCfg = (patch: Partial<NonNullable<AppConfig['teleop']['pico']>>) => {
    updateConfig({
      teleop: {
        ...config.teleop,
        pico: { ...picoCfg, ...patch },
      },
    })
  }

  const runAction = async (label: string, fn: () => Promise<unknown>, requireSafety = false) => {
    if (requireSafety) {
      const reason = controlSafetyBlockReason(useTelemetryStore.getState())
      if (reason) {
        setStatusNotice(reason)
        injectLog('WARNING', `PICO-4 ${label}受阻：${reason}`, '[HAL]')
        return
      }
    }
    setBusy(true)
    setStatusNotice('')
    try {
      await fn()
      commandLog(injectLog, '[HAL]', `PICO-4 ${label}`)
    } catch (error) {
      const msg = error instanceof Error ? error.message : String(error)
      setStatusNotice(msg)
      injectLog('ERROR', `PICO-4 ${label}失败：${msg}`, '[HAL]')
    } finally {
      setBusy(false)
    }
  }

  return (
    <HardwareConfigCard
      id="teleop-pico"
      focusHash={focusHash}
      icon={<Gamepad2 size={20} />}
      title="PICO-4 双手柄遥操作"
      subtitle={`数据源 ${picoCfg.source} · ${picoCfg.mode} · ${picoCfg.loopHz} Hz · 看门狗 ${picoCfg.watchdogMs} ms`}
      state={cardState}
      wide
      badges={
        <>
          <UiTag tone={usePico ? 'processing' : 'muted'}>{usePico ? '当前主遥操作源' : '备用源（当前为 Omega.7）'}</UiTag>
          <UiTag tone={running ? (picoTeleop?.connected ? 'success' : 'warning') : 'muted'}>
            {running ? (picoTeleop?.connected ? '手柄在线' : '等待手柄帧') : '未启动'}
          </UiTag>
          {picoTeleop?.watchdogTripped && <UiTag tone="warning">看门狗超时归零</UiTag>}
          {picoTeleop?.estopLatched && <UiTag tone="error">急停锁存</UiTag>}
          {picoTeleop?.forceLatched && <UiTag tone="error">力安全锁存</UiTag>}
        </>
      }
      actions={
        <UiSpace wrap>
          <UiButton
            variant={running ? 'default' : 'primary'}
            icon={<PlugZap size={15} />}
            loading={busy}
            disabled={!running && Boolean(controlBlockReason)}
            onClick={() =>
              void runAction(
                running ? '断开遥操作' : '连接遥操作',
                () => (running ? disconnectPicoTeleop() : connectPicoTeleop()),
                !running,
              )
            }
          >
            {running ? '断开 PICO-4' : '连接 PICO-4'}
          </UiButton>
          <UiButton
            icon={rotationLocked ? <Lock size={15} /> : <Unlock size={15} />}
            disabled={busy}
            onClick={() =>
              void runAction(rotationLocked ? '解锁旋转' : '锁定旋转', async () => {
                updatePicoCfg({ rotationLocked: !rotationLocked })
                await setPicoTeleopRotationLock(!rotationLocked)
              })
            }
          >
            {rotationLocked ? '旋转已锁定' : '锁定旋转'}
          </UiButton>
        </UiSpace>
      }
    >
      {controlBlockReason && <div role="status" className="ui-alert ui-alert-warning">{controlBlockReason}</div>}
      {statusNotice && <div role="status" className="ui-alert ui-alert-warning">{statusNotice}</div>}
      {picoTeleop?.error && <div role="alert" className="ui-alert ui-alert-danger">{picoTeleop.error}</div>}

      <div className="hardware-metric-grid">
        <MetricBox
          label="活动遥操作源"
          value={usePico ? 'PICO-4' : 'Omega.7'}
          hint={picoTeleop?.sdkAvailable === false ? '未检测到 xrobotoolkit_sdk' : `传输：${picoCfg.source}`}
          tone={usePico ? 'ok' : 'neutral'}
        />
        <MetricBox
          label="左手手柄"
          value={leftHand?.tracked ? (leftHand.clutch ? '离合按住' : '追踪就绪') : '未追踪'}
          hint={
            leftHand
              ? `扳机 ${((leftHand.trigger ?? 0) * 100).toFixed(0)}%${leftHand.gripperSynced === false ? ' · 夹爪待对位' : ''} · 摇杆 (${(leftHand.stick?.[0] ?? 0).toFixed(2)}, ${(leftHand.stick?.[1] ?? 0).toFixed(2)})`
              : '等待状态'
          }
          tone={leftHand?.tracked ? 'ok' : 'neutral'}
        />
        <MetricBox
          label="右手手柄"
          value={rightHand?.tracked ? (rightHand.clutch ? '离合按住' : '追踪就绪') : '未追踪'}
          hint={
            rightHand
              ? `扳机 ${((rightHand.trigger ?? 0) * 100).toFixed(0)}%${rightHand.gripperSynced === false ? ' · 夹爪待对位' : ''} · 摇杆 (${(rightHand.stick?.[0] ?? 0).toFixed(2)}, ${(rightHand.stick?.[1] ?? 0).toFixed(2)})`
              : '等待状态'
          }
          tone={rightHand?.tracked ? 'ok' : 'neutral'}
        />
        <MetricBox
          label="当前档位"
          value={picoTeleop?.gearName ?? activePresetMeta.label}
          hint={`缩放 ×${(picoTeleop?.gearScale ?? activePresetMeta.scale).toFixed(3)}`}
        />
        <MetricBox
          label="控制频率 / 帧龄"
          value={picoTeleop ? `${(picoTeleop.loopHz ?? 0).toFixed(0)} Hz` : '--'}
          hint={picoTeleop?.frameAgeMs != null ? `帧龄 ${picoTeleop.frameAgeMs.toFixed(0)} ms · 收帧 ${picoTeleop.framesReceived ?? 0}` : '无输入帧'}
        />
        <MetricBox
          label="抗抖滤波"
          value={PICO_TELEOP_FILTERS.find((f) => f.value === filterType)?.label ?? filterType}
          hint={rotationLocked ? '旋转轴已锁定（仅平移）' : '6-DoF 全自由度'}
        />
      </div>

      <div style={{ margin: '10px 0' }}>
        <div className="hardware-subtitle-row" style={{ marginBottom: 6 }}>
          <b>5 档精细速度切换</b>
          <span>左手 X 键循环切档、Y 键锁旋，或此处直接选择微操比例</span>
        </div>
        <UiSpace size={6} wrap>
          {PICO_TELEOP_PRESETS.map((preset) => (
            <UiButton
              key={preset.key}
              variant={activePreset === preset.key ? 'primary' : 'default'}
              disabled={busy}
              onClick={() =>
                void runAction(`切换至 ${preset.label}`, async () => {
                  updatePicoCfg({ activePreset: preset.key })
                  await setPicoTeleopGear(preset.key)
                })
              }
            >
              {preset.label}
            </UiButton>
          ))}
        </UiSpace>
      </div>

      <div className="hardware-form-grid hardware-form-grid-compact ui-form">
        <UiField label="主遥操作器">
          <UiSelect
            value={config.teleop.source ?? 'pico'}
            options={[
              { value: 'pico', label: 'PICO-4 双手柄（默认）' },
              { value: 'omega7', label: 'Omega.7 传统主手' },
            ]}
            onChange={(value) => updateConfig({ teleop: { ...config.teleop, source: value as 'pico' | 'omega7' } })}
          />
        </UiField>
        <UiField label="PICO 数据源">
          <UiSelect
            value={picoCfg.source}
            options={TRANSPORT_OPTIONS}
            onChange={(value) => updatePicoCfg({ source: value as 'xrobotoolkit' | 'udp' | 'mock' })}
          />
        </UiField>
        <UiField label="控制模式">
          <UiSelect
            value={picoCfg.mode}
            options={MODE_OPTIONS}
            onChange={(value) => {
              const mode = value as 'hybrid' | 'pose_clutch' | 'joystick_incremental'
              updatePicoCfg({ mode })
              void updatePicoTeleopConfig({ mode }).catch(() => undefined)
            }}
          />
        </UiField>
        <UiField label="输入坐标系">
          <UiSelect
            value={picoCfg.inputFrame}
            options={INPUT_FRAME_OPTIONS}
            onChange={(value) => {
              const inputFrame = value as 'openxr' | 'unity_lhs' | 'ros_enu'
              updatePicoCfg({ inputFrame })
              void updatePicoTeleopConfig({ inputFrame }).catch(() => undefined)
            }}
          />
        </UiField>
        <UiField label="抗抖滤波">
          <UiSelect
            value={filterType}
            options={[...PICO_TELEOP_FILTERS]}
            onChange={(value) => {
              updatePicoCfg({ filter: { ...picoCfg.filter, method: value } })
              void setPicoTeleopFilter(value).catch(() => undefined)
            }}
          />
        </UiField>
        <UiField label="离合模式">
          <UiSelect
            value={picoCfg.clutch.mode}
            options={[
              { value: 'hold', label: '按住生效 (hold)' },
              { value: 'toggle', label: '点按切换 (toggle)' },
            ]}
            onChange={(value) => {
              const clutch = { ...picoCfg.clutch, mode: value as 'hold' | 'toggle' }
              updatePicoCfg({ clutch })
              void updatePicoTeleopConfig({ clutch }).catch(() => undefined)
            }}
          />
        </UiField>
        <UiField label="SDK 模块名">
          <UiInput
            value={picoCfg.sdkModule}
            onChange={(event) => updatePicoCfg({ sdkModule: event.target.value })}
          />
        </UiField>
        <UiField label="UDP 端口">
          <UiNumber
            min={1024}
            max={65535}
            value={picoCfg.udpPort}
            onChange={(value) => updatePicoCfg({ udpPort: Number(value ?? 49100) })}
          />
        </UiField>
        <UiField label="看门狗超时 ms">
          <UiNumber
            min={50}
            max={2000}
            value={picoCfg.watchdogMs}
            onChange={(value) => {
              const watchdogMs = Number(value ?? 200)
              updatePicoCfg({ watchdogMs })
              void updatePicoTeleopConfig({ watchdogMs }).catch(() => undefined)
            }}
          />
        </UiField>
        <UiField label="控制循环 Hz">
          <UiNumber
            min={10}
            max={100}
            value={picoCfg.loopHz}
            onChange={(value) => updatePicoCfg({ loopHz: Number(value ?? 50) })}
          />
        </UiField>
        <UiField label="平移死区 mm">
          <UiNumber
            min={0}
            max={20}
            step={0.1}
            value={Number((picoCfg.deadzone.translationM * 1000).toFixed(2))}
            onChange={(value) => {
              const deadzone = { ...picoCfg.deadzone, translationM: Math.max(0, Number(value ?? 0.5)) / 1000 }
              updatePicoCfg({ deadzone })
              void updatePicoTeleopConfig({ deadzone }).catch(() => undefined)
            }}
          />
        </UiField>
        <UiField label="夹爪扳机反向">
          <UiSwitch
            checked={picoCfg.gripper.invertTrigger}
            checkedChildren="捏紧闭合"
            unCheckedChildren="捏紧张开"
            onChange={(value) => {
              const gripper = { ...picoCfg.gripper, invertTrigger: value }
              updatePicoCfg({ gripper })
              void updatePicoTeleopConfig({ gripper }).catch(() => undefined)
            }}
          />
        </UiField>
        <UiField label="允许 B 键回原点">
          <UiSwitch
            checked={picoCfg.allowBButtonReturnHome}
            checkedChildren="允许"
            unCheckedChildren="安全禁用"
            onChange={(value) => {
              updatePicoCfg({ allowBButtonReturnHome: value })
              void updatePicoTeleopConfig({ allowBButtonReturnHome: value }).catch(() => undefined)
            }}
          />
        </UiField>
      </div>
    </HardwareConfigCard>
  )
}
