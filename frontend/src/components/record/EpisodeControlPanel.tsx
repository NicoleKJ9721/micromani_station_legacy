import type { Participation } from '../../types'
import { ParticipationSelector } from '../ParticipationSelector'
/*
 * 阅读导航 01｜入口与界面
 * 职责：提供录制会话、episode 保存/丢弃及复位流程的主要操作入口。
 * 先看：EpisodeControlPanelProps → EpisodeControlPanel。
 * 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。
 */
import { Crosshair } from 'lucide-react'
import React from 'react'
import { gripperStartOpenTargetMm, hardwareSideForOperatorSide } from '../../data'
import { motionSideReturnOriginReady } from '../../motionReturnReady'
import { useTelemetryStore } from '../../stores/telemetry'
import { UiButton, UiCard, UiProgress, UiSpin } from '../ui'

const PRESET_TASKS = [
  { value: 'Assemble ICF target component', label: 'Assemble ICF target component' },
  { value: 'Pick and place micro component', label: 'Pick and place micro component' },
  { value: 'Precision insertion task', label: 'Precision insertion task' },
]

const phaseConfig = {
  interrupted: { label: '采集中断，待核验；未保存片段可保存或丢弃', color: 'var(--color-warning-text)', barColor: 'var(--color-warning)' },
  idle: { label: '就绪', color: 'var(--color-text-muted)', barColor: 'var(--color-border)' },
  starting: { label: '准备中，请等待“录制中”后再操作', color: 'var(--color-primary)', barColor: 'var(--color-primary)' },
  recording: { label: '录制中', color: 'var(--color-danger-text)', barColor: 'var(--color-danger)' },
  reviewing: { label: '质检中', color: 'var(--color-warning-text)', barColor: 'var(--color-warning)' },
  resetting: { label: '复位中', color: 'var(--color-info-text)', barColor: 'var(--color-info)' },
  saving: { label: '保存中', color: 'var(--color-primary)', barColor: 'var(--color-primary)' },
  discarding: { label: '丢弃中，等待遥操作停止', color: 'var(--color-primary)', barColor: 'var(--color-primary)' },
  finishing: { label: '结束中', color: 'var(--color-success-text)', barColor: 'var(--color-success)' },
}

const kbdStyle: React.CSSProperties = {
  background: 'rgba(255,255,255,0.15)',
  border: '1px solid rgba(255,255,255,0.3)',
  borderRadius: 3,
  padding: '0 4px',
  fontSize: 10,
  fontFamily: 'monospace',
}

const HINTS = [
  { key: 'Ctrl', desc: '单独按下并松开以切换离合器' },
  { key: '1/2/3', desc: '速度粗/中/细' },
  { key: 'R', desc: '回工作原点' },
]
/** 格式化对应数值用于界面展示。 */
const formatTime = (s: number) =>
  `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(Math.floor(s % 60)).padStart(2, '0')}.${Math.floor((s % 1) * 10)}`

// 录制起点检查要求夹爪目标与实际开口接近配置的起始开度（PGEA 默认 10 mm，Jodell 默认 26 mm），低于目标 -1 mm 时先弹窗提示张开。
const GRIPPER_START_TOLERANCE_MM = 1

