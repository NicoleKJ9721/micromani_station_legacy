/*
 * 阅读导航 02｜前端契约与状态
 * 职责：管理相机预览流 URL 及刷新事件；名称保留 Snapshot，但当前预览使用流接口。
 * 特性：支持 microscope_roi 派生流、可选 ?w= 预览下采样，以及页面隐藏时自动断开 MJPEG 连接。
 * 先看：CameraRefreshEventDetail → useLiveCameraSnapshot → refreshCameraStream。
 * 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { apiBase, mockMode } from '../api'
import type { CameraTelemetry, DatasetCameraKeyApi } from '../types'
import { useDocumentVisible } from './useDocumentVisible'

const CAMERA_RETRY_DELAY_MS = 2500
const CAMERA_REFRESH_EVENT = 'appstation-camera-refresh'

interface CameraRefreshEventDetail {
  camera?: DatasetCameraKeyApi
}

export interface LiveCameraSnapshotOptions {
  width?: number
  enabled?: boolean
}

export function useLiveCameraSnapshot(
  cameraKey: DatasetCameraKeyApi,
  health?: CameraTelemetry['health'],
  options?: LiveCameraSnapshotOptions,
) {
  const documentVisible = useDocumentVisible()
  const [failedStreamUrl, setFailedStreamUrl] = useState<string | null>(null)
  const [loadedStreamUrl, setLoadedStreamUrl] = useState<string | null>(null)
  const [streamNonce, setStreamNonce] = useState(0)
  const [manualRefreshCamera, setManualRefreshCamera] = useState<DatasetCameraKeyApi | null>(null)
  const retryTimer = useRef<number | null>(null)

  const enabledFlag = options?.enabled !== false
  const targetWidth = typeof options?.width === 'number' && options.width > 0 ? Math.round(options.width) : undefined
  const streamEnabled =
    !mockMode &&
    documentVisible &&
    enabledFlag &&
    (health !== 'error' || manualRefreshCamera === cameraKey)
  const liveImageEnabled = streamEnabled
  const snapshotUrl = useMemo(() => {
    if (!streamEnabled) return null
    const params = new URLSearchParams({ t: String(streamNonce) })
    if (targetWidth) params.set('w', String(targetWidth))
    return `${apiBase}/api/cameras/${cameraKey}/stream?${params.toString()}`
  }, [cameraKey, streamEnabled, streamNonce, targetWidth])
  const streamFailed = Boolean(snapshotUrl && failedStreamUrl === snapshotUrl)
  const streamLoaded = Boolean(snapshotUrl && loadedStreamUrl === snapshotUrl)
  const previewHealth: CameraTelemetry['health'] = !streamEnabled
    ? health === 'error'
      ? 'error'
      : 'pending'
    : streamFailed
      ? 'warn'
      : streamLoaded
        ? 'ok'
        : 'checking'

  const clearRetryTimer = useCallback(() => {
    if (retryTimer.current === null) return
    window.clearTimeout(retryTimer.current)
    retryTimer.current = null
  }, [])

  const refreshStream = useCallback(() => {
    clearRetryTimer()
    setFailedStreamUrl(null)
    setLoadedStreamUrl(null)
    setManualRefreshCamera(cameraKey)
    setStreamNonce((nonce) => nonce + 1)
  }, [cameraKey, clearRetryTimer])

  useEffect(() => {
    return () => clearRetryTimer()
  }, [clearRetryTimer])

  useEffect(() => {
    const handleRefresh = (event: Event) => {
      const detail = (event as CustomEvent<CameraRefreshEventDetail>).detail
      if (detail?.camera && detail.camera !== cameraKey) return
      refreshStream()
    }
    window.addEventListener(CAMERA_REFRESH_EVENT, handleRefresh)
    return () => window.removeEventListener(CAMERA_REFRESH_EVENT, handleRefresh)
  }, [cameraKey, refreshStream])

  const handleLoad = useCallback(() => {
    clearRetryTimer()
    setFailedStreamUrl(null)
    setLoadedStreamUrl(snapshotUrl)
  }, [clearRetryTimer, snapshotUrl])

  const handleError = useCallback(() => {
    setFailedStreamUrl(snapshotUrl)
    setLoadedStreamUrl(null)
    clearRetryTimer()
    if (health !== 'error' && documentVisible && enabledFlag) {
      retryTimer.current = window.setTimeout(() => {
        setStreamNonce((nonce) => nonce + 1)
      }, CAMERA_RETRY_DELAY_MS)
    }
  }, [clearRetryTimer, documentVisible, enabledFlag, health, snapshotUrl])

  return {
    liveImageEnabled,
    previewHealth,
    snapshotUrl,
    handleLoad,
    handleError,
  }
}

export function refreshCameraStream(camera?: DatasetCameraKeyApi) {
  window.dispatchEvent(new CustomEvent<CameraRefreshEventDetail>(CAMERA_REFRESH_EVENT, { detail: { camera } }))
}
