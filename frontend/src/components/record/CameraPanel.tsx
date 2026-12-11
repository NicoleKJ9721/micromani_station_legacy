/*
 * 阅读导航 01｜入口与界面
 * 职责：组织录制页面的 4 路物理相机 + 第 5 路显微局部缩放 ROI 预览区域。
 * 先看：CameraSlotProps → CameraSlot → CameraPanel。
 * 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。
 */
import { useEffect, useRef, useState } from 'react'
import { Maximize2, Microscope } from 'lucide-react'
import { Link } from 'react-router-dom'
import { microscopeCaptureFps } from '../../data'
import { useLiveCameraSnapshot } from '../../hooks/useLiveCameraSnapshot'
import { useTelemetryStore } from '../../stores/telemetry'
import type { AppConfig, CameraTelemetry, DatasetCameraKeyApi } from '../../types'
import { UiCard, UiTag } from '../ui'

const cameraSpecs = {
  global: { label: '全局', title: '全局相机', model: 'IMX335' },
  wrist_left: { label: '左腕', title: '左腕相机', model: 'IMX335' },
  wrist_right: { label: '右腕', title: '右腕相机', model: 'IMX335' },
  microscope: { label: '显微', title: '显微相机', model: '4K UHD' },
  microscope_roi: { label: '显微 ROI', title: '显微局部缩放 ROI', model: '4K 1:1 Crop' },
} as const

/** 计算对应的业务值或展示值。 */
const cameraResolution = (config: AppConfig, kind: DatasetCameraKeyApi) => {
  if (kind === 'microscope') return `4K→${config.cameras.microscopeSaveSize ?? '1280x720'}`
  if (kind === 'microscope_roi') {
    const size = config.cameras.microscopeRoiSize ?? [1024, 1024]
    return `${size[0]}×${size[1]} (1:1)`
  }
  if (kind === 'global') return config.cameras.globalResolution ?? config.cameras.previewResolution
  if (kind === 'wrist_left') return config.cameras.wristLeftResolution ?? config.cameras.previewResolution
  return config.cameras.wristRightResolution ?? config.cameras.previewResolution
}

/** 计算对应的业务值或展示值。 */
const getFpsColor = (hz: number) => {
  if (hz >= 25) return 'var(--color-success)'
  if (hz >= 20) return 'var(--color-warning)'
  return 'var(--color-danger)'
}

interface CameraSlotProps {
  kind: DatasetCameraKeyApi
  camera: CameraTelemetry | undefined
  resolution: string
  targetFps: number
}

/** 渲染当前界面单元，并连接所需数据。 */
function CameraSlot({ kind, camera, resolution, targetFps }: CameraSlotProps) {
  const slot = useRef<HTMLDivElement>(null)
  const [isFullscreen, setIsFullscreen] = useState(false)
  const spec = cameraSpecs[kind]
  const fps = camera?.fps ?? 0
  const streamWidth =
    kind === 'microscope'
      ? isFullscreen
        ? 1920
        : 960
      : kind === 'microscope_roi'
        ? isFullscreen
          ? 1024
          : 512
        : undefined
  const { liveImageEnabled, previewHealth, snapshotUrl, handleLoad, handleError } = useLiveCameraSnapshot(
    kind,
    camera?.health,
    { width: streamWidth },
  )

  useEffect(() => {
    if (typeof document === 'undefined') return undefined
    const onFsChange = () => setIsFullscreen(document.fullscreenElement === slot.current)
    document.addEventListener('fullscreenchange', onFsChange)
    return () => document.removeEventListener('fullscreenchange', onFsChange)
  }, [])

  const normalizedFps = targetFps > 0 ? (fps * 30) / targetFps : fps

  return (
    <div ref={slot} className={`record-camera-slot record-camera-${kind}`}>
      {liveImageEnabled && snapshotUrl && previewHealth !== 'warn' ? (
        <img
          className="record-camera-image"
          data-testid={`record-camera-image-${kind}`}
          src={snapshotUrl}
          alt={`${spec.title} live frame`}
          onLoad={handleLoad}
          onError={handleError}
        />
      ) : (
        <div className={`record-camera-placeholder record-camera-placeholder-${kind}`}>
          <div className="record-camera-placeholder-copy">
            <div>{spec.model}</div>
            <small>{camera ? '等待画面' : '无信号'}</small>
          </div>
        </div>
      )}

      {(kind === 'microscope' || kind === 'microscope_roi') &&
        liveImageEnabled &&
        snapshotUrl &&
        previewHealth === 'ok' &&
        document.fullscreenEnabled && (
          <button
            className="microscope-fullscreen"
            aria-label={kind === 'microscope_roi' ? '切换显微 ROI 画面全屏' : '切换显微画面全屏'}
            onClick={() =>
              void (
                document.fullscreenElement ? document.exitFullscreen() : slot.current?.requestFullscreen()
              )?.catch(() => {})
            }
          >
            <Maximize2 size={15} />
          </button>
        )}
      <div className="record-camera-label">{spec.label}</div>
      <div className="record-camera-fps" style={{ color: getFpsColor(normalizedFps) }}>
        {fps.toFixed(1)} Hz
      </div>
      <div className="record-camera-resolution">{resolution}</div>
    </div>
  )
}

