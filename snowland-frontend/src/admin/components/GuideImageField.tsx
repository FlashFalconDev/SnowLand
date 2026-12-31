import { useId, useRef } from 'react'
import type { ArticleImageConfig } from '../api/siteContent'
import ImageUploadField from './ImageUploadField'

export type GuideImageUpload = (image: File, onProgress: (percent: number) => void) => Promise<string>
export type GuideImageOptions = {
  config?: ArticleImageConfig
  failed?: boolean
  upload: GuideImageUpload
}

export default function GuideImageField({ label, value, onChange, options }: {
  label: string
  value: string
  onChange: (url: string) => void
  options: GuideImageOptions
}) {
  const id = useId()
  const latestChange = useRef(onChange)
  latestChange.current = onChange
  const { config, failed, upload } = options
  const notice = failed ? '暫時無法確認圖片上傳，仍可貼上圖片網址。'
    : config ? config.message : '正在確認圖片上傳是否可用。'
  return <div className="space-y-1">
    <label htmlFor={id} className="block text-xs font-medium text-gray-600 dark:text-gray-300">{label}網址</label>
    <ImageUploadField id={id} name={id} fieldLabel={label} value={value} placeholder="https:// 或站內圖片路徑"
      onChange={url => latestChange.current(url)} upload={config?.enabled ? upload : undefined}
      maxBytes={config?.max_bytes} uploadUnavailable={config?.enabled ? undefined : notice} />
  </div>
}
