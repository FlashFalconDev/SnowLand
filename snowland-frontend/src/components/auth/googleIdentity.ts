export interface GoogleCredential {
  credential?: string
  state?: string
}

interface GoogleIdentity {
  initialize: (options: {
    client_id: string
    callback: (response: GoogleCredential) => void
    auto_select: boolean
  }) => void
  renderButton: (element: HTMLElement, options: {
    theme: 'outline'
    size: 'large'
    width: number
    text: 'signin_with'
    locale: string
    state: string
    click_listener: () => void
  }) => void
}

declare global {
  interface Window {
    google?: { accounts?: { id?: GoogleIdentity } }
  }
}

export const googleIdentity = () => window.google?.accounts?.id

export class GoogleSdkTimeoutError extends Error {}

let sdkRequest: Promise<GoogleIdentity> | undefined

export function loadGoogleIdentity() {
  const identity = googleIdentity()
  if (identity) return Promise.resolve(identity)
  if (sdkRequest) return sdkRequest

  sdkRequest = new Promise<GoogleIdentity>((resolve, reject) => {
    const script = document.createElement('script')
    script.src = 'https://accounts.google.com/gsi/client'
    script.async = true
    const timer = setTimeout(() => finish(new GoogleSdkTimeoutError()), 10000)
    function finish(error?: Error) {
      clearTimeout(timer)
      script.onload = null
      script.onerror = null
      const sdk = googleIdentity()
      if (sdk && !error) {
        resolve(sdk)
      } else {
        script.remove()
        reject(error ?? new Error('GIS unavailable'))
      }
    }
    script.onload = () => finish()
    script.onerror = () => finish(new Error('GIS failed to load'))
    document.head.append(script)
  }).finally(() => { sdkRequest = undefined })
  return sdkRequest
}
