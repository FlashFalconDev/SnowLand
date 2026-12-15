import { useState, useEffect } from 'react'
import { useBookingStore } from '@/store/bookingStore'
import { ChevronLeft, ChevronRight, Calendar } from 'lucide-react'
import { fetchAvailableDates } from '@/api/booking'
import { SUPPORT_LEGACY_CELL, supportLegacyNotice } from '@/utils/supportFullNotice'

interface CustomCalendarProps {
  onNext: () => void
  onBack: () => void
}

const WEEKDAYS = ['日', '一', '二', '三', '四', '五', '六']
const MONTHS = [
  '一月',
  '二月',
  '三月',
  '四月',
  '五月',
  '六月',
  '七月',
  '八月',
  '九月',
  '十月',
  '十一月',
  '十二月',
]

export default function CustomCalendar({
  onNext,
  onBack,
}: CustomCalendarProps) {
  const today = new Date()
  const [currentYear, setCurrentYear] = useState(today.getFullYear())
  const [currentMonth, setCurrentMonth] = useState(today.getMonth())
  const [dateInfo, setDateInfo] = useState<Awaited<ReturnType<typeof fetchAvailableDates>> | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState(false)

  const setSelectedDate = useBookingStore((state) => state.setSelectedDate)
  const selectedCourseTemplate = useBookingStore((state) => state.selectedCourseTemplate)
  const selectedResort = useBookingStore((state) => state.selectedResort)
  const selectedCoach = useBookingStore((state) => state.selectedCoach)
  const peopleCount = useBookingStore((state) => state.peopleCount)
  const campusId = useBookingStore((state) => state.selectedCampusId)
  const abilityLevel = useBookingStore((state) => state.selectedAbilityLevel)
  const language = useBookingStore((state) => state.selectedLanguage)
  const monthKey = `${currentYear}-${String(currentMonth + 1).padStart(2, '0')}`

  useEffect(() => {
    if (!selectedCourseTemplate || !selectedResort) return
    let cancelled = false

    const loadDates = async () => {
      try {
        setLoading(true)
        setDateInfo(null)
        setError(false)
        const dates = await fetchAvailableDates(selectedCourseTemplate, monthKey, {
          resort: selectedResort, coach_id: selectedCoach, people_count: peopleCount,
          campus_id: campusId, ability_level: abilityLevel, language,
        })
        if (!cancelled) setDateInfo(dates)
      } catch (err) {
        if (!cancelled) setError(true)
      } finally {
        if (!cancelled) setLoading(false)
      }
    }

    loadDates()
    return () => { cancelled = true }
  }, [selectedCourseTemplate, selectedResort, selectedCoach, peopleCount, monthKey, campusId, abilityLevel, language])

  const getDaysInMonth = (year: number, month: number) => {
    return new Date(year, month + 1, 0).getDate()
  }

  const getFirstDayOfMonth = (year: number, month: number) => {
    return new Date(year, month, 1).getDay()
  }

  const handlePreviousMonth = () => {
    if (currentMonth === 0) {
      setCurrentMonth(11)
      setCurrentYear(currentYear - 1)
    } else {
      setCurrentMonth(currentMonth - 1)
    }
  }

  const handleNextMonth = () => {
    if (currentMonth === 11) {
      setCurrentMonth(0)
      setCurrentYear(currentYear + 1)
    } else {
      setCurrentMonth(currentMonth + 1)
    }
  }

  const dateKey = (day: number) => `${monthKey}-${String(day).padStart(2, '0')}`
  const isDateSelectable = (key: string) => !loading && dateInfo?.month === monthKey
    && dateInfo.available_dates.includes(key)

  const handleSelectDate = (day: number) => {
    const key = dateKey(day)
    if (!isDateSelectable(key)) return
    setSelectedDate(key)
    onNext()
  }

  const renderCalendarDays = () => {
    const daysInMonth = getDaysInMonth(currentYear, currentMonth)
    const firstDay = getFirstDayOfMonth(currentYear, currentMonth)
    const days = []

    // 填充空白日期
    for (let i = 0; i < firstDay; i++) {
      days.push(
        <div key={`empty-${i}`} className="aspect-square p-2"></div>
      )
    }

    // 填充實際日期
    for (let day = 1; day <= daysInMonth; day++) {
      const date = new Date(currentYear, currentMonth, day)
      const key = dateKey(day)
      const isSelectable = isDateSelectable(key)
      const reason = dateInfo?.unavailable_dates?.[key]
      const isToday =
        date.getFullYear() === today.getFullYear() &&
        date.getMonth() === today.getMonth() &&
        date.getDate() === today.getDate()

      days.push(
        <button
          key={day}
          onClick={() => handleSelectDate(day)}
          disabled={!isSelectable}
          title={reason?.support_available ? supportLegacyNotice(dateInfo?.support_contact) : reason?.message_zh}
          aria-label={reason ? `${key} ${reason.support_available ? supportLegacyNotice(dateInfo?.support_contact) : reason.message_zh}` : key}
          className={`aspect-square rounded-lg p-2 text-center font-semibold transition-all ${
            !isSelectable
              ? 'cursor-not-allowed text-gray-300'
              : isToday
              ? 'bg-primary-100 text-primary-700 hover:bg-primary-200'
              : 'text-gray-700 hover:bg-primary-50 hover:text-primary-600 hover:scale-110'
          } ${
            isSelectable && 'hover:shadow-lg'
          }`}
        >
          {day}
          {reason && <span className="block text-xs text-gray-500">
            {reason.support_available ? SUPPORT_LEGACY_CELL : reason.code === 'full' ? '已滿' : reason.code === 'coach_occupied' ? '教練忙碌' : reason.code === 'party_too_large' ? '人數超過上限' : '不可預約'}
          </span>}
          {isToday && (
            <div className="mt-1 flex justify-center">
              <div className="h-1.5 w-1.5 rounded-full bg-primary-500"></div>
            </div>
          )}
        </button>
      )
    }

    return days
  }

  return (
    <div className="space-y-6">
      <div className="text-center">
        <h3 className="text-2xl font-bold text-gray-800">選擇上課日期</h3>
        <p className="mt-2 text-gray-600">請選擇您想要上課的日期</p>
      </div>

      <div className="mx-auto max-w-lg rounded-2xl border-2 border-gray-200 bg-white p-6 shadow-lg">
        {/* Month Navigator */}
        <div className="mb-6 flex items-center justify-between">
          <button
            onClick={handlePreviousMonth}
            className="rounded-full p-2 transition-all hover:bg-gray-100"
          >
            <ChevronLeft size={24} className="text-gray-600" />
          </button>

          <div className="flex items-center gap-2">
            <Calendar size={20} className="text-primary-500" />
            <h4 className="text-xl font-bold text-gray-800">
              {currentYear} 年 {MONTHS[currentMonth]}
            </h4>
          </div>

          <button
            onClick={handleNextMonth}
            className="rounded-full p-2 transition-all hover:bg-gray-100"
          >
            <ChevronRight size={24} className="text-gray-600" />
          </button>
        </div>

        {/* Weekday Headers */}
        <div className="mb-2 grid grid-cols-7 gap-2">
          {WEEKDAYS.map((day) => (
            <div
              key={day}
              className="p-2 text-center text-sm font-semibold text-gray-600"
            >
              {day}
            </div>
          ))}
        </div>

        {/* Calendar Grid */}
        <div className="grid grid-cols-7 gap-2">{renderCalendarDays()}</div>
      </div>

      <div className="rounded-lg bg-blue-50 p-4">
        <p className="text-sm text-blue-800">
          💡 <strong>提示：</strong>
          {error ? '載入可預約日期失敗，請返回後重試。' : loading ? (
            '載入課程資訊中...'
          ) : dateInfo ? (
            <>
              可預約期間：
              {dateInfo.booking_open_date && dateInfo.booking_close_date
                ? `${dateInfo.booking_open_date} ~ ${dateInfo.booking_close_date}`
                : '不限'}
              ｜ 課程期間：
              {dateInfo.course_start_date && dateInfo.course_end_date
                ? `${dateInfo.course_start_date} ~ ${dateInfo.course_end_date}`
                : '不限'}
            </>
          ) : (
            '過去的日期無法選擇，今天的日期會有特別標記'
          )}
        </p>
      </div>
    </div>
  )
}
