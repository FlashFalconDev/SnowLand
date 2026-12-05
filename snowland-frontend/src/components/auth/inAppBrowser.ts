export function detectInAppBrowser(userAgent: string): 'line' | 'facebook' | 'instagram' | 'webview' | null {
  if (/\bLine\//i.test(userAgent)) return 'line'
  if (/\b(?:FBAN|FBAV|FB_IAB)\//i.test(userAgent)) return 'facebook'
  if (/\bInstagram(?:[ /]|$)/i.test(userAgent)) return 'instagram'
  if (/\bAndroid\b[^)]*;\s*wv\)/i.test(userAgent)) return 'webview'
  return null
}

export function withoutPasswordResetParams(href: string): string {
  const url = new URL(href)
  if (!url.searchParams.has('reset_uid') && !url.searchParams.has('reset_token')) return href
  url.searchParams.delete('reset_uid')
  url.searchParams.delete('reset_token')
  return url.href
}

export function lineExternalBrowserUrl(href: string, userAgent: string): string | null {
  if (detectInAppBrowser(userAgent) !== 'line') return null
  const url = new URL(href)
  if (url.searchParams.has('openExternalBrowser')) return null
  // Append to the raw query so existing values keep their original encoding.
  url.search += (url.search ? '&' : '?') + 'openExternalBrowser=1'
  return url.href
}
