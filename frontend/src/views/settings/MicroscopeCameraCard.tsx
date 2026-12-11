import { useState } from 'react'
import { Microscope } from 'lucide-react'
import { microscopeCaptureFps } from '../../data'
import { applyCameraTuning, microscopeCandidates } from '../../api'
import { CameraPreview } from '../../components/CameraPreview'
import { refreshCameraStream } from '../../hooks/useLiveCameraSnapshot'
import { UiButton, UiField, UiNumber, UiSelect, UiSwitch, UiTag, UiText } from '../../components/ui'
import type { AppConfig, CameraTelemetry } from '../../types'
import { HardwareConfigCard } from './shared'

export function MicroscopeCameraCard({ config, camera, updateConfig, focusHash }: {
  config: AppConfig
  camera?: CameraTelemetry
  updateConfig: (patch: Partial<AppConfig>) => void
  focusHash: string
}) {
  const [devices, setDevices] = useState<{ identity: string; name: string }[]>([])
  const [notice, setNotice] = useState('')
  const [scanning, setScanning] = useState(false)
  const [applyingTuning, setApplyingTuning] = useState(false)
  const enabled = Boolean(config.cameras.microscopeEnabled)
  const roiEnabled = config.cameras.microscopeRoiEnabled !== false
  const identity = config.cameras.microscopeIdentity ?? ''
  const captureFps = microscopeCaptureFps(config)
  const saveSize = config.cameras.microscopeSaveSize ?? '1280x720'
  const roiSize = config.cameras.microscopeRoiSize ?? [1024, 1024]
  const roiCenter = config.cameras.microscopeRoiCenter ?? [1920, 1080]
  const tuning = config.cameras.tuning.microscope ?? {
    autoExposure: true,
    exposure: -6,
    gain: 0,
    autoWhiteBalance: true,
  }
  const options = devices.map((device) => ({ value: device.identity, label: `${device.name} · ${device.identity}` }))
  if (identity && !devices.some((device) => device.identity === identity)) {
    options.push({ value: identity, label: identity })
  }
  const updateCameras = (patch: Partial<AppConfig['cameras']>) =>
    updateConfig({ cameras: { ...config.cameras, ...patch } })
  const updateTuning = (patch: Partial<typeof tuning>) =>
    updateCameras({
      tuning: {
        ...config.cameras.tuning,
        microscope: { ...tuning, ...patch },
      },
    })
  const scan = async () => {
    setScanning(true)
    try {
      const results = await microscopeCandidates()
      setDevices(results)
      setNotice(results.length ? '' : '未发现可绑定的显微相机')
    } catch (error) {
      setNotice(error instanceof Error ? error.message : '显微设备扫描失败')
    } finally {
      setScanning(false)
    }
  }
  const applyTuningNow = async () => {
    setApplyingTuning(true)
    try {
      await applyCameraTuning('microscope', config)
      refreshCameraStream('microscope')
      refreshCameraStream('microscope_roi')
      setNotice('显微相机调参已下发')
    } catch (error) {
      setNotice(error instanceof Error ? error.message : '显微相机调参失败')
    } finally {
      setApplyingTuning(false)
    }
  }

  return (
    <HardwareConfigCard
      id="camera-microscope"
      focusHash={focusHash}
      icon={<Microscope size={20} />}
      title="显微成像单元"
      subtitle="observation.images.microscope + microscope_roi"
      state={enabled ? camera?.health ?? 'pending' : 'pending'}
      wide
      badges={
        <>
          <UiTag>4K · {captureFps} fps</UiTag>
          <UiTag tone="processing">全局 {saveSize}</UiTag>
          {roiEnabled && <UiTag tone="processing">ROI {roiSize[0]}×{roiSize[1]} (1:1)</UiTag>}
        </>
      }
    >
      <div className="hardware-form-grid ui-form">
        <UiField label="显微设备">
          <UiSelect
            value={identity}
            options={[{ value: '', label: '选择设备' }, ...options]}
            disabled={enabled}
            onChange={(value) => updateCameras({ microscopeIdentity: value })}
          />
        </UiField>
        <UiField label="设备识别">
          <UiButton loading={scanning} onClick={() => void scan()}>扫描显微设备</UiButton>
        </UiField>
        <UiField label="启用显微通道">
          <UiSwitch
            checked={enabled}
            disabled={!identity}
            checkedChildren="启用"
            unCheckedChildren="关闭"
            onChange={(value) => updateCameras({ microscopeEnabled: value })}
          />
        </UiField>
        <UiField label="4K 采集帧率">
          <UiSelect
            value={String(captureFps)}
            options={[
              { value: '30', label: '30 fps（推荐，统一对齐）' },
              { value: '60', label: '60 fps（高速采流）' },
            ]}
            onChange={(value) => updateCameras({ microscopeCaptureFps: Number(value) === 60 ? 60 : 30 })}
          />
        </UiField>
        <UiField label="全局保存分辨率">
          <UiSelect
            value={saveSize}
            options={[
              { value: '1280x720', label: '1280×720（推荐）' },
              { value: '1920x1080', label: '1920×1080' },
              { value: '3840x2160', label: '3840×2160（原图）' },
            ]}
            onChange={(value) => updateCameras({ microscopeSaveSize: value })}
          />
        </UiField>
        <UiField label="启用第 5 路局部 ROI">
          <UiSwitch
            checked={roiEnabled}
            checkedChildren="开启"
            unCheckedChildren="关闭"
            onChange={(value) => updateCameras({ microscopeRoiEnabled: value })}
          />
        </UiField>
        {roiEnabled && (
          <>
            <UiField label="ROI 中心 X (px)">
              <UiNumber
                min={0}
                max={3840}
                step={16}
                value={roiCenter[0]}
                onChange={(value) => updateCameras({ microscopeRoiCenter: [Number(value ?? 1920), roiCenter[1]] })}
              />
            </UiField>
            <UiField label="ROI 中心 Y (px)">
              <UiNumber
                min={0}
                max={2160}
                step={16}
                value={roiCenter[1]}
                onChange={(value) => updateCameras({ microscopeRoiCenter: [roiCenter[0], Number(value ?? 1080)] })}
              />
            </UiField>
            <UiField label="ROI 宽 (px)">
              <UiNumber
                min={128}
                max={3840}
                step={32}
                value={roiSize[0]}
                onChange={(value) => updateCameras({ microscopeRoiSize: [Number(value ?? 1024), roiSize[1]] })}
              />
            </UiField>
            <UiField label="ROI 高 (px)">
              <UiNumber
                min={128}
                max={2160}
                step={32}
                value={roiSize[1]}
                onChange={(value) => updateCameras({ microscopeRoiSize: [roiSize[0], Number(value ?? 1024)] })}
              />
            </UiField>
          </>
        )}
        <UiField label="自动曝光">
          <UiSwitch
            checked={tuning.autoExposure}
            checkedChildren="自动"
            unCheckedChildren="手动"
            onChange={(value) => updateTuning({ autoExposure: value })}
          />
        </UiField>
        <UiField label="曝光值">
          <UiNumber
            min={-13}
            max={0}
            step={0.5}
            disabled={tuning.autoExposure}
            value={tuning.exposure}
            onChange={(value) => updateTuning({ exposure: Number(value ?? -6) })}
          />
        </UiField>
        <UiField label="自动白平衡">
          <UiSwitch
            checked={tuning.autoWhiteBalance}
            checkedChildren="自动"
            unCheckedChildren="手动"
            onChange={(value) => updateTuning({ autoWhiteBalance: value })}
          />
        </UiField>
        <UiField label="UVC 调参">
          <UiButton loading={applyingTuning} disabled={!enabled} onClick={() => void applyTuningNow()}>
            应用显微调参
          </UiButton>
        </UiField>
      </div>
      {notice && <p role="status">{notice}</p>}
      <UiText secondary>
        4 路物理相机统一按录制 FPS（默认 30 Hz）对齐；显微相机 4K 原帧同步派生全局视野（{saveSize}）与 1:1 局部缩放 ROI（{roiSize[0]}×{roiSize[1]}，中心 {roiCenter[0]},{roiCenter[1]}）两路录制流。
      </UiText>
      {enabled && camera && (
        <div className="microscope-preview-pair">
          <CameraPreview
            camera={camera}
            streamKey="microscope"
            streamWidth={960}
            allowFullscreen
            compact
            resolution={`4K→${saveSize}`}
          />
          {roiEnabled && (
            <CameraPreview
              camera={{ ...camera, label: '显微局部缩放 ROI' }}
              streamKey="microscope_roi"
              streamWidth={512}
              allowFullscreen
              compact
              resolution={`${roiSize[0]}×${roiSize[1]} (1:1)`}
            />
          )}
        </div>
      )}
    </HardwareConfigCard>
  )
}
