/*
 * 阅读导航 01｜入口与界面
 * 职责：显示 MJPEG 相机流，处理加载、错误占位、全屏放大和手动刷新。
 * 先看：CameraPreviewProps → CameraPreview。
 * 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。
 */
import { useEffect, useRef, useState } from 'react'
import { Camera, Clock3, Maximize2, Minimize2 } from 'lucide-react'
import { useLiveCameraSnapshot } from '../hooks/useLiveCameraSnapshot'
import type { CameraTelemetry, DatasetCameraKeyApi } from '../types'
import { MetricPill } from './MetricPill'
import { UiTag, UiText } from './ui'

interface CameraPreviewProps {
  camera: CameraTelemetry
  streamKey?: DatasetCameraKeyApi
  streamWidth?: number
  allowFullscreen?: boolean
  compact?: boolean
  showGrid?: boolean
  showReticle?: boolean
  resolution?: string
  onClick?: () => void
  onPreviewHealthChange?: (health: CameraTelemetry['health']) => void
}

const cameraResolution: Record<DatasetCameraKeyApi, string> = {
  global: '640x480',
  wrist_left: '640x480',
  wrist_right: '640x480',
  microscope: '3840x2160',
  microscope_roi: '1024x1024',
}
/** 渲染当前界面单元，并连接所需数据。 */
export function CameraPreview({
  camera,
  streamKey,
  streamWidth,
  allowFullscreen,
  compact,
  showGrid,
  showReticle,
  resolution,
  onClick,
  onPreviewHealthChange,
}: CameraPreviewProps) {
  const frameRef = useRef<HTMLDivElement>(null)
  const [isFullscreen, setIsFullscreen] = useState(false)
  const effectiveKey: DatasetCameraKeyApi = streamKey ?? camera.key
  const effectiveWidth = isFullscreen
    ? effectiveKey === 'microscope'
      ? 1920
      : undefined
    : streamWidth ?? (compact && effectiveKey === 'microscope' ? 960 : undefined)
  const skewState = Math.abs(camera.timestampSkewMs) > 16 ? 'warn' : 'ok'
  const { liveImageEnabled, previewHealth, snapshotUrl, handleLoad, handleError } = useLiveCameraSnapshot(
    effectiveKey,
    camera.health,
    { width: effectiveWidth },
  )
  const gridVisible = showGrid ?? effectiveKey === 'global'
  const reticleVisible = showReticle ?? effectiveKey === 'global'
  const displayResolution = resolution ?? cameraResolution[effectiveKey]

  useEffect(() => {
    onPreviewHealthChange?.(previewHealth)
  }, [onPreviewHealthChange, previewHealth])

  useEffect(() => {
    if (!allowFullscreen || typeof document === 'undefined') return undefined
    const handleFsChange = () => setIsFullscreen(document.fullscreenElement === frameRef.current)
    document.addEventListener('fullscreenchange', handleFsChange)
    return () => document.removeEventListener('fullscreenchange', handleFsChange)
  }, [allowFullscreen])

  return (
    <section
      className={`camera-preview camera-preview-${effectiveKey} ${compact ? 'camera-preview-compact' : ''} ${onClick ? 'camera-preview-clickable' : ''}`}
      onClick={onClick}
      onKeyDown={(event) => {
        if (!onClick || (event.key !== 'Enter' && event.key !== ' ')) return
        event.preventDefault()
        onClick()
      }}
      role={onClick ? 'button' : undefined}
      tabIndex={onClick ? 0 : undefined}
    >
      <div
        ref={frameRef}
        className={`camera-frame camera-frame-${effectiveKey} ${liveImageEnabled && snapshotUrl ? 'camera-frame-live' : ''}`}
      >
        {liveImageEnabled && snapshotUrl && (
          <img
            className="camera-image"
            data-testid={`camera-image-${effectiveKey}`}
            src={snapshotUrl}
            alt={`${camera.label} live frame`}
            onLoad={handleLoad}
            onError={handleError}
          />
        )}
        {(!liveImageEnabled || !snapshotUrl) && (
          <div className="camera-placeholder">
            <Camera size={24} />
            <span>No signal</span>
          </div>
        )}
        {gridVisible && <div className="camera-grid" />}
        {reticleVisible && <div className="camera-reticle" />}
        {allowFullscreen && typeof document !== 'undefined' && document.fullscreenEnabled && (
          <button
            type="button"
            className="microscope-fullscreen"
            aria-label={isFullscreen ? `退出${camera.label}全屏` : `全屏查看${camera.label}`}
            onClick={(event) => {
              event.stopPropagation()
              void (
                document.fullscreenElement
                  ? document.exitFullscreen()
                  : frameRef.current?.requestFullscreen()
              )?.catch(() => {})
            }}
          >
            {isFullscreen ? <Minimize2 size={15} /> : <Maximize2 size={15} />}
          </button>
        )}
        <div className="camera-label">
          <Camera size={16} />
          {camera.label}
        </div>
      </div>
      <div className="camera-meta">
        <div className="camera-meta-grid">
          <MetricPill state={previewHealth} label={`${camera.fps.toFixed(1)} FPS`} />
          <MetricPill state={skewState} label={`${camera.timestampSkewMs.toFixed(1)} ms`} tip="Clock skew" />
          <UiTag className="camera-resolution-tag">{displayResolution}</UiTag>
          <UiTag className="compact-tag camera-age-tag">
            <Clock3 size={13} />
            age {Math.max(0, camera.frameAgeMs).toFixed(0)} ms
          </UiTag>
        </div>
        {!compact && <UiText secondary>Preview frames keep the original aspect ratio.</UiText>}
      </div>
    </section>
  )
}
