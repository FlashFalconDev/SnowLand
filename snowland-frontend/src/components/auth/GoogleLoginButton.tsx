import { useClientInfo } from '../../hooks/useClient'
import { currentClientCode, tenantReturnPath } from '@/utils/tenant'
import { RequestTimeoutError, requestJsonWithDeadline } from '@/utils/requestDeadline'
import { useEffect, useRef, useState } from 'react'
import { useSiteLocale } from '../../contexts/SiteLocale'
import { googleIdentity, GoogleSdkTimeoutError, loadGoogleIdentity, type GoogleCredential } from './googleIdentity'

interface GoogleLoginButtonProps {
  onLogin?: () => void
}

const messages: Record<string, string> = {
  configuration: 'Google 登入尚未完成設定',
  sdk_unavailable: 'Google 登入元件無法載入，請檢查網路後重試。',
  sdk_timeout: 'Google 登入元件載入逾時，請重試。',
  google_timeout: '尚未收到 Google 回應。若彈窗空白或未開啟，請用 Safari 或 Chrome 開啟此頁後重試。',
  request_timeout: '登入送出逾時，請重試。',
  verification_unavailable: 'Google 驗證服務暫時無法使用，請稍後重試。',
  audience_mismatch: 'Google 登入設定與此學校不符，請聯絡客服。',
  credential_rejected: 'Google 登入憑證無法驗證，請重新選擇 Google 帳號。',
  account_conflict: '此 Google 帳號對應多筆會員資料，請聯絡客服核對。',
  account_disabled: '會員帳號已停用，請聯絡客服。',
  session_unavailable: '無法建立登入工作階段，請稍後重試。',
  request_failed: '無法完成 Google 登入，請重試。',
}

let sdkClientId = ''
let activeCredentialHandler: ((response: GoogleCredential) => void) | null = null

export default function GoogleLoginButton({ onLogin }: GoogleLoginButtonProps) {
  const { locale, t } = useSiteLocale()
  const { clientCode: schoolCode, clientInfo, isLoading: clientInfoLoading, error: clientInfoError, refetch } = useClientInfo()
  const clientId = clientInfo?.google_client_id || ''
  const buttonRef = useRef<HTMLDivElement>(null)
  const onLoginRef = useRef(onLogin)
  onLoginRef.current = onLogin
  const [phase, setPhase] = useState<'sdk' | 'ready' | 'google' | 'submitting'>('sdk')
  const [error, setError] = useState('')
  const [attempt, setAttempt] = useState(0)
  const inAppBrowser = /\bLine\/|Instagram|FBAN|FBAV/i.test(navigator.userAgent)

  useEffect(() => {
    if (!clientId || !schoolCode) return
    let cancelled = false
    let googleTimer: ReturnType<typeof setTimeout> | undefined
    let submission: AbortController | undefined
    let resizeObserver: ResizeObserver | undefined
    let renderedWidth = 0
    const container = buttonRef.current
    if (!container) return

    const handleCredential = async (result: GoogleCredential) => {
      if (cancelled || submission || currentClientCode() !== schoolCode || (result.state && result.state !== schoolCode)) return
      clearTimeout(googleTimer)
      if (!result.credential) {
        setError('credential_rejected')
        setPhase('ready')
        return
      }
      const controller = new AbortController()
      submission = controller
      setError('')
      setPhase('submitting')
      try {
        const { response, data } = await requestJsonWithDeadline(
          `/booking/${schoolCode}/api/google-login/`,
          {
            method: 'POST', credentials: 'include', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ credential: result.credential }),
          },
          controller,
        )
        if (cancelled || currentClientCode() !== schoolCode) return
        if (!response.ok || data.code !== 100 || !data.data) {
          const errorKey = data.error_code
          setError(typeof errorKey === 'string' && Object.prototype.hasOwnProperty.call(messages, errorKey) ? errorKey : 'request_failed')
          return
        }
        const { email, name, picture } = data.data
        localStorage.setItem('user', JSON.stringify({ email, name, picture }))
        const returnPath = tenantReturnPath(localStorage.getItem('pre_login_url'), schoolCode)
        localStorage.removeItem('pre_login_url')
        onLoginRef.current?.()
        window.location.href = returnPath
      } catch (error) {
        if (!cancelled) setError(error instanceof RequestTimeoutError ? 'request_timeout' : 'request_failed')
      } finally {
        submission = undefined
        if (!cancelled) setPhase('ready')
      }
    }
    activeCredentialHandler = handleCredential
    setError('')
    setPhase('sdk')

    const render = (sdk: NonNullable<ReturnType<typeof googleIdentity>>) => {
      if (cancelled) return
      if (sdkClientId !== clientId) {
        sdk.initialize({
          client_id: clientId, auto_select: false,
          callback: (response) => activeCredentialHandler?.(response),
        })
        sdkClientId = clientId
      }
      const renderButton = () => {
        const width = Math.min(400, Math.floor(container.getBoundingClientRect().width))
        if (width <= 0 || width === renderedWidth) return
        container.replaceChildren()
        sdk.renderButton(container, {
          theme: 'outline', size: 'large', width, text: 'signin_with', state: schoolCode,
          locale: locale === 'zh-Hant' ? 'zh_TW' : locale,
          click_listener: () => {
            if (cancelled || submission) return
            clearTimeout(googleTimer)
            setError('')
            setPhase('google')
            googleTimer = setTimeout(() => {
              setError('google_timeout')
              setPhase('ready')
            }, 30000)
          },
        })
        renderedWidth = width
      }
      renderButton()
      resizeObserver = new ResizeObserver(renderButton)
      resizeObserver.observe(container)
      setPhase('ready')
    }

    const failed = (error: unknown) => {
      if (!cancelled) {
        setError(error instanceof GoogleSdkTimeoutError ? 'sdk_timeout' : 'sdk_unavailable')
        setPhase('ready')
      }
    }
    loadGoogleIdentity().then(render).catch(failed)
    return () => {
      cancelled = true
      clearTimeout(googleTimer)
      submission?.abort()
      resizeObserver?.disconnect()
      container.replaceChildren()
      if (activeCredentialHandler === handleCredential) activeCredentialHandler = null
    }
  }, [attempt, clientId, locale, schoolCode])

  const configError = !clientId && !clientInfoLoading
  const errorMessage = configError ? clientInfoError || messages.configuration : messages[error]
  return (
    <div className="w-full">
      <div ref={buttonRef} className="flex w-full justify-center" />
      {inAppBrowser && <p className="mt-2 text-sm text-gray-600">{t('若在 LINE 或其他 App 內開啟此頁，請用 Safari 或 Chrome 登入。')}</p>}
      {(clientInfoLoading || (clientId && phase !== 'ready')) && (
        <p role="status" className="mt-3 text-center text-sm text-gray-600">
          {t(phase === 'submitting' ? '登入中,請稍候...' : phase === 'google' ? '等待 Google 回應…' : '正在載入 Google 登入…')}
        </p>
      )}
      {errorMessage && (
        <div role="alert" className="mt-4 rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-800">
          <p>{t(errorMessage)}</p>
          <button type="button" className="mt-1 min-h-11 font-semibold underline"
            onClick={() => configError ? refetch() : setAttempt(value => value + 1)}>
            {t('重試 Google 登入')}
          </button>
        </div>
      )}
    </div>
  )
}
