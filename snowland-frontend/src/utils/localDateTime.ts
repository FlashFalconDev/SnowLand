const pad = (value: number) => String(value).padStart(2, '0')

// datetime-local inputs hold a local wall-clock time, so format with local getters, never toISOString().
export function localDateTimeInputValue(date: Date) {
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`
}

export function datetimeLocalAfterHours(hours: number, nowMs = Date.now()) {
  return localDateTimeInputValue(new Date(nowMs + hours * 3600000))
}
