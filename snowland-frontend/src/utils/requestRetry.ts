// Booking steps retry public catalogue requests before showing an error, so a
// short backend stall does not leave the customer with an empty list.
export const REQUEST_RETRY_DELAYS_MS = [500, 1500]

const wait = (ms: number) => new Promise<void>(resolve => setTimeout(resolve, ms))

export async function withRetry<T>(load: () => Promise<T>, delays: number[] = REQUEST_RETRY_DELAYS_MS, sleep = wait): Promise<T> {
  for (let attempt = 0; ; attempt += 1) {
    try {
      return await load()
    } catch (error) {
      if (attempt >= delays.length) throw error
      await sleep(delays[attempt])
    }
  }
}