interface EpisodeControlPanelProps {
  onStartSession: () => void
}
/** 渲染当前界面单元，并连接所需数据。 */
export default function EpisodeControlPanel({ onStartSession }: EpisodeControlPanelProps) {
  const participation: Participation = useTelemetryStore((s) => s.recordSession.participation) ?? { version: 'appstation.participation.v1', arms: [], grippers: [] }
  const setParticipation = useTelemetryStore((s) => s.setRecordParticipation)
  const phase = useTelemetryStore((s) => s.recordSession.phase)
  const startError = useTelemetryStore((s) => s.recordSession.startError)
  const elapsedS = useTelemetryStore((s) => s.recordSession.recorderElapsedS)
  const totalS = useTelemetryStore((s) => s.recordSession.recorderTotalS)
  const episodeTimeS = useTelemetryStore((s) => s.recordSession.episodeTimeS)
  const resetTimeS = useTelemetryStore((s) => s.recordSession.resetTimeS)
  const task = useTelemetryStore((s) => s.recordSession.task)
  const setTask = useTelemetryStore((s) => s.setRecordTask)
  const datasetName = useTelemetryStore((s) => s.recordSession.datasetName)
  const setDatasetName = useTelemetryStore((s) => s.setRecordDatasetName)
  const currentEpisode = useTelemetryStore((s) => s.recordSession.currentEpisode)
  const savedEpisodes = useTelemetryStore((s) => s.recordSession.savedEpisodes)
  const sessionSavedEpisodes = useTelemetryStore((s) => s.recordSession.sessionSavedEpisodes)
  const targetEpisodes = useTelemetryStore((s) => s.recordSession.targetEpisodes)
  const saveRecordEpisode = useTelemetryStore((s) => s.saveRecordEpisode)
  const discardRecordEpisode = useTelemetryStore((s) => s.discardRecordEpisode)
  const finishRecordSession = useTelemetryStore((s) => s.finishRecordSession)
  const skipRecordReset = useTelemetryStore((s) => s.skipRecordReset)
  const toggleRecordClutch = useTelemetryStore((s) => s.toggleRecordClutch)
  const setRecordSpeedMode = useTelemetryStore((s) => s.setRecordSpeedMode)
  const returnRecordMotionOrigin = useTelemetryStore((s) => s.returnRecordMotionOrigin)
  const motionEnabled = useTelemetryStore((s) => s.frame.motionEnabled)
  const motionAxisEnabled = useTelemetryStore((s) => s.frame.motionAxisEnabled)
  const resetReady = useTelemetryStore((s) => s.recordSession.resetReady)
  const returnOriginInFlight = useTelemetryStore((s) => s.recordSession.returnOriginInFlight)
  const [pendingOriginSide, setPendingOriginSide] = React.useState<'left' | 'right' | null>(null)
  const config = useTelemetryStore((s) => s.config)
  const gripperStartTargetMm = gripperStartOpenTargetMm(config)
  const gripperStartOpenThresholdMm = Math.max(0, gripperStartTargetMm - GRIPPER_START_TOLERANCE_MM)
  const gripperPositions = useTelemetryStore((s) => s.frame.gripperPositions)
  const issueManualGripperMove = useTelemetryStore((s) => s.issueManualGripperMove)
  const [gripperPrompt, setGripperPrompt] = React.useState<'start' | 'skip' | null>(null)
  // 后端要求参与夹爪起点接近配置目标开度（PGEA 为 10 mm / Jodell 为 26 mm）；开始前先提示张开。
  const gripperMm = (side: 'left' | 'right') => gripperPositions[hardwareSideForOperatorSide(side) === 'left' ? 0 : 1]
  const closedGrippers = participation.grippers.filter((side) => {
    const mm = gripperMm(side)
    return typeof mm === 'number' && mm >= 0 && mm < gripperStartOpenThresholdMm
  })
  const runStartAction = (action: 'start' | 'skip') => (action === 'start' ? onStartSession() : skipRecordReset())
  const guardGripperOpen = (action: 'start' | 'skip') => {
    if (closedGrippers.length) {
      setGripperPrompt(action)
      return
    }
    runStartAction(action)
  }

  // 开始会话和跳过复位共用：后端起点检查拒绝时显示原因；遥操作此时未接管夹爪，界面上直接张开。
  const startErrorAlert = (title: string) => (
    <div role="alert" style={{ color: 'var(--color-danger-text)', background: 'var(--color-danger-light)', border: '1px solid var(--color-danger-border)', borderRadius: 4, padding: 8, overflowWrap: 'anywhere' }}>
      <strong>{title}</strong>
      <div>{startError}</div>
      {participation.grippers.length > 0 && (
        <div style={{ marginTop: 6 }}>
          <div style={{ fontSize: 11, marginBottom: 4 }}>夹爪要张开到 {gripperStartTargetMm} mm；遥操作夹爪输入也要完全张开，再点开始。</div>
          <UiButton
            block
            onClick={() => participation.grippers.forEach((side) => issueManualGripperMove(hardwareSideForOperatorSide(side), 'open'))}
          >
            张开夹爪
          </UiButton>
        </div>
      )}
    </div>
  )

  const cfg = phaseConfig[phase]
  const busy = phase === 'starting' || phase === 'saving' || phase === 'discarding' || phase === 'finishing'
  const progressTotalS =
    totalS >= 0 ? totalS : phase === 'recording' ? episodeTimeS : phase === 'resetting' ? resetTimeS : -1
  const phasePercent = progressTotalS > 0 ? Math.max(0, Math.min(100, Math.round((elapsedS / progressTotalS) * 100))) : 0
  const leftHardwareSide = hardwareSideForOperatorSide('left')
  const rightHardwareSide = hardwareSideForOperatorSide('right')
  const leftReturnReady = motionSideReturnOriginReady(leftHardwareSide, motionEnabled, motionAxisEnabled)
  const rightReturnReady = motionSideReturnOriginReady(rightHardwareSide, motionEnabled, motionAxisEnabled)
  const handleReturnOrigin = async (side: 'left' | 'right') => {
    const hardwareSide = hardwareSideForOperatorSide(side)
    if (!motionSideReturnOriginReady(hardwareSide, motionEnabled, motionAxisEnabled)) return
    setPendingOriginSide(side)
    try {
      await returnRecordMotionOrigin(hardwareSide)
    } finally {
      setPendingOriginSide(null)
    }
  }

  return (
    <UiCard title="录制控制" bodyStyle={{ padding: '10px 12px' }}>
      <label style={{ display: 'block', marginBottom: 8 }}>
        <span style={{ display: 'block', fontSize: 11, fontWeight: 700, color: 'var(--color-text-muted)', marginBottom: 4 }}>任务描述</span>
        <select
          className="ui-select"
          style={{ width: '100%' }}
          value={task}
          onChange={(event) => setTask(event.target.value)}
          disabled={phase !== 'idle'}
        >
          {PRESET_TASKS.map((item) => (
            <option key={item.value} value={item.value}>{item.label}</option>
          ))}
        </select>
      </label>
      <label style={{ display: 'block' }}>
        <span style={{ display: 'block', fontSize: 11, fontWeight: 700, color: 'var(--color-text-muted)', marginBottom: 4 }}>数据集名称</span>
        <input
          className="ui-input"
          style={{ width: '100%' }}
          value={datasetName}
          onChange={(event) => setDatasetName(event.target.value)}
          placeholder="micro_assembly_v1"
          disabled={phase !== 'idle'}
        />
      </label>

      <ParticipationSelector value={participation} onChange={setParticipation} disabled={phase !== 'idle'} />
      <hr className="ui-divider" />

      <div className="record-episode-progress-head" style={{ flexWrap: 'wrap' }}>
        <span title="流水编号从 000 开始，丢弃已保存片段不会回退">片段 #{String(currentEpisode).padStart(3, '0')}</span>
        <small>
          目标 {targetEpisodes} 条 / 累计保留 {savedEpisodes} 条 / 本次保留 {sessionSavedEpisodes} 条
        </small>
      </div>
      <UiProgress percent={targetEpisodes > 0 ? Math.min(100, Math.round((savedEpisodes / targetEpisodes) * 100)) : 0} />

      <hr className="ui-divider" />

      <div className="record-phase-row">
        <div>
          <div style={{ fontSize: 10, color: cfg.color }}>{cfg.label}</div>
          <div className="record-phase-time">{formatTime(elapsedS)}</div>
        </div>
        <div style={{ textAlign: 'right' }}>
          <div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>剩余</div>
          <div className="record-phase-remaining">
            {progressTotalS >= 0 ? formatTime(Math.max(0, progressTotalS - elapsedS)) : '--:--.-'}
          </div>
        </div>
      </div>
      <div
        role="progressbar"
        aria-label="当前阶段进度"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={phasePercent}
        style={{ background: 'var(--color-bg-app)', height: 6, borderRadius: 99, overflow: 'hidden', marginTop: 4 }}
      >
        <div style={{ width: `${phasePercent}%`, height: '100%', background: cfg.barColor }} />
      </div>

      <hr className="ui-divider" />

      {busy && (
        <div style={{ textAlign: 'center', padding: '8px 0' }}>
          <UiSpin />
          <div style={{ fontSize: 11, color: 'var(--color-text-muted)', marginTop: 4 }}>{cfg.label}</div>
        </div>
      )}

      {phase === 'idle' && (
        <div className="record-action-stack">
          {startError && startErrorAlert('录制启动失败')}
          <UiButton variant="primary" block disabled={!participation.arms.length} onClick={() => guardGripperOpen('start')}>
            开始采集会话
          </UiButton>
        </div>
      )}

      {(phase === 'recording' || phase === 'interrupted') && (
        <div className="record-action-stack">
          <div className="record-action-grid">
            <UiButton data-record-action="advance" variant="primary" onClick={saveRecordEpisode} block disabled={busy}>
              保存 <kbd style={kbdStyle}>Space</kbd>
            </UiButton>
            <UiButton data-record-action="discard" onClick={discardRecordEpisode} block disabled={busy}>
              丢弃重录
            </UiButton>
          </div>
          <UiButton data-record-action="finish" danger block onClick={finishRecordSession} disabled={busy}>
            ESC - 结束采集会话并 finalize()
          </UiButton>
        </div>
      )}

      {phase === 'resetting' && (
        <div className="record-action-stack">
          {startError && startErrorAlert('未能开始下一条')}
          <UiButton data-record-action="advance" variant="primary" block onClick={() => guardGripperOpen('skip')} disabled={busy || returnOriginInFlight || !resetReady}>
            跳过复位，立即开始
          </UiButton>
          <UiButton data-record-action="finish" danger block onClick={finishRecordSession} disabled={busy}>
            ESC - 结束采集会话并 finalize()
          </UiButton>
        </div>
      )}

      {phase === 'recording' && (
        <div className="record-shortcut-grid">
          {HINTS.map(({ key, desc }) => (
            <div key={key}>
              <kbd style={{ ...kbdStyle, background: 'rgba(0,0,0,0.12)', border: '1px solid rgba(0,0,0,0.2)', color: 'var(--color-text-secondary)' }}>
                {key}
              </kbd>
              <span>{desc}</span>
            </div>
          ))}
        </div>
      )}

      {phase !== 'idle' && (
        <div className="record-teleop-buttons">
          <UiButton onClick={toggleRecordClutch}>离合器</UiButton>
          <UiButton onClick={() => setRecordSpeedMode('coarse')}>粗</UiButton>
          <UiButton onClick={() => setRecordSpeedMode('medium')}>中</UiButton>
          <UiButton onClick={() => setRecordSpeedMode('fine')}>细</UiButton>
        </div>
      )}
      <hr className="ui-divider" />

      <div className="record-origin-actions">
        <UiButton
          icon={<Crosshair size={13} />}
          loading={pendingOriginSide === 'left'}
          disabled={busy || returnOriginInFlight || pendingOriginSide !== null || !leftReturnReady}
          onClick={() => void handleReturnOrigin('left')}
        >
          左从臂回工作原点
        </UiButton>
        <UiButton
          icon={<Crosshair size={13} />}
          loading={pendingOriginSide === 'right'}
          disabled={busy || returnOriginInFlight || pendingOriginSide !== null || !rightReturnReady}
          onClick={() => void handleReturnOrigin('right')}
        >
          右从臂回工作原点
        </UiButton>
      </div>

      {gripperPrompt && (
        <div style={{ position: 'fixed', inset: 0, background: 'rgba(0,0,0,0.35)', zIndex: 1000, display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
          <div role="dialog" aria-modal="true" aria-label="夹爪未张开" style={{ background: 'var(--color-bg-card)', borderRadius: 8, padding: 16, width: 320, boxShadow: '0 6px 24px rgba(0,0,0,0.2)' }}>
            <strong style={{ display: 'block', marginBottom: 8 }}>夹爪未张开</strong>
            <div style={{ fontSize: 12, marginBottom: 12 }}>
              录制起点要求夹爪张开到 {gripperStartTargetMm} mm：
              {participation.grippers.map((side) => {
                const mm = gripperMm(side)
                return (
                  <div key={side}>
                    {side === 'left' ? '左夹爪' : '右夹爪'}：{typeof mm === 'number' && mm >= 0 ? `${mm.toFixed(1)} mm` : '无读数'}
                  </div>
                )
              })}
            </div>
            <div className="record-action-stack">
              <UiButton
                variant="primary"
                block
                disabled={!closedGrippers.length}
                onClick={() => closedGrippers.forEach((side) => issueManualGripperMove(hardwareSideForOperatorSide(side), 'open'))}
              >
                张开夹爪
              </UiButton>
              <UiButton
                block
                disabled={closedGrippers.length > 0}
                onClick={() => {
                  const action = gripperPrompt
                  setGripperPrompt(null)
                  runStartAction(action)
                }}
              >
                {gripperPrompt === 'start' ? '已张开，开始采集会话' : '已张开，立即开始'}
              </UiButton>
              <UiButton block onClick={() => setGripperPrompt(null)}>取消</UiButton>
            </div>
          </div>
        </div>
      )}
    </UiCard>
  )
}
