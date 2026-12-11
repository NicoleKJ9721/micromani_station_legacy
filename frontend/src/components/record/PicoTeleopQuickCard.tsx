/*
 * 录制侧边栏 PICO-4 遥操作快捷面板：提供 5 档速度、旋转锁定、7 种抗抖滤波及快速启停。
 */
import { useState } from 'react'
import { Gamepad2, Lock, Unlock } from 'lucide-react'
import {
  connectPicoTeleop,
  disconnectPicoTeleop,
  setPicoTeleopFilter,
  setPicoTeleopGear,
  setPicoTeleopRotationLock,
} from '../../api'
import { isPicoTeleop, PICO_TELEOP_FILTERS, PICO_TELEOP_PRESETS } from '../../data'
import { useTelemetryStore } from '../../stores/telemetry'
import { UiButton, UiCard, UiTag } from '../ui'

export default function PicoTeleopQuickCard() {
  const config = useTelemetryStore((state) => state.config)
  const pico = useTelemetryStore((state) => state.frame.picoTeleop)
  const injectLog = useTelemetryStore((state) => state.sendBackendCommandLog)
  const [busy, setBusy] = useState(false)

  if (!isPicoTeleop(config)) return null

  const activePreset =
    pico?.gearPreset
    ?? PICO_TELEOP_PRESETS[pico?.gearIndex ?? -1]?.key
    ?? config.teleop.pico?.activePreset
    ?? 'normal'
  const rotationLocked = pico?.rotationLocked ?? config.teleop.pico?.rotationLocked ?? false
  const filterType = pico?.filterType ?? config.teleop.pico?.filter?.method ?? 'one_euro'
  const running = Boolean(pico?.running || pico?.active)

  const run = async (fn: () => Promise<unknown>, label: string) => {
    setBusy(true)
    try {
      await fn()
    } catch (error) {
      injectLog('WARNING', `PICO-4 ${label}失败：${error instanceof Error ? error.message : String(error)}`, '[HAL]')
    } finally {
      setBusy(false)
    }
  }

  return (
    <UiCard
      title="PICO-4 遥操作"
      extra={
        <UiTag tone={!running ? 'muted' : pico?.connected && !pico?.watchdogTripped ? 'success' : 'warning'}>
          {!running ? '未连接' : pico?.watchdogTripped ? '看门狗超时' : pico?.connected ? `${pico.source}` : '等待手柄'}
        </UiTag>
      }
    >
      <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
        <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
          <UiButton
            variant={running ? 'default' : 'primary'}
            icon={<Gamepad2 size={13} />}
            loading={busy}
            onClick={() => void run(() => (running ? disconnectPicoTeleop() : connectPicoTeleop()), running ? '断开' : '连接')}
          >
            {running ? '断开 PICO-4' : '连接 PICO-4'}
          </UiButton>
          <UiButton
            icon={rotationLocked ? <Lock size={13} /> : <Unlock size={13} />}
            disabled={busy}
            onClick={() => void run(() => setPicoTeleopRotationLock(!rotationLocked), '旋转锁定')}
          >
            {rotationLocked ? '旋转已锁' : '旋转自由'}
          </UiButton>
        </div>

        <div>
          <div style={{ fontSize: 11, color: 'var(--color-text-muted)', marginBottom: 4 }}>速度档位（5 档精细缩放）</div>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(5, minmax(0, 1fr))', gap: 4 }}>
            {PICO_TELEOP_PRESETS.map((preset) => (
              <UiButton
                key={preset.key}
                variant={activePreset === preset.key ? 'primary' : 'default'}
                disabled={busy}
                title={preset.label}
                onClick={() => void run(() => setPicoTeleopGear(preset.key), `切档 ${preset.shortLabel}`)}
              >
                {preset.shortLabel}
              </UiButton>
            ))}
          </div>
        </div>

        <label style={{ display: 'block' }}>
          <span style={{ display: 'block', fontSize: 11, color: 'var(--color-text-muted)', marginBottom: 4 }}>抗抖滤波</span>
          <select
            className="ui-select"
            aria-label="PICO-4 抗抖滤波"
            style={{ width: '100%' }}
            value={filterType}
            disabled={busy}
            onChange={(event) => void run(() => setPicoTeleopFilter(event.target.value), '切换滤波')}
          >
            {PICO_TELEOP_FILTERS.map((item) => (
              <option key={item.value} value={item.value}>
                {item.label}
              </option>
            ))}
          </select>
        </label>

        {pico && (
          <div style={{ fontSize: 11, color: 'var(--color-text-muted)', display: 'flex', justifyContent: 'space-between' }}>
            <span>左:{pico.left?.tracked ? (pico.left.clutch ? '离合' : '就绪') : '离线'}</span>
            <span>右:{pico.right?.tracked ? (pico.right.clutch ? '离合' : '就绪') : '离线'}</span>
            <span>{(pico.loopHz ?? 0).toFixed(0)} Hz</span>
          </div>
        )}
      </div>
    </UiCard>
  )
}
