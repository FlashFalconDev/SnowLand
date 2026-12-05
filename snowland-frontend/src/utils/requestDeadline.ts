export class RequestTimeoutError extends Error {}

export async function requestJsonWithDeadline(
  url: string, options: RequestInit, controller: AbortController, timeoutMs = 15000,
) {
  let timedOut = false
  const timer = setTimeout(() => {
    timedOut = true
    controller.abort()
  }, timeoutMs)
  try {
    const response = await fetch(url, { ...options, signal: controller.signal })
    return { response, data: await response.json() }
  } catch (error) {
    if (timedOut) throw new RequestTimeoutError()
    throw error
  } finally {
    clearTimeout(timer)
  }
}
