import { currentClientCode, tenantReturnPath } from '@/utils/tenant'
import { RequestTimeoutError, requestJsonWithDeadline } from '@/utils/requestDeadline'
import { useEffect, useState } from 'react'

export default function AuthCallbackPage() {
  const [status, setStatus] = useState<'loading' | 'success' | 'error'>('loading')
  const [message, setMessage] = useState('處理登入中...')

  const [attempt, setAttempt] = useState(0)
  const [loginPath, setLoginPath] = useState('/')
  const [canRetry, setCanRetry] = useState(false)

  useEffect(() => {
    const controller = new AbortController()
    let cancelled = false
    let redirect: ReturnType<typeof setTimeout> | undefined
    setStatus('loading')
    setMessage('處理登入中...')
    setCanRetry(false)

    const handleCallback = async () => {
      let clientCode: string
      try {
        clientCode = currentClientCode()
      } catch {
        window.location.href = '/'
        return
      }
      setLoginPath('/' + clientCode + '/membership')
      const callbackError = new URLSearchParams(window.location.search).get('error')
      if (callbackError) {
        setStatus('error')
        setMessage(callbackError === 'access_denied' ? 'Google 登入已取消，請重新登入。' : 'Google 登入未完成，請重新登入。')
        return
      }
      try {
        const { response, data } = await requestJsonWithDeadline(
          '/booking/' + clientCode + '/api/google-login/',
          { method: 'GET', credentials: 'include' },
          controller,
        )
        if (cancelled || currentClientCode() !== clientCode) return
        const member = data.user || data.data
        if (!response.ok || (data.code !== 100 && data.code !== 200) || !member) {
          setStatus('error')
          setMessage('登入工作階段未建立，請重新登入。')
          return
        }
        const { email, name, picture } = member
        localStorage.setItem('user', JSON.stringify({ email, name, picture }))
        const redirectUrl = tenantReturnPath(localStorage.getItem('pre_login_url'), clientCode)
        localStorage.removeItem('pre_login_url')
        setStatus('success')
        setMessage('登入成功！正在跳轉...')
        redirect = setTimeout(() => { window.location.href = redirectUrl }, 1000)
      } catch (error) {
        if (cancelled) return
        setStatus('error')
        setMessage(error instanceof RequestTimeoutError ? '確認登入工作階段逾時，請重試。' : '無法確認登入工作階段，請重試。')
        setCanRetry(true)
      }
    }
    void handleCallback()
    return () => {
      cancelled = true
      controller.abort()
      clearTimeout(redirect)
    }
  }, [attempt])

  return (
    <div className="min-h-screen bg-gradient-to-br from-blue-50 via-purple-50 to-pink-50 flex items-center justify-center">
      <div className="bg-white rounded-2xl shadow-xl p-8 max-w-md w-full text-center">
        {status === 'loading' && (
          <>
            <div className="inline-block h-12 w-12 animate-spin rounded-full border-4 border-primary-500 border-r-transparent mb-4"></div>
            <h2 className="text-xl font-bold text-gray-800 mb-2">處理登入中</h2>
            <p className="text-gray-600">{message}</p>
          </>
        )}

        {status === 'success' && (
          <>
            <div className="inline-flex items-center justify-center w-16 h-16 rounded-full bg-green-100 mb-4">
              <svg className="w-8 h-8 text-green-500" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M5 13l4 4L19 7" />
              </svg>
            </div>
            <h2 className="text-xl font-bold text-gray-800 mb-2">登入成功！</h2>
            <p className="text-gray-600">{message}</p>
          </>
        )}

        {status === 'error' && (
          <>
            <div className="inline-flex items-center justify-center w-16 h-16 rounded-full bg-red-100 mb-4">
              <svg className="w-8 h-8 text-red-500" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
              </svg>
            </div>
            <h2 className="text-xl font-bold text-gray-800 mb-2">登入失敗</h2>
            <p role="alert" className="text-gray-600">{message}</p>
            <div className="mt-4 flex flex-wrap justify-center gap-4">
              {canRetry && <button type="button" className="min-h-11 text-blue-700 underline"
                onClick={() => setAttempt(value => value + 1)}>重試確認登入</button>}
              <a href={loginPath} className="inline-flex min-h-11 items-center text-blue-700 underline">返回登入</a>
            </div>
          </>
        )}
      </div>
    </div>
  )
}
