import { useSiteLocale } from '../../contexts/SiteLocale'

const SPLIT_REASON_PREFIX = '依目前堂次拆組／代班'

interface SplitAudit {
  restored_original_group?: boolean
  retained_booking_ids?: number[]
  moved_booking_ids?: number[]
  old_coach_id?: number | null
  new_coach_id?: number | null
}

export default function OrderRevisionReason({ reason }: { reason: string }) {
  const { t } = useSiteLocale()
  if (!reason.startsWith(SPLIT_REASON_PREFIX)) return <>{reason}</>

  let audit: SplitAudit | null
  try {
    audit = JSON.parse(reason.slice(SPLIT_REASON_PREFIX.length))
  } catch {
    return <>{t('按堂拆組／代班')}</>
  }
  if (!Array.isArray(audit?.retained_booking_ids) || !Array.isArray(audit?.moved_booking_ids)) {
    return <>{t('按堂拆組／代班')}</>
  }

  const summary = t(audit.restored_original_group === true
    ? '按堂拆組：現有組別保留 {retained} 堂，{moved} 堂移回併組前的組別'
    : '按堂拆組：原組保留 {retained} 堂，{moved} 堂移到新組', {
    retained: audit.retained_booking_ids.length,
    moved: audit.moved_booking_ids.length,
  })
  const coachChanged = audit.old_coach_id !== undefined && audit.new_coach_id !== undefined &&
    audit.old_coach_id !== audit.new_coach_id
  return <>{summary}{coachChanged && <> · {t('已調整移出堂次的教練')}</>}</>
}