/** 渲染当前界面单元，并连接所需数据。 */
export default function CameraPanel() {
  const cameras = useTelemetryStore((s) => s.frame.cameras)
  const config = useTelemetryStore((s) => s.config)
  const microFps = microscopeCaptureFps(config)
  const microscopeEnabled = Boolean(config.cameras.microscopeEnabled)
  const roiEnabled = microscopeEnabled && config.cameras.microscopeRoiEnabled !== false
  const roles: DatasetCameraKeyApi[] = roiEnabled
    ? ['global', 'wrist_left', 'wrist_right', 'microscope', 'microscope_roi']
    : ['global', 'wrist_left', 'wrist_right', 'microscope']
  const roiCenter = config.cameras.microscopeRoiCenter ?? [1920, 1080]

  return (
    <UiCard
      title="相机预览"
      extra={
        <UiTag tone={roiEnabled ? 'processing' : 'muted'}>
          {roiEnabled ? '4 相机 · 5 路录制流' : microscopeEnabled ? '4 相机 · 4 路录制流' : '3 相机'}
        </UiTag>
      }
      bodyStyle={{ padding: 6 }}
      style={{ flexShrink: 0 }}
    >
      <div className={`record-camera-layout ${roiEnabled ? 'record-camera-layout-5' : ''}`}>
        {roles.map((kind) => {
          const microscope = kind === 'microscope'
          const microscopeRoi = kind === 'microscope_roi'
          const resolution = cameraResolution(config, kind)
          const camera = cameras.find((item) => item.key === (microscopeRoi ? 'microscope' : kind))
          const targetFps = microscope || microscopeRoi ? microFps : 30
          return (
            <div className="record-camera-panel" key={kind}>
              <div className="record-camera-meta-row">
                <span>{cameraSpecs[kind].title}</span>
                <UiTag>
                  {microscope
                    ? `4K · ${microFps} fps`
                    : microscopeRoi
                      ? `中心 (${roiCenter[0]}, ${roiCenter[1]})`
                      : resolution}
                </UiTag>
              </div>
              {microscope && !microscopeEnabled ? (
                <div className="record-camera-slot record-camera-microscope record-microscope-reserved">
                  <Microscope size={24} aria-hidden="true" />
                  <strong>显微通道待接入</strong>
                  <span>3840 × 2160 · {microFps} fps</span>
                  <Link to="/settings#camera-microscope">配置显微相机</Link>
                </div>
              ) : (
                <CameraSlot kind={kind} camera={camera} resolution={resolution} targetFps={targetFps} />
              )}
            </div>
          )
        })}
      </div>
    </UiCard>
  )
}
