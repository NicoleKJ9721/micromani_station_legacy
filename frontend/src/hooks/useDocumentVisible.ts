/*
 * 页面可见性钩子：后台标签页自动暂停高带宽 MJPEG 流，切回前台后自动恢复。
 */
import { useEffect, useState } from 'react'

function readVisible() {
  if (typeof document === 'undefined') return true
  return document.visibilityState !== 'hidden'
}

export function useDocumentVisible(): boolean {
  const [visible, setVisible] = useState<boolean>(readVisible)

  useEffect(() => {
    if (typeof document === 'undefined') return undefined
    const handleChange = () => setVisible(readVisible())
    document.addEventListener('visibilitychange', handleChange)
    return () => document.removeEventListener('visibilitychange', handleChange)
  }, [])

  return visible
}
