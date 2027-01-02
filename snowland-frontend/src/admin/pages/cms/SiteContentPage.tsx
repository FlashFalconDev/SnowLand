import { useEffect, useMemo, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { currentClientCode } from '@/utils/tenant'
import {
  AlertCircle,
  CalendarDays,
  ChevronDown,
  ChevronRight,
  Edit,
  ExternalLink,
  Image as ImageIcon,
  Loader2,
  Plus,
  Search,
  Star,
  Trash2,
  X,
} from 'lucide-react'
import { useNotification } from '../../context'
import ReviewPlacementFields from '../../components/ReviewPlacementFields'
import GalleryFields from '../../components/GalleryFields'
import PhotographyPageEditor from '../../components/PhotographyPageEditor'
import AboutPageEditor from '../../components/AboutPageEditor'
import ArticlePageEditor from '../../components/ArticlePageEditor'
import GuideArticleDraftPreview from '../../components/GuideArticleDraftPreview'
import GuideArticleFields from '../../components/GuideArticleFields'
import GuideBlocksEditor from '../../components/GuideBlocksEditor'
import GuideImageField from '../../components/GuideImageField'
import type { GuideImageOptions } from '../../components/GuideImageField'
import CourseAreaFields from '../../components/CourseAreaFields'
import HomepagePresentationFields from '../../components/HomepagePresentationFields'
import SiteFooterFields from '../../components/SiteFooterFields'
import SiteTrackingFields from '../../components/SiteTrackingFields'
import WaiverDocumentFields from '../../components/WaiverDocumentFields'
import { fetchCheckoutPolicies } from '../../../api/booking'
import { GUIDE_CATEGORIES, guideArticleMode } from '../../../hooks/useSiteContent'
import { firstGuideImage, guideBlocksText, readGuideBlocks, serializeGuideBlocks } from '../../../utils/guideArticleBlocks'
import type { GuideBlock } from '../../../utils/guideArticleBlocks'
import { prepareGuideArticleHtml } from '../../../utils/guideArticleHtml'
import { FAQ_CATEGORIES, FAQ_LOCATION, faqCategoryForSection, faqSectionTitle } from '../../../utils/faqCategories'
import { toEditorSiteContent, toStoredSiteContent } from '../../utils/articleContent'
import {
  createSiteContent,
  deleteSiteContent,
  fetchArticleImageConfig,
  fetchCoachSummarySettings,
  fetchSiteContents,
  fetchCurrentWaiver,
  fetchReviewContentGroups,
  updateSiteContent,
  uploadArticleImage,
  type CoachSummaryField,
  type CoachSummarySettings,
  type SiteContentItem,
  type SiteContentStatus,
  type SiteContentType,
  type SiteContentWriteData,
} from '../../api/siteContent'

const PRIMARY = '#8b5cf6'
const QUERY_KEY = ['admin', 'site-content']

function contentErrorMessage(error: any, fallback: string, location?: string): string {
  if (location && ['guides.articles', 'guides.article-pages', 'guides.packing'].includes(location)
      && error?.code === 'ERR_NETWORK' && !error.response) {
    return '連線中斷，內容還在，請再按一次儲存'
  }
  const data = error?.response?.data
  return data?.msg || data?.detail || (data && typeof data === 'object' ? Object.values(data).flat().filter(value => typeof value === 'string').join('；').slice(0, 500) : '') || fallback
}
const CMS_STRUCTURE_LOCATION_KEY = 'cms.structure'
const inputClass = 'w-full rounded-lg border border-gray-200 bg-white px-3 py-2 text-sm text-gray-900 outline-none transition focus:border-[#8b5cf6] focus:ring-2 focus:ring-[#8b5cf6]/15 dark:border-gray-700 dark:bg-gray-900 dark:text-white'

type SummaryFieldEdit = Partial<Pick<CoachSummaryField, 'label' | 'visible'> & { order: number | '' }>

function CoachSummarySettingsForm() {
  const queryClient = useQueryClient()
  const tenant = currentClientCode()
  const queryKey = [...QUERY_KEY, 'coach-pre-course-summary', tenant]
  const query = useQuery({ queryKey, queryFn: fetchCoachSummarySettings })
  const [edits, setEdits] = useState<Record<string, SummaryFieldEdit>>({})
  const settings = query.data
  const fields = settings?.available_fields.map(option => ({
    ...(settings.fields.find(field => field.key === option.key) ?? { ...option, visible: false }),
    ...edits[option.key],
  })) ?? []
  const save = useMutation({
    mutationFn: (fields: CoachSummaryField[]) => {
      if (!settings) throw new Error('課前摘要設定尚未載入')
      const metadata = { fields }
      if (settings.id !== null) return updateSiteContent(settings.id, { metadata })
      return createSiteContent({
        ...makeEmptyForm(settings.location_key),
        content_type: 'setting', title: '教練課前摘要', status: 'hidden', metadata,
      })
    },
    onSuccess: (item, fields) => {
      queryClient.setQueryData<CoachSummarySettings>(queryKey, current =>
        current && { ...current, id: item.id, fields },
      )
      setEdits({})
      void queryClient.invalidateQueries({ queryKey: QUERY_KEY })
      void queryClient.invalidateQueries({ queryKey: ['coach-learner-history', tenant] })
    },
    onError: () => { void query.refetch() },
  })
  const updateField = (key: string, patch: SummaryFieldEdit) => {
    save.reset()
    setEdits(current => ({ ...current, [key]: { ...current[key], ...patch } }))
  }

  return <section aria-label="教練課前摘要" className="mt-5 rounded-2xl bg-white p-4 dark:bg-[#172131]">
    <h2 className="font-semibold">教練課前摘要</h2>
    <p className="mt-1 text-sm text-slate-600 dark:text-slate-300">摘要僅顯示選項型答案。儲存設定後，會員可在課前資料填寫程度自評。</p>
    {query.isPending && <p role="status" className="mt-3 text-sm">載入摘要設定中…</p>}
    {query.isError && <p role="alert" className="mt-3 text-sm">摘要設定載入失敗。<button type="button" className="min-h-11 px-2 underline" onClick={() => void query.refetch()}>重試</button></p>}
    {settings && <form className="mt-3 space-y-3" onSubmit={event => {
      event.preventDefault()
      save.mutate(fields.map(field => ({ ...field, order: Number(field.order) })))
    }}>
      <fieldset className="space-y-3" disabled={save.isPending}>
        <legend className="sr-only">摘要欄位設定</legend>
        {settings.available_fields.map((option, index) => {
          const field = fields[index]
          return <div key={option.key} className="grid items-end gap-2 rounded-lg border border-gray-200 p-3 dark:border-gray-700 sm:grid-cols-[minmax(0,1fr)_minmax(0,2fr)_7rem_auto]">
            <span className="self-center text-sm font-medium">{option.label}</span>
            <label className="text-sm">顯示標籤
              <input className={inputClass + ' min-h-11'} aria-label={`${option.label}的顯示標籤`} required maxLength={settings.label_max_length} value={field.label}
                onChange={event => updateField(option.key, { label: event.target.value })} />
            </label>
            <label className="text-sm">順序
              <input className={inputClass + ' min-h-11'} aria-label={`${option.label}的顯示順序`} type="number" step={1} required value={field.order}
                onChange={event => updateField(option.key, { order: event.target.value === '' ? '' : event.target.valueAsNumber })} />
            </label>
            <label className="flex min-h-11 items-center gap-2 text-sm">
              <input aria-label={`顯示${option.label}`} type="checkbox" checked={field.visible} onChange={event => updateField(option.key, { visible: event.target.checked })} />
              顯示
            </label>
          </div>
        })}
        <button type="submit" className="min-h-11 rounded-lg bg-violet-700 px-4 text-sm font-semibold text-white disabled:opacity-60">{save.isPending ? '儲存中…' : '儲存摘要設定'}</button>
      </fieldset>
      {save.isError && <p role="alert" className="text-sm text-red-700 dark:text-red-300">{contentErrorMessage(save.error, '摘要設定儲存失敗')}</p>}
      {save.isSuccess && <p role="status" className="text-sm text-green-700 dark:text-green-300">已儲存摘要設定</p>}
    </form>}
  </section>
}

type ContentGroup = string

type LocationInfo = {
  key: string
  label: string
  hint: string
  type: SiteContentType
}

type GroupInfo = {
  id: ContentGroup
  label: string
  description: string
  locations: LocationInfo[]
}

const CONTENT_TYPES: { value: SiteContentType; label: string }[] = [
  { value: 'setting', label: '區塊設定' },
  { value: 'offer', label: '限定優惠' },
  { value: 'article', label: '文章/攻略' },
  { value: 'faq', label: '常見問題' },
  { value: 'review', label: '學生評價' },
  { value: 'media', label: '攝影作品' },
  { value: 'social', label: '社群動態' },
  { value: 'page', label: '頁面內容' },
]

const STATUS_OPTIONS: { value: SiteContentStatus; label: string; helper: string }[] = [
  { value: 'draft', label: '草稿', helper: '後台保存，前台不顯示' },
  { value: 'active', label: '進行中', helper: '前台會顯示' },
  { value: 'ended', label: '已結束', helper: '可顯示歷史活動' },
  { value: 'hidden', label: '隱藏', helper: '暫時關閉' },
]

const DEFAULT_GROUPS: GroupInfo[] = [
  {
    id: 'homepage',
    label: '首頁',
    description: '首頁會看到的主視覺、評價、教練區塊與優惠卡',
    locations: [
      { key: 'homepage.hero', label: '首頁主視覺', hint: '首頁第一屏標題、圖片與主要文案', type: 'setting' },
      { key: 'homepage.intro', label: '首頁學校介紹', hint: '首頁照片、學校介紹、粗體文字、展開段落與了解更多按鈕', type: 'setting' },
      { key: 'homepage.courses', label: '熱門課程', hint: '首頁課程卡片：名稱、短文字、圖片、按鈕、排序與上下架', type: 'page' },
      { key: 'homepage.reviews', label: '學生評價', hint: '首頁下方的評論卡片', type: 'review' },
      { key: 'homepage.coaches', label: '教練團隊區塊', hint: '首頁教練區標題、說明、連結及上下架；教練卡片由教練管理維護', type: 'setting' },
      { key: 'homepage.offers', label: '首頁限定優惠', hint: '首頁的優惠圖片卡', type: 'offer' },
      { key: 'homepage.contact', label: '首頁諮詢區塊', hint: '首頁底部諮詢標題、說明、背景圖、按鈕與上下架', type: 'setting' },
      { key: 'site.footer', label: '頁尾與社群', hint: '全站公司名稱、聯絡Email、版權文字、社群及浮動客服連結', type: 'setting' },
      { key: 'site.tracking', label: '分析追蹤與隱私', hint: '總部設定 GA4 與 Meta Pixel，預設關閉、訪客同意後才載入', type: 'setting' },
    ],
  },
  {
    id: 'courses',
    label: '滑雪課程',
    description: '官網導覽列的滑雪課程與相關資訊',
    locations: [
      { key: 'course.tomamu', label: '星野滑雪課程', hint: '星野 Tomamu 課程頁內容、價目表與說明', type: 'page' },
      { key: 'course.areas', label: '官網校區導覽', hint: '官網滑雪課程選單的校區名稱、順序及雪場分組；不影響營運權限', type: 'page' },
      { key: 'course.off-piste-guide', label: '野雪嚮導', hint: '野雪嚮導課程頁內容', type: 'page' },
      { key: 'course.hokkaido', label: '北海道其他雪場課程', hint: '其他雪場課程頁內容', type: 'page' },
      { key: 'course.how-to-book', label: '預約流程', hint: '滑雪課程預約流程說明', type: 'page' },
      { key: 'course.resorts', label: '雪場列表', hint: '前台雪場名稱、圖片、標籤與排序', type: 'page' },
      { key: 'course.resort-pages', label: '各雪場介紹', hint: '各雪場的雪道、租借、雪票、住宿與交通內容', type: 'page' },
      { key: 'course.pricing', label: '官網課程價目', hint: '各雪場課程頁的季別、適用日期、人數價格與加購費', type: 'setting' },
      { key: 'course.info', label: '價目表與說明資訊', hint: '每年會微調的課程價目表與補充說明', type: 'page' },
      { key: 'course.open-dates', label: '雪場開放日期', hint: '每年雪場開放期間', type: 'page' },
      { key: 'course.lift-ticket', label: '雪票價格', hint: '每年雪票價格', type: 'page' },
    ],
  },
  {
    id: 'photography',
    label: '海外攝影',
    description: '冬季雪地、夏季旅拍、作品集與預約攝影流程',
    locations: [
      { key: 'photography.winter', label: '冬季雪地攝影', hint: '冬季雪地攝影頁內容', type: 'page' },
      { key: 'photography.summer', label: '夏季旅拍攝影', hint: '夏季旅拍攝影頁內容', type: 'page' },
      { key: 'photography.gallery', label: '攝影作品', hint: '攝影作品集圖片與連結', type: 'media' },
      { key: 'photography.how-to-book', label: '預約攝影流程', hint: '攝影預約流程說明', type: 'page' },
    ],
  },
  {
    id: 'guides',
    label: '滑雪攻略',
    description: '行前須知、裝備、常見問題與攻略文章',
    locations: [
      { key: 'guides.skiresorts', label: '雪場攻略', hint: '雪場介紹、區域攻略與相關文章入口', type: 'page' },
      { key: 'guides.index', label: '攻略首頁', hint: '攻略列表頁的標題與說明', type: 'page' },
      { key: 'guides.preparation', label: '行前須知', hint: '出發前提醒與注意事項', type: 'page' },
      { key: 'guides.packing', label: '滑雪裝備', hint: '裝備清單與租借提醒', type: 'page' },
      { key: 'guides.faq', label: '常見問題', hint: 'FAQ 問答內容', type: 'faq' },
      { key: 'guides.articles', label: '精選文章', hint: '攻略文章列表', type: 'article' },
      { key: 'guides.article-pages', label: '文章內頁', hint: '攻略文章的完整內文', type: 'article' },
    ],
  },
  {
    id: 'news',
    label: '最新消息',
    description: '最新消息、社群貼文與優惠活動',
    locations: [
      { key: 'news.offers', label: '限定優惠總頁', hint: '限定優惠入口頁與活動列表說明', type: 'page' },
      { key: 'news.articles', label: '最新消息', hint: '最新消息文章列表', type: 'article' },
      { key: 'offers.earlybird', label: '早早鳥 / 早鳥優惠', hint: '每年調整活動時間與文案', type: 'offer' },
      { key: 'offers.referral', label: '舊生推薦優惠', hint: '推薦碼、折扣條件與說明', type: 'offer' },
      { key: 'offers.promo', label: '限時活動', hint: '短期促銷活動', type: 'offer' },
      { key: 'news.social', label: 'IG / FB 動態', hint: '社群貼文卡片', type: 'social' },
      { key: 'news.instagram', label: 'Instagram', hint: 'Instagram 手動同步貼文', type: 'social' },
      { key: 'news.facebook', label: 'Facebook', hint: 'Facebook 手動同步貼文', type: 'social' },
    ],
  },
  {
    id: 'about',
    label: '關於 Snowland',
    description: '滑雪學校介紹、教練團隊、招募與聯絡頁',
    locations: [
      { key: 'about.snowland', label: '滑雪學校介紹', hint: '品牌介紹頁面', type: 'page' },
      { key: 'about.coaches', label: '教練團隊', hint: '教練團隊頁面文字與說明；教練卡片由教練管理同步', type: 'setting' },
      { key: 'about.join-us', label: '成為教練', hint: '教練招募資訊', type: 'page' },
      { key: 'about.contact', label: '聯絡我們', hint: '聯絡頁文字、信箱與提示', type: 'page' },
    ],
  },
  {id:'membership',label:'會員文件',description:'課前聲明書、保險說明與版本',locations:[
    {key:'membership.waiver',label:'課前聲明書',hint:'修改標題或正文會自動建立新版本；既有簽名快照會保留',type:'page'},
    {key:'membership.insurance-notice',label:'保險說明',hint:'公開後顯示於會員課前資料的學員投保資料區',type:'page'},
    {key:'policy.membership-terms',label:'會員服務條款',hint:'結帳前須閱讀；修改後新訂單使用新版，舊訂單保留快照',type:'page'},
    {key:'policy.privacy-policy',label:'隱私政策',hint:'結帳前獨立確認的個人資料使用規範',type:'page'},
    {key:'policy.cancellation-policy',label:'取消與退費規則',hint:'與服務條款一起提供訂課人閱讀確認',type:'page'},
  ]},
]

const buildLocationMap = (groups: GroupInfo[]) => groups.flatMap((group) => group.locations).reduce<Record<string, LocationInfo>>((map, location) => {
  map[location.key] = location
  return map
}, {})

const DEFAULT_LOCATION_MAP = buildLocationMap(DEFAULT_GROUPS)

const getDefaultLocationByGroup = (groups: GroupInfo[]) => groups.reduce<Record<string, string>>((map, group) => {
  map[group.id] = group.locations[0]?.key || ''
  return map
}, {})

const createSlug = (value: string, fallback: string) => {
  const slug = value
    .trim()
    .toLowerCase()
    .replace(/[^\w\u4e00-\u9fa5]+/g, '-')
    .replace(/^-+|-+$/g, '')
  return slug || fallback
}

const normalizeCmsStructureGroups = (metadata?: Record<string, unknown>): GroupInfo[] => {
  const rawGroups = Array.isArray(metadata?.groups) ? metadata.groups : []
  const groups = rawGroups
    .map((group, groupIndex): GroupInfo | null => {
      if (!isRecord(group)) return null
      const label = typeof group.label === 'string' && group.label.trim() ? group.label.trim() : `頁面 ${groupIndex + 1}`
      const id = typeof group.id === 'string' && group.id.trim() ? createSlug(group.id, `page-${groupIndex + 1}`) : createSlug(label, `page-${groupIndex + 1}`)
      const rawLocations = Array.isArray(group.locations) ? group.locations : []
      const locations = rawLocations
        .map((location, locationIndex): LocationInfo | null => {
          if (!isRecord(location)) return null
          const locationLabel = typeof location.label === 'string' && location.label.trim() ? location.label.trim() : `區塊 ${locationIndex + 1}`
          const key = typeof location.key === 'string' && location.key.trim()
            ? location.key.trim()
            : `${id}.${createSlug(locationLabel, `section-${locationIndex + 1}`)}`
          const type = CONTENT_TYPES.some((contentType) => contentType.value === location.type) ? location.type as SiteContentType : 'page'
          return {
            key,
            label: locationLabel,
            hint: typeof location.hint === 'string' ? location.hint : '',
            type,
          }
        })
        .filter((location): location is LocationInfo => Boolean(location))
      return {
        id,
        label,
        description: typeof group.description === 'string' ? group.description : '',
        locations: locations.length ? locations : [{
          key: `${id}.main`,
          label: '主要內容',
          hint: '',
          type: 'page',
        }],
      }
    })
    .filter((group): group is GroupInfo => Boolean(group))

  if (!groups.length) return DEFAULT_GROUPS

  const groupIds = new Set(groups.map((group) => group.id))
  const looksLikeLegacyDefaultStructure = (
    groupIds.has('offers')
    && groupIds.has('media')
    && groupIds.has('pages')
    && !groupIds.has('courses')
    && !groupIds.has('photography')
    && !groupIds.has('about')
  )

  if (looksLikeLegacyDefaultStructure) return DEFAULT_GROUPS
  // Introduce the required card section without resetting custom CMS groups.
  const homeGroup = groups.find(group => group.id === 'homepage')
  if (!groups.some(group => group.locations.some(location => location.key === 'homepage.courses'))) {
    const location = DEFAULT_GROUPS[0].locations.find(location => location.key === 'homepage.courses')!
    if (homeGroup) homeGroup.locations.push(location)
    else groups.push({ ...DEFAULT_GROUPS[0], locations: [location] })
  }
  if (!groups.some(group => group.locations.some(location => location.key === 'course.areas'))) {
    const courses = DEFAULT_GROUPS.find(group => group.id === 'courses')!
    const location = courses.locations.find(location => location.key === 'course.areas')!
    const group = groups.find(group => group.id === 'courses')
    if (group) group.locations.push(location)
    else groups.push({...courses, locations:[location]})
  }
  for (const key of ['homepage.hero','homepage.intro','homepage.coaches','homepage.contact','site.footer','site.tracking']) {
    if (!groups.some(group=>group.locations.some(location=>location.key===key))) {
      const home=groups.find(group=>group.id==='homepage')!
      home.locations.push(DEFAULT_GROUPS[0].locations.find(location=>location.key===key)!)
    }
  }
  for (const location of DEFAULT_GROUPS.find(group=>group.id==='membership')!.locations) {
    if (groups.some(group=>group.locations.some(item=>item.key===location.key))) continue
    const fallback = DEFAULT_GROUPS.find(group=>group.id==='membership')!
    const membership = groups.find(group=>group.id==='membership')
    if (membership) membership.locations.push(location)
    else groups.push({...fallback,locations:[location]})
  }
  return groups
}

const makeEmptyForm = (locationKey?: string, location?: LocationInfo): SiteContentWriteData => {
  const key = locationKey || location?.key || 'custom.main'
  return {
    content_type: location?.type || DEFAULT_LOCATION_MAP[key]?.type || 'page',
    location_key: key,
    title: '',
    subtitle: '',
    summary: '',
    body: '',
    image_url: '',
    link_url: '',
    source: '',
    external_id: '',
    tags: [],
    metadata: key === 'membership.waiver' ? {is_draft:true} : {},
    status: 'draft',
    start_at: null,
    end_at: null,
    display_order: 0,
    is_pinned: false,
  }
}

const formatDateTime = (value?: string | null) => {
  if (!value) return ''
  return value.replace('T', ' ').slice(0, 16)
}

const toDateTimeInput = (value?: string | null) => {
  if (!value) return ''
  return value.slice(0, 16)
}

const fromDateTimeInput = (value: string) => value ? value : null
const getTypeLabel = (value: string) => CONTENT_TYPES.find((item) => item.value === value)?.label || value
const getStatusLabel = (value: string) => STATUS_OPTIONS.find((item) => item.value === value)?.label || value
const getLocationLabel = (key: string) => DEFAULT_LOCATION_MAP[key]?.label || key
const getLocationHint = (key: string) => DEFAULT_LOCATION_MAP[key]?.hint || ''

type CmsContentBlock =
  | { id: string; type: 'heading'; text: string; level: 1 | 2 | 3 | 4 }
  | { id: string; type: 'paragraph'; text: string }
  | { id: string; type: 'image'; src: string; alt: string }
  | { id: string; type: 'list'; items: string[]; ordered: boolean }

const isRecord = (value: unknown): value is Record<string, unknown> => Boolean(value && typeof value === 'object' && !Array.isArray(value))

const createBlockId = () => `block-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`

const normalizeContentBlocks = (metadata: Record<string, unknown> | undefined, body = '', imageUrl = ''): CmsContentBlock[] => {
  const page = isRecord(metadata?.page) ? metadata.page : {}
  const rawBlocks = Array.isArray(metadata?.blocks) ? metadata.blocks : Array.isArray(page.blocks) ? page.blocks : []
  const blocks = rawBlocks
    .map((block): CmsContentBlock | null => {
      if (!isRecord(block)) return null
      const id = typeof block.id === 'string' && block.id ? block.id : createBlockId()
      if (block.type === 'heading') {
        return {
          id,
          type: 'heading',
          text: typeof block.text === 'string' ? block.text : '',
          level: [1,2,3,4].includes(Number(block.level)) ? Number(block.level) as 1 | 2 | 3 | 4 : 2,
        }
      }
      if (block.type === 'paragraph') {
        return { id, type: 'paragraph', text: typeof block.text === 'string' ? block.text : '' }
      }
      if (block.type === 'image') {
        return {
          id,
          type: 'image',
          src: typeof block.src === 'string' ? block.src : '',
          alt: typeof block.alt === 'string' ? block.alt : '',
        }
      }
      if (block.type === 'list') {
        return {
          id,
          type: 'list',
          items: Array.isArray(block.items) ? block.items.map((item) => String(item)) : [],
          ordered: Boolean(block.ordered),
        }
      }
      return null
    })
    .filter((block): block is CmsContentBlock => Boolean(block))

  if (blocks.length || Array.isArray(metadata?.blocks) || Array.isArray(page.blocks)) return blocks

  const fallbackBlocks: CmsContentBlock[] = []
  if (imageUrl) {
    fallbackBlocks.push({ id: createBlockId(), type: 'image', src: imageUrl, alt: '' })
  }
  body
    .split(/\n{2,}/)
    .map((part) => part.trim())
    .filter(Boolean)
    .forEach((text) => {
      fallbackBlocks.push({ id: createBlockId(), type: 'paragraph', text })
    })
  return fallbackBlocks
}

const blocksToPlainText = (blocks: CmsContentBlock[]) => {
  return blocks
    .map((block) => {
      if (block.type === 'heading' || block.type === 'paragraph') return block.text
      if (block.type === 'list') return block.items.join('\n')
      if (block.type === 'image') return block.alt
      return ''
    })
    .filter(Boolean)
    .join('\n\n')
}

const getFirstBlockImage = (blocks: CmsContentBlock[]) => {
  for (const block of blocks) {
    if (block.type === 'image' && block.src) return block.src
  }
  return ''
}

const getContentPreviewText = (item: SiteContentItem) => {
  if (item.location_key === 'membership.waiver') return item.body || '尚未填寫聲明書正文'
  if (item.location_key === 'membership.insurance-notice') return item.body || '尚未填寫保險說明正文'
  if (item.location_key === 'site.footer') {
    const metadata = item.metadata || {}
    const links = isRecord(metadata.social_links) ? Object.values(metadata.social_links).filter(value=>typeof value==='string' && value.trim()).length : 0
    return [metadata.company_name, metadata.email, `${links}個社群連結`].filter(value=>typeof value==='string' && value.trim()).join(' · ')
  }
  if (['about.snowland', 'about.join-us'].includes(item.location_key) && isRecord(item.metadata?.layout)) return `${item.location_key === 'about.snowland' ? '學校介紹' : '教練招募'}原版型 · ${Object.keys(isRecord(item.metadata.layout.values) ? item.metadata.layout.values : {}).length}個欄位`
  if (isRecord(item.metadata?.article)) return String(item.metadata.article.lead || item.metadata.article.title || '原文章內容')
  if (['photography.winter', 'photography.summer'].includes(item.location_key)) {
    const content = isRecord(item.metadata?.photography) ? item.metadata.photography : {}
    const values = isRecord(content.values) ? content.values : {}
    return `${item.location_key === 'photography.winter' ? '冬季' : '夏季'}攝影整頁內容 · ${Object.keys(values).length}個版型欄位`
  }
  if (item.location_key === 'photography.gallery') {
    const metadata = item.metadata || {}
    const types = Array.isArray(metadata.shoot_types) ? metadata.shoot_types : []
    return [metadata.media_type === 'video' ? 'YouTube影片' : '照片', metadata.location, metadata.section, ...types]
      .filter(value => typeof value === 'string' && value.trim()).join(' · ')
  }
  if (item.location_key === 'course.resort-pages') {
    const resort = isRecord(item.metadata?.resort) ? item.metadata.resort : {}
    const tabs = Array.isArray(resort.tabs) ? resort.tabs.filter(isRecord) : []
    return tabs.length ? `${tabs.length} 個分頁：${tabs.map((tab) => String(tab.title || tab.slug || '未命名')).join('、')}` : '尚未設定雪場分頁'
  }
  if (item.location_key === 'course.pricing') {
    const pricing = isRecord(item.metadata?.pricing) ? item.metadata.pricing : {}
    const plans = isRecord(pricing.plans) ? pricing.plans : {}
    const rowCount = (['discount', 'regular'] as const).reduce((total, key) => {
      const plan = isRecord(plans[key]) ? plans[key] : {}
      return total + (Array.isArray(plan.rows) ? plan.rows.length : 0)
    }, 0)
    return `${item.external_id || '未選雪場'} · ${String(pricing.season_label || '未填雪季')} · ${rowCount} 筆人數價格`
  }
  const blocks = normalizeContentBlocks(item.metadata, item.body, item.image_url)
  return item.summary || item.subtitle || blocksToPlainText(blocks) || item.body || '尚未填寫內容'
}

type SitePreviewRoute = {
  path: string
  hash?: string
}

const SITE_PREVIEW_ROUTES: Record<string, SitePreviewRoute> = {
  'homepage.hero': { path: '/' },
  'homepage.intro': { path: '/', hash: 'about-snowland' },
  'homepage.courses': { path: '/', hash: 'homepage-courses' },
  'homepage.reviews': { path: '/', hash: 'homepage-reviews' },
  'homepage.coaches': { path: '/', hash: 'homepage-coaches' },
  'homepage.contact': { path: '/', hash: 'homepage-contact' },
  'site.footer': { path: '/', hash: 'site-footer' },
  'homepage.offers': { path: '/', hash: 'homepage-offers' },
  'course.tomamu': { path: '/course/tomamu' },
  'course.off-piste-guide': { path: '/course/off-piste-guide' },
  'course.hokkaido': { path: '/course/hokkaido' },
  'course.how-to-book': { path: '/course/how-to-book' },
  'course.resorts': { path: '/course/hokkaido' },
  'course.areas': { path: '/course/hokkaido' },
  'course.resort-pages': { path: '/course/hokkaido' },
  'course.pricing': { path: '/course/tomamu/price' },
  'course.info': { path: '/course/tomamu' },
  'course.lift-ticket': { path: '/course/tomamu' },
  'course.open-dates': { path: '/course/tomamu' },
  'photography.winter': { path: '/photography/winter' },
  'photography.summer': { path: '/photography/summer' },
  'photography.gallery': { path: '/Gallery' },
  'photography.how-to-book': { path: '/photography/how-to-book' },
  'offers.earlybird': { path: '/specialoffers/earlybird' },
  'offers.referral': { path: '/specialoffers/referral' },
  'offers.promo': { path: '/specialoffers/promo' },
  'news.offers': { path: '/specialoffers' },
  'news.social': { path: '/news' },
  'news.instagram': { path: '/news' },
  'news.facebook': { path: '/news' },
  'news.articles': { path: '/news' },
  'guides.skiresorts': { path: '/guides/skiresorts' },
  'guides.index': { path: '/guides' },
  'guides.preparation': { path: '/guides/preparation' },
  'guides.packing': { path: '/guides/packing-checklist' },
  'guides.faq': { path: '/faq' },
  'guides.articles': { path: '/guides' },
  'guides.article-pages': { path: '/guides' },
  'about.snowland': { path: '/about' },
  'about.coaches': { path: '/coach' },
  'about.join-us': { path: '/join-us' },
  'about.contact': { path: '/contact' },
  'membership.waiver': {path:'/membership/pre-course-forms'},
  'membership.insurance-notice': {path:'/membership/pre-course-forms'},
  'policy.membership-terms': {path:'/membership-terms'},
  'policy.privacy-policy': {path:'/privacy-policy'},
  'policy.cancellation-policy': {path:'/cancellation-policy'},
}

const getTenantBasePath = () => {
  if (typeof window === 'undefined') return '/snowland'
  const firstPathSegment = window.location.pathname.split('/').filter(Boolean)[0]
  return firstPathSegment ? `/${firstPathSegment}` : '/snowland'
}

const buildOfficialPreviewUrl = (locationKey: string, externalId = '') => {
  const route = locationKey === 'course.pricing' && externalId
    ? externalId === 'off-piste-guide' ? {path: '/course/off-piste-guide', hash: 'pricing'} : {path: `/course/${encodeURIComponent(externalId)}/price`}
    : ['course.resort-pages','course.areas'].includes(locationKey) && externalId
      ? { path: `/course/${encodeURIComponent(externalId)}` }
    : SITE_PREVIEW_ROUTES[locationKey] || { path: '/' }
  const basePath = getTenantBasePath()
  const path = route.path.startsWith('/') ? route.path : `/${route.path}`
  const url = `${basePath}${path === '/' ? '/' : path}`
  const query = `cmsPreview=${encodeURIComponent(locationKey)}`
  return `${url}${url.includes('?') ? '&' : '?'}${query}${route.hash ? `#${route.hash}` : ''}`
}

const CMS_SECTION_PREFIXES: Record<string, string> = {
  homepage: 'site_home', course: 'site_courses', photography: 'site_photography',
  guides: 'site_guides', news: 'site_news', about: 'site_about',
  offers: 'site_campaigns', policy: 'checkout_policies', coaches: 'site_coaches',
}

const CMS_SECTION_LOCATIONS: Record<string, string> = {
  'homepage.reviews': 'site_reviews', 'photography.gallery': 'site_media',
  'homepage.offers': 'site_campaigns', 'site.tracking': 'site_tracking',
  'site.footer': 'site_home', 'membership.waiver': 'course_documents',
  'membership.insurance-notice': 'course_documents',
  'news.offers': 'site_campaigns', 'news.social': 'site_campaigns',
  'news.instagram': 'site_campaigns', 'news.facebook': 'site_campaigns',
}

function cmsLocationSection(group: GroupInfo, location: LocationInfo) {
  return CMS_SECTION_LOCATIONS[location.key] ||
    (location.type === 'review' ? 'site_reviews' : location.type === 'media' ? 'site_media' :
      CMS_SECTION_PREFIXES[location.key.split('.')[0]] ||
      CMS_SECTION_PREFIXES[group.id === 'courses' ? 'course' : group.id] || 'site_structure')
}

export default function SiteContentPage({ initialGroup = 'homepage', contentTypes, section }: { initialGroup?: ContentGroup; contentTypes?: SiteContentType[]; section?: string }) {
  const notify = useNotification()
  const qc = useQueryClient()
  const [activeGroup, setActiveGroup] = useState<ContentGroup>(initialGroup)
  const [editing, setEditing] = useState<SiteContentItem | null>(null)
  const [saveError, setSaveError] = useState('')
  const [drawerOpen, setDrawerOpen] = useState(false)
  const [structureOpen, setStructureOpen] = useState(false)
  const [createLocation, setCreateLocation] = useState<string | null>(null)
  const [search, setSearch] = useState('')
  const [selectedId, setSelectedId] = useState<number | null>(null)
  const [activeLocationKey, setActiveLocationKey] = useState('homepage.reviews')

  const { data: contents = [], isLoading, error, refetch } = useQuery({
    queryKey: QUERY_KEY,
    queryFn: () => fetchSiteContents(),
  })
  const reviewGroups = useQuery({
    queryKey: [...QUERY_KEY, 'review-locations'],
    queryFn: fetchReviewContentGroups,
    enabled: !!contentTypes,
  })

  const refresh = () => qc.invalidateQueries({ queryKey: QUERY_KEY })
  const structureItem = contents.find((item) => item.content_type === 'setting' && item.location_key === CMS_STRUCTURE_LOCATION_KEY) || null
  // A content save returns new row objects; it must not reset the selected section.
  const structureKey = JSON.stringify(contentTypes ? { groups: reviewGroups.data || [] } : structureItem?.metadata || {})
  const groups = useMemo(() => {
    const source = normalizeCmsStructureGroups(JSON.parse(structureKey))
    if (section === 'site_structure') return source
    return source.map(group => ({
      ...group,
      locations: group.locations.filter(location =>
        (!contentTypes || contentTypes.includes(location.type)) &&
        (!section || cmsLocationSection(group, location) === section)),
    })).filter(group => group.locations.length)
  }, [structureKey, contentTypes, section])
  const locationMap = useMemo(() => buildLocationMap(groups), [groups])
  const defaultLocationByGroup = useMemo(() => getDefaultLocationByGroup(groups), [groups])
  const contentItems = useMemo(() => contents.filter((item) => item.location_key !== CMS_STRUCTURE_LOCATION_KEY && (!contentTypes || contentTypes.includes(item.content_type))).map(toEditorSiteContent), [contents, contentTypes])

  useEffect(() => {
    const targetGroup = groups.find((group) => group.id === initialGroup) || groups[0]
    if (!targetGroup) return
    setActiveGroup(targetGroup.id)
    setActiveLocationKey(targetGroup.locations[0]?.key || '')
    setSelectedId(null)
    setSearch('')
  }, [initialGroup, groups])

  useEffect(() => {
    const currentGroup = groups.find((group) => group.id === activeGroup)
    if (!currentGroup) {
      const firstGroup = groups[0]
      if (firstGroup) {
        setActiveGroup(firstGroup.id)
        setActiveLocationKey(firstGroup.locations[0]?.key || '')
      }
      return
    }
    if (!currentGroup.locations.some((location) => location.key === activeLocationKey)) {
      setActiveLocationKey(currentGroup.locations[0]?.key || '')
      setSelectedId(null)
    }
  }, [activeGroup, activeLocationKey, groups])

  const createMutation = useMutation({
    mutationFn: (data: SiteContentWriteData) => createSiteContent(toStoredSiteContent(data)),
    onSuccess: () => {
      notify.success('已新增官網內容')
      refresh()
      setDrawerOpen(false)
      setCreateLocation(null)
    },
    onError: (e, data) => {
      const message = contentErrorMessage(e, '新增失敗', data.location_key)
      setSaveError(message)
      notify.error(message)
    },
  })

  const updateMutation = useMutation({
    mutationFn: ({ id, data }: { id: number; data: SiteContentWriteData }) => updateSiteContent(id, toStoredSiteContent(data)),
    onSuccess: () => {
      notify.success('已更新官網內容')
      refresh()
      setDrawerOpen(false)
      setEditing(null)
    },
    onError: (e, { data }) => {
      const message = contentErrorMessage(e, '更新失敗', data.location_key)
      setSaveError(message)
      notify.error(message)
    },
  })

  const deleteMutation = useMutation({
    mutationFn: deleteSiteContent,
    onSuccess: () => {
      notify.success('已刪除官網內容')
      refresh()
      setSelectedId(null)
    },
    onError: (e: any) => notify.error(e.response?.data?.msg || e.response?.data?.detail || '刪除失敗'),
  })

  const structureMutation = useMutation({
    mutationFn: (nextGroups: GroupInfo[]) => {
      const payload: SiteContentWriteData = {
        content_type: 'setting',
        location_key: CMS_STRUCTURE_LOCATION_KEY,
        title: '官網內容結構',
        subtitle: '',
        summary: '',
        body: '',
        image_url: '',
        link_url: '',
        source: 'admin',
        external_id: 'cms-structure',
        tags: [],
        metadata: { groups: nextGroups },
        status: 'hidden',
        start_at: null,
        end_at: null,
        display_order: 0,
        is_pinned: false,
      }
      return structureItem ? updateSiteContent(structureItem.id, payload) : createSiteContent(payload)
    },
    onSuccess: () => {
      notify.success('已更新頁面與區塊設定')
      refresh()
      setStructureOpen(false)
    },
    onError: (e: any) => notify.error(e.response?.data?.msg || e.response?.data?.detail || '更新頁面結構失敗'),
  })

  const groupInfo = groups.find((group) => group.id === activeGroup) || groups[0] || { id: '', label: '', description: '', locations: [] }
  const groupLocationKeys = groupInfo.locations.map((location) => location.key)
  const activeLocation = groupInfo.locations.find((location) => location.key === activeLocationKey) || groupInfo.locations[0]
  const groupContents = useMemo(() => {
    return contentItems
      .filter((item) => groupLocationKeys.includes(item.location_key))
      .sort((a, b) => {
        if (a.location_key !== b.location_key) {
          return groupLocationKeys.indexOf(a.location_key) - groupLocationKeys.indexOf(b.location_key)
        }
        return (a.display_order || 0) - (b.display_order || 0)
      })
  }, [contentItems, groupLocationKeys])

  const locationContents = useMemo(() => {
    const keyword = search.trim().toLowerCase()
    return groupContents
      .filter((item) => item.location_key === activeLocation?.key)
      .filter((item) => {
        if (!keyword) return true
        return [
          item.title,
          item.subtitle,
          item.summary,
          item.body,
          locationMap[item.location_key]?.label || getLocationLabel(item.location_key),
          item.tags?.join(' '),
        ].some((value) => String(value || '').toLowerCase().includes(keyword))
      })
  }, [activeLocation?.key, groupContents, locationMap, search])

  const selectedItem = useMemo(() => {
    return locationContents.find((item) => item.id === selectedId) || locationContents[0] || null
  }, [selectedId, locationContents])

  const openCreate = (locationKey?: string) => {
    const originalArticle = locationKey === 'guides.packing' && contentItems.find(item => item.location_key === locationKey && isRecord(item.metadata?.article))
    if (originalArticle) { openEdit(originalArticle); return }
    setSaveError('')
    setEditing(null)
    setCreateLocation(locationKey || null)
    setDrawerOpen(true)
  }

  const openEdit = (item: SiteContentItem) => {
    setSaveError('')
    setEditing(item)
    setSelectedId(item.id)
    setDrawerOpen(true)
  }

  if (isLoading || (contentTypes && reviewGroups.isLoading)) {
    return (
      <div className="flex items-center justify-center py-20">
        <Loader2 size={32} className="animate-spin" style={{ color: PRIMARY }} />
      </div>
    )
  }

  if (error || (contentTypes && reviewGroups.error)) {
    return (
      <div className="rounded-lg border border-red-200 bg-red-50 p-4 text-sm text-red-700 dark:border-red-800 dark:bg-red-900/20 dark:text-red-300">
        <AlertCircle size={18} className="mr-2 inline" />
        無法載入官網內容
        <button type="button" className="ml-3 underline" onClick={() => { refetch(); if (contentTypes) reviewGroups.refetch() }}>重新載入</button>
      </div>
    )
  }

  if (section === 'site_structure') {
    return <section className="space-y-4">
      <h1 className="text-2xl font-bold">官網頁面與區塊</h1>
      <button type="button" onClick={() => setStructureOpen(true)} className="min-h-11 rounded-lg bg-violet-700 px-4 text-white">
        管理頁面與區塊
      </button>
      {structureOpen && <StructureDrawer
        groups={groups}
        activeGroupId={activeGroup}
        onClose={() => setStructureOpen(false)}
        onSubmit={nextGroups => structureMutation.mutate(nextGroups)}
        isSaving={structureMutation.isPending}
      />}
    </section>
  }
  if (!groups.length) return <p role="status" className="rounded-lg p-5">目前沒有可編輯的內容區塊。</p>

  return (
    <div className="rounded-2xl bg-[#f5f7fb] p-5 text-slate-900 shadow-sm dark:bg-[#0f1724] dark:text-slate-100 dark:shadow-none">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <p className="text-xs font-semibold tracking-[0.18em] text-[#8b5cf6]">{contentTypes ? '評論與媒體' : '官網內容'}</p>
          <h1 className="mt-1 text-2xl font-bold text-slate-950 dark:text-white">{contentTypes?.includes('review') ? '學生評價' : contentTypes ? '攝影作品' : '網站頁面編輯'}</h1>
          <p className="mt-2 max-w-2xl text-sm leading-6 text-slate-600 dark:text-slate-400">
            左邊切換頁面並設定資料，右邊會載入實際官網頁面方便對照。
            {contentTypes?.includes('review') && <span className="block">目前可手動維護評價；Google 評論自動同步尚未啟用。</span>}
          </p>
        </div>
        <button
          onClick={() => openCreate(activeLocation?.key)}
          className="inline-flex items-center gap-2 rounded-lg px-4 py-2 text-sm font-semibold text-white shadow-sm"
          style={{ backgroundColor: PRIMARY }}
        >
          <Plus size={16} />{activeLocation?.key === 'guides.packing' && locationContents.length ? '編輯裝備原稿' : '新增內容'}
        </button>
      </div>

      {section === 'course_documents' && <CoachSummarySettingsForm key={currentClientCode()} />}

      <div className="mt-5">
        <div className="grid gap-5 xl:grid-cols-[minmax(0,1.08fr)_minmax(0,0.92fr)]">
        <section className="min-w-0 space-y-4">
          <div className="rounded-2xl bg-white p-4 shadow-sm dark:border dark:border-slate-700/70 dark:bg-[#172131] dark:shadow-none">
            <div className="flex items-center justify-between gap-3">
              <div>
                <div className="text-sm font-bold text-slate-950 dark:text-white">1. 選擇官網頁面</div>
                <div className="mt-1 text-xs text-slate-500 dark:text-slate-400">先決定要改哪一個前台頁面。</div>
              </div>
              <label className="relative hidden w-72 sm:block">
                <Search size={16} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-slate-400" />
                <input
                  value={search}
                  onChange={(event) => setSearch(event.target.value)}
                  placeholder="搜尋目前區塊內容"
                  className="w-full rounded-xl border border-slate-200 bg-white py-2.5 pl-10 pr-3 text-sm text-slate-900 outline-none placeholder:text-slate-400 focus:border-[#8b5cf6] focus:ring-2 focus:ring-[#8b5cf6]/15 dark:border-slate-700 dark:bg-[#0f1724] dark:text-slate-100 dark:placeholder:text-slate-500"
                />
              </label>
            </div>

            <div className="mt-4 flex gap-2 overflow-x-auto pb-1">
              {groups.map((group) => {
                const count = contentItems.filter((item) => group.locations.some((location) => location.key === item.location_key)).length
                const active = activeGroup === group.id
                return (
                  <button
                    key={group.id}
                    type="button"
                    onClick={() => {
                      setActiveGroup(group.id)
                      setActiveLocationKey(defaultLocationByGroup[group.id])
                      setSelectedId(null)
                      setSearch('')
                    }}
                    className={`min-w-[132px] rounded-xl border px-3 py-3 text-left transition-colors ${
                      active
                        ? 'border-[#8b5cf6] bg-[#f5f3ff] text-[#4c1d95] dark:bg-[#2b2354] dark:text-white'
                        : 'border-slate-200 bg-white text-slate-600 hover:bg-slate-50 dark:border-slate-700 dark:bg-[#111827] dark:text-slate-300 dark:hover:bg-[#1f2937]'
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-sm font-bold">{group.label}</span>
                      <span className={`rounded-full px-2 py-0.5 text-xs font-semibold ${active ? 'bg-[#8b5cf6] text-white' : 'bg-slate-100 text-slate-500 dark:bg-slate-800 dark:text-slate-300'}`}>
                        {count}
                      </span>
                    </div>
                  </button>
                )
              })}
              {!contentTypes && !section && <button
                type="button"
                onClick={() => setStructureOpen(true)}
                className="min-w-[132px] rounded-xl border border-dashed border-slate-300 px-3 py-3 text-left text-sm font-bold text-slate-600 transition-colors hover:bg-slate-50 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-[#1f2937]"
              >
                + 管理頁面
              </button>}
            </div>

            <div className="mt-5">
              <div className="text-sm font-bold text-slate-950 dark:text-white">2. 選擇頁面區塊</div>
              <div className="mt-2 grid gap-2 sm:grid-cols-2">
                {groupInfo.locations.map((location) => {
                  const count = groupContents.filter((item) => item.location_key === location.key).length
                  const active = activeLocation.key === location.key
                  return (
                    <button
                      key={location.key}
                      type="button"
                      onClick={() => {
                        setActiveLocationKey(location.key)
                        setSelectedId(null)
                        setSearch('')
                      }}
                      className={`rounded-xl border px-3 py-3 text-left transition-colors ${
                        active
                          ? 'border-[#8b5cf6] bg-[#f5f3ff] text-[#4c1d95] dark:bg-[#2b2354] dark:text-white'
                          : 'border-slate-200 bg-white text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:bg-[#111827] dark:text-slate-300 dark:hover:bg-[#1f2937]'
                      }`}
                    >
                      <div className="flex items-start justify-between gap-2">
                        <span className="text-sm font-bold">{location.label}</span>
                        <span className={`rounded-full px-2 py-0.5 text-xs font-semibold ${active ? 'bg-[#8b5cf6] text-white' : 'bg-slate-100 text-slate-500 dark:bg-slate-800 dark:text-slate-300'}`}>
                          {count}
                        </span>
                      </div>
                      <div className="mt-1 line-clamp-2 text-xs leading-5 text-slate-500 dark:text-slate-400">{location.hint}</div>
                    </button>
                  )
                })}
              </div>
            </div>

            <label className="relative mt-4 block sm:hidden">
              <Search size={16} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-slate-400" />
              <input
                value={search}
                onChange={(event) => setSearch(event.target.value)}
                placeholder="搜尋目前區塊內容"
                className="w-full rounded-xl border border-slate-200 bg-white py-2.5 pl-10 pr-3 text-sm text-slate-900 outline-none placeholder:text-slate-400 focus:border-[#8b5cf6] focus:ring-2 focus:ring-[#8b5cf6]/15 dark:border-slate-700 dark:bg-[#0f1724] dark:text-slate-100 dark:placeholder:text-slate-500"
              />
            </label>
          </div>

          <section className="rounded-2xl bg-white shadow-sm dark:border dark:border-slate-700/70 dark:bg-[#172131] dark:shadow-none">
            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 px-5 py-4 dark:border-slate-700">
              <div>
                <div className="text-sm font-bold text-slate-950 dark:text-white">3. 需要設定的資料</div>
                <h3 className="mt-1 text-lg font-bold text-slate-950 dark:text-white">{activeLocation.label}</h3>
                <p className="mt-1 text-sm text-slate-500 dark:text-slate-400">{activeLocation.hint}</p>
              </div>
              <button
                type="button"
                onClick={() => openCreate(activeLocation.key)}
                className="inline-flex items-center gap-2 rounded-lg px-3 py-2 text-sm font-semibold text-white shadow-sm"
                style={{ backgroundColor: PRIMARY }}
              >
                <Plus size={15} />{activeLocation.key === 'guides.packing' && locationContents.length ? '編輯裝備原稿' : '新增資料'}
              </button>
            </div>

            {locationContents.length === 0 ? (
              <div className="px-5 py-14 text-center">
                <div className="mx-auto flex h-12 w-12 items-center justify-center rounded-full bg-slate-100 text-slate-400 dark:bg-slate-800 dark:text-slate-500">
                  <ImageIcon size={20} />
                </div>
                <div className="mt-3 text-sm font-bold text-slate-950 dark:text-white">這個區塊還沒有內容</div>
                <button
                  type="button"
                  onClick={() => openCreate(activeLocation.key)}
                  className="mt-4 inline-flex items-center gap-2 rounded-lg px-4 py-2 text-sm font-semibold text-white"
                  style={{ backgroundColor: PRIMARY }}
                >
                  <Plus size={15} />新增第一筆
                </button>
              </div>
            ) : (
              <div className="grid gap-3 p-5">
                {locationContents.map((item) => (
                  <ContentTile
                    key={item.id}
                    item={item}
                    selected={selectedItem?.id === item.id}
                    onSelect={() => setSelectedId(item.id)}
                    onEdit={() => openEdit(item)}
                    onDelete={() => {
                      if (confirm(`確定刪除「${item.title || locationMap[item.location_key]?.label || getLocationLabel(item.location_key)}」？`)) {
                        deleteMutation.mutate(item.id)
                      }
                    }}
                  />
                ))}
              </div>
            )}
          </section>
        </section>

        <PreviewSidePanel
          item={selectedItem}
          groupLabel={groupInfo.label}
          location={activeLocation}
          onEdit={selectedItem ? () => openEdit(selectedItem) : undefined}
        />
        </div>
      </div>

      {drawerOpen && (
        <ContentDrawer
          groups={groups}
          contentTypes={contentTypes}
          group={activeGroup}
          initialLocation={createLocation}
          item={editing}
          galleryItems={contentItems.filter(content => content.location_key === 'photography.gallery')}
          articleCategories={[...new Set([...GUIDE_CATEGORIES, ...contentItems.filter(content=>content.location_key==='guides.articles').map(content=>String(content.metadata?.category || content.tags?.[0] || '')).filter(Boolean)])]}
          resortOptions={contentItems
            .filter((content) => content.location_key === 'course.resorts')
            .map((content) => ({
              value: String(content.metadata?.slug || content.external_id || '').trim(),
              label: content.title || content.external_id,
            }))
            .filter((option) => option.value)}
          onClose={() => {
            setDrawerOpen(false)
            setEditing(null)
            setCreateLocation(null)
          }}
          onSubmit={(data) => {
            setSaveError('')
            if (editing) updateMutation.mutate({ id: editing.id, data })
            else createMutation.mutate(data)
          }}
          isSaving={createMutation.isPending || updateMutation.isPending}
          saveError={saveError}
        />
      )}
      {structureOpen && !contentTypes && !section && (
        <StructureDrawer
          groups={groups}
          activeGroupId={activeGroup}
          onClose={() => setStructureOpen(false)}
          onSubmit={(nextGroups) => structureMutation.mutate(nextGroups)}
          isSaving={structureMutation.isPending}
        />
      )}
    </div>
  )
}

function PreviewSidePanel({
  item,
  groupLabel,
  location,
  onEdit,
}: {
  item: SiteContentItem | null
  groupLabel: string
  location: LocationInfo
  onEdit?: () => void
}) {
  const previewSlug = location.key === 'course.resort-pages' ? String(item?.metadata?.slug || item?.external_id || '') : item?.external_id
  const articlePreview = location.key === 'guides.articles' && item && guideArticleMode(item) === 'internal'
    ? `${getTenantBasePath()}/guides/articles/${item.id}?cmsPreview=guides.articles` : undefined
  const previewUrl = articlePreview || buildOfficialPreviewUrl(location.key, previewSlug)

  return (
    <aside className="self-start rounded-2xl bg-white p-4 shadow-sm dark:border dark:border-slate-700/70 dark:bg-[#172131] dark:shadow-none xl:sticky xl:top-4">
      <div className="flex items-start justify-between gap-3">
        <div>
          <div className="text-sm font-bold text-slate-950 dark:text-white">正式官網預覽</div>
          <div className="mt-1 text-xs leading-5 text-slate-500 dark:text-slate-400">
            已儲存內容：{groupLabel} / {location.label}
          </div>
        </div>
        <div className="flex shrink-0 gap-2">
          <a
            href={previewUrl}
            target="_blank"
            rel="noreferrer"
            className="inline-flex items-center gap-1 rounded-lg border border-slate-200 px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"
          >
            <ExternalLink size={14} />開啟
          </a>
          {onEdit && (
            <button
              type="button"
              onClick={onEdit}
              className="inline-flex items-center gap-1 rounded-lg border border-slate-200 px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"
            >
              <Edit size={14} />編輯
            </button>
          )}
        </div>
      </div>

      <div className="mt-4">
        <OfficialSiteFrame key={`${item?.id || 'empty'}-${item?.updated_at || ''}`} location={location} externalId={previewSlug} explicitUrl={articlePreview} heightClassName="h-[620px]" />
      </div>

      <div className="mt-4 rounded-xl bg-slate-50 p-3 text-xs leading-5 text-slate-600 dark:bg-[#111827] dark:text-slate-300">
        <div className="font-bold text-slate-950 dark:text-white">目前設定位置</div>
        <div className="mt-1 text-slate-600 dark:text-slate-400">{location.hint}</div>
        <div className="mt-1 break-all text-slate-500 dark:text-slate-500">{previewUrl}</div>
        {item && (
          <div className="mt-3 flex flex-wrap gap-2">
            <StatusPill status={item.computed_status || item.status} />
            <span className="rounded-full bg-white px-2 py-1 font-semibold text-slate-600 ring-1 ring-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:ring-slate-700">
              {getTypeLabel(item.content_type)}
            </span>
          </div>
        )}
      </div>
    </aside>
  )
}

function OfficialSiteFrame({ location, externalId = '', explicitUrl, heightClassName = 'h-[520px]' }: { location: LocationInfo; externalId?: string; explicitUrl?: string; heightClassName?: string }) {
  const previewUrl = explicitUrl || buildOfficialPreviewUrl(location.key, externalId)

  return (
    <div className="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-sm dark:border-slate-700 dark:bg-[#0f1724] dark:shadow-none">
      <div className="flex items-center justify-between border-b border-slate-200 bg-slate-50 px-3 py-2 dark:border-slate-700 dark:bg-[#111827]">
        <div className="min-w-0">
          <div className="truncate text-xs font-bold text-slate-900 dark:text-white">正式官網頁面</div>
          <div className="mt-0.5 truncate text-[11px] text-slate-500 dark:text-slate-400">{location.label}</div>
        </div>
        <a
          href={previewUrl}
          target="_blank"
          rel="noreferrer"
          className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-slate-200 bg-white px-2 py-1 text-[11px] font-semibold text-slate-600 hover:bg-slate-50 dark:border-slate-700 dark:bg-[#172131] dark:text-slate-200 dark:hover:bg-slate-800"
        >
          <ExternalLink size={12} />新分頁
        </a>
      </div>
      <iframe
        key={previewUrl}
        title={`${location.label} 官網預覽`}
        src={previewUrl}
        className={`${heightClassName} w-full bg-white`}
      />
      <div className="border-t border-slate-200 bg-slate-50 px-3 py-2 text-[11px] leading-5 text-slate-500 dark:border-slate-700 dark:bg-[#111827] dark:text-slate-400">
        這裡載入的是目前官網路由；資料儲存後重新載入即可對照前台結果。
      </div>
    </div>
  )
}

function ContentTile({
  item,
  selected,
  onSelect,
  onEdit,
  onDelete,
}: {
  item: SiteContentItem
  selected: boolean
  onSelect: () => void
  onEdit: () => void
  onDelete: () => void
}) {
  const text = getContentPreviewText(item)
  const isFaq = item.location_key === FAQ_LOCATION
  const faqCategory = isFaq ? faqCategoryForSection(faqSectionTitle(item)) : undefined
  const tags = isFaq
    ? item.tags?.filter(tag => !FAQ_CATEGORIES.some(({ label, sections }) => tag === label || sections.includes(tag)))
    : item.tags
  const period = `${formatDateTime(item.start_at) || '不限開始'} / ${formatDateTime(item.end_at) || '不限結束'}`

  return (
    <article
      role="button"
      tabIndex={0}
      onClick={onSelect}
      onKeyDown={(event) => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault()
          onSelect()
        }
      }}
      className={`overflow-hidden rounded-2xl border bg-white text-left outline-none transition dark:bg-[#111827] ${
        selected ? 'border-[#8b5cf6] shadow-md shadow-[#8b5cf6]/10 dark:shadow-[#8b5cf6]/15' : 'border-slate-200 hover:border-slate-300 hover:shadow-sm dark:border-slate-700 dark:hover:border-slate-600 dark:hover:shadow-none'
      }`}
    >
      <div className="grid gap-0 sm:grid-cols-[150px_minmax(0,1fr)]">
        <ContentTileMedia item={item} />
        <div className="min-w-0 p-4">
          <div className="flex items-start justify-between gap-3">
            <div className="min-w-0">
              <div className="truncate text-base font-bold text-slate-950 dark:text-white">{item.title || '未命名內容'}</div>
              <div className="mt-1 text-xs font-semibold text-slate-500 dark:text-slate-400">{getTypeLabel(item.content_type)} · 排序 {item.display_order || 0}</div>
            </div>
            <StatusPill status={item.computed_status || item.status} />
          </div>
          <p className="mt-3 line-clamp-3 text-sm leading-6 text-slate-600 dark:text-slate-300">{text}</p>
          <div className="mt-3 flex flex-wrap gap-2">
            <span className="rounded-full bg-slate-100 px-2 py-1 text-xs font-semibold text-slate-600 dark:bg-slate-800 dark:text-slate-300">{period}</span>
            {item.is_pinned && <span className="rounded-full bg-[#fef3c7] px-2 py-1 text-xs font-semibold text-amber-800">置頂</span>}
          </div>
          {isFaq && (
            <p className="mt-3 text-xs font-semibold text-slate-700 dark:text-slate-200">
              分類：{faqCategory?.label ?? '未分類'}
            </p>
          )}
          {item.location_key !== 'photography.gallery' && <TagList tags={tags ?? []} />}
          <div className="mt-4 flex justify-end gap-2">
            <button
              type="button"
              onClick={(event) => {
                event.stopPropagation()
                onEdit()
              }}
              className="inline-flex items-center gap-1 rounded-lg border border-slate-200 px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"
            >
              <Edit size={14} />編輯
            </button>
            <button
              type="button"
              onClick={(event) => {
                event.stopPropagation()
                onDelete()
              }}
              className="inline-flex items-center gap-1 rounded-lg border border-red-100 px-3 py-1.5 text-xs font-semibold text-red-600 hover:bg-red-50"
            >
              <Trash2 size={14} />刪除
            </button>
          </div>
        </div>
      </div>
    </article>
  )
}

function ContentTileMedia({ item }: { item: SiteContentItem }) {
  const imageUrl = item.image_url || getFirstBlockImage(normalizeContentBlocks(item.metadata, item.body, item.image_url))
  if (imageUrl) {
    return <img src={imageUrl} alt="" className="h-full min-h-[150px] w-full object-cover" />
  }

  if (item.content_type === 'review') {
    const initials = item.title.slice(0, 2) || 'SL'
    return (
      <div className="flex h-full min-h-[150px] flex-col items-center justify-center bg-[#eef4fb] px-4 text-center text-[#2f6fa7]">
        <div className="flex h-14 w-14 items-center justify-center rounded-full bg-white text-sm font-bold shadow-sm">{initials}</div>
        <div className="mt-3 flex gap-0.5 text-[#f0a23a]">
          {Array.from({ length: 5 }).map((_, index) => <Star key={index} size={13} fill="currentColor" />)}
        </div>
      </div>
    )
  }

  return (
    <div className="flex h-full min-h-[150px] items-center justify-center bg-slate-100 text-slate-400">
      <ImageIcon size={28} />
    </div>
  )
}

function TagList({ tags }: { tags: string[] }) {
  if (!tags?.length) return null
  return (
    <div className="mt-3 flex flex-wrap gap-1">
      {tags.slice(0, 3).map((tag) => (
        <span key={tag} className="rounded-full bg-slate-100 px-2 py-0.5 text-[11px] font-semibold text-slate-600">
          {tag}
        </span>
      ))}
    </div>
  )
}

function StatusPill({ status }: { status: string }) {
  const cls = status === 'active'
    ? 'bg-emerald-100 text-emerald-700'
    : status === 'ended'
    ? 'bg-slate-200 text-slate-700'
    : status === 'hidden'
    ? 'bg-red-100 text-red-700'
    : 'bg-amber-100 text-amber-800'
  return <span className={`inline-flex shrink-0 rounded-full px-2 py-1 text-xs font-semibold ${cls}`}>{getStatusLabel(status)}</span>
}

function CoursePricingEditor({
  metadata,
  onChange,
}: {
  metadata: Record<string, unknown>
  onChange: (metadata: Record<string, unknown>) => void
}) {
  const pricing = isRecord(metadata.pricing) ? metadata.pricing : {}
  const plans = isRecord(pricing.plans) ? pricing.plans : {}
  const columns = Array.isArray(pricing.columns) ? pricing.columns.map(String) : ['full', 'half']
  const addons = Array.isArray(pricing.addons) ? pricing.addons.filter(isRecord) : []
  const promotions = Array.isArray(pricing.promotions) ? pricing.promotions.filter(isRecord) : []
  const feeNotes = Array.isArray(pricing.fee_notes) ? pricing.fee_notes.map(String) : []

  const updatePricing = (patch: Record<string, unknown>) => onChange({
    ...metadata,
    pricing: { ...pricing, ...patch },
  })
  const updatePlan = (key: 'discount' | 'regular', patch: Record<string, unknown>) => {
    const current = isRecord(plans[key]) ? plans[key] : {}
    updatePricing({ plans: { ...plans, [key]: { ...current, ...patch } } })
  }
  const updatePlanRow = (key: 'discount' | 'regular', index: number, field: 'label' | 'full' | 'half', value: string) => {
    const current = isRecord(plans[key]) ? plans[key] : {}
    const rows = Array.isArray(current.rows) ? current.rows.map((row) => isRecord(row) ? { ...row } : {}) : []
    rows[index] = { ...rows[index], [field]: field === 'label' ? value : value === '' ? '' : Number(value) || value }
    updatePlan(key, { rows })
  }
  const addPlanRow = (key: 'discount' | 'regular') => {
    const current = isRecord(plans[key]) ? plans[key] : {}
    const rows = Array.isArray(current.rows) ? current.rows.filter(isRecord) : []
    updatePlan(key, { rows: [...rows, { label: '', full: '', half: '' }] })
  }
  const removePlanRow = (key: 'discount' | 'regular', index: number) => {
    const current = isRecord(plans[key]) ? plans[key] : {}
    const rows = Array.isArray(current.rows) ? current.rows.filter(isRecord) : []
    updatePlan(key, { rows: rows.filter((_, rowIndex) => rowIndex !== index) })
  }
  const showHalfDay = columns.includes('half')

  return (
    <FormSection title="3. 官網價目設定">
      <p className="mb-4 text-xs text-gray-500 dark:text-gray-400">這裡只控制官網展示價格；客人訂課時的實際計價請到「基本設定 → 課程定價」設定。</p>
      <div className="grid gap-4 md:grid-cols-2">
        <TextInput label="雪季標題" value={String(pricing.season_label || '')} placeholder="25-26 SEASON" onChange={(value) => updatePricing({ season_label: value })} />
        <TextInput label="幣別" value={String(pricing.currency || 'NT$')} placeholder="NT$" onChange={(value) => updatePricing({ currency: value })} />
      </div>
      <label className="mt-4 flex items-center gap-2 text-sm font-medium text-gray-700 dark:text-gray-200">
        <input
          type="checkbox"
          checked={showHalfDay}
          onChange={(event) => updatePricing({ columns: event.target.checked ? ['full', 'half'] : ['full'] })}
          className="h-4 w-4 rounded border-gray-300 text-[#8b5cf6] focus:ring-[#8b5cf6]"
        />
        顯示半天價格
      </label>

      {(['discount', 'regular'] as const).map((key) => {
        const plan = isRecord(plans[key]) ? plans[key] : {}
        const rows = Array.isArray(plan.rows) ? plan.rows.filter(isRecord) : []
        return (
          <div key={key} className="mt-5 rounded-xl border border-gray-200 p-4 dark:border-gray-700">
            <div className="grid gap-3 md:grid-cols-2">
              <TextInput label={key === 'discount' ? '優惠時段名稱' : '一般時段名稱'} value={String(plan.label || '')} onChange={(value) => updatePlan(key, { label: value })} />
              <TextInput label="適用日期" value={String(plan.period || '')} onChange={(value) => updatePlan(key, { period: value })} />
            </div>
            <div className="mt-3 space-y-3">
              {rows.map((row, index) => (
                <div key={`${key}-${index}`} className="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
                  <div className="grid gap-2 sm:grid-cols-3">
                    <TextInput label="人數" value={String(row.label || '')} placeholder="例如 1 人" onChange={(value) => updatePlanRow(key, index, 'label', value)} />
                    <TextInput label="全天價格" type="number" min={0} value={String(row.full ?? '')} onChange={(value) => updatePlanRow(key, index, 'full', value)} />
                    {showHalfDay && <TextInput label="半天價格" type="number" min={0} value={String(row.half ?? '')} onChange={(value) => updatePlanRow(key, index, 'half', value)} />}
                  </div>
                  <button type="button" onClick={() => removePlanRow(key, index)} className="mt-2 inline-flex items-center gap-1 text-xs text-red-600 hover:underline dark:text-red-400">
                    <Trash2 size={13} />移除第 {index + 1} 筆人數價格
                  </button>
                </div>
              ))}
              <button type="button" onClick={() => addPlanRow(key)} className="inline-flex items-center gap-1 rounded-lg border border-[#8b5cf6] px-3 py-2 text-sm font-medium text-[#8b5cf6] hover:bg-[#8b5cf6]/10">
                <Plus size={14} />新增人數價格
              </button>
            </div>
          </div>
        )
      })}

      <div className="mt-5 grid gap-4 md:grid-cols-2">
        <label className="block">
          <span className="mb-1 block text-xs font-medium text-gray-500 dark:text-gray-400">優惠說明（每行一項）</span>
          <textarea
            className={`${inputClass} min-h-[120px]`}
            value={promotions.map((promotion) => `${String(promotion.title || '')}｜${Array.isArray(promotion.lines) ? promotion.lines.map(String).join('；') : ''}`).join('\n')}
            onChange={(event) => updatePricing({
              promotions: event.target.value.split('\n').map((line) => line.trim()).filter(Boolean).map((line) => {
                const [title, details = ''] = line.split('｜')
                return { title: title.trim(), lines: details.split('；').map((item) => item.trim()).filter(Boolean) }
              }),
            })}
          />
        </label>
        <label className="block">
          <span className="mb-1 block text-xs font-medium text-gray-500 dark:text-gray-400">課程費用說明（每行一項）</span>
          <textarea className={`${inputClass} min-h-[120px]`} value={feeNotes.join('\n')} onChange={(event) => updatePricing({ fee_notes: event.target.value.split('\n').map((line) => line.trim()).filter(Boolean) })} />
        </label>
      </div>

      <details className="mt-5 rounded-lg border border-gray-200 p-4 dark:border-gray-700">
        <summary className="cursor-pointer text-sm font-semibold text-gray-700 dark:text-gray-200">加購與指定費</summary>
        <div className="mt-3 space-y-4">
          {addons.map((addon, addonIndex) => {
            const rows = Array.isArray(addon.rows) ? addon.rows : []
            return (
              <div key={addonIndex} className="rounded-lg bg-gray-50 p-3 dark:bg-gray-800">
                <TextInput label="項目名稱" value={String(addon.title || '')} onChange={(value) => {
                  const next = addons.map((item, index) => index === addonIndex ? { ...item, title: value } : item)
                  updatePricing({ addons: next })
                }} />
                <textarea
                  className={`${inputClass} mt-2 min-h-[88px]`}
                  aria-label={`${String(addon.title || '加購')}明細`}
                  value={rows.map((row) => Array.isArray(row) ? row.map(String).join('｜') : '').join('\n')}
                  onChange={(event) => {
                    const nextRows = event.target.value.split('\n').map((line) => line.trim()).filter(Boolean).map((line) => line.split('｜').map((part) => part.trim()))
                    const next = addons.map((item, index) => index === addonIndex ? { ...item, rows: nextRows } : item)
                    updatePricing({ addons: next })
                  }}
                />
              </div>
            )
          })}
        </div>
      </details>
    </FormSection>
  )
}

function ContentDrawer({
  groups,
  contentTypes,
  group,
  initialLocation,
  item,
  galleryItems,
  articleCategories = GUIDE_CATEGORIES,
  resortOptions,
  onClose,
  onSubmit,
  isSaving,
  saveError = '',
}: {
  groups: GroupInfo[]
  contentTypes?: SiteContentType[]
  group: ContentGroup
  initialLocation: string | null
  item: SiteContentItem | null
  galleryItems: SiteContentItem[]
  articleCategories?: string[]
  resortOptions: { value: string; label: string }[]
  onClose: () => void
  onSubmit: (data: SiteContentWriteData) => void
  isSaving: boolean
  saveError?: string
}) {
  const groupInfo = groups.find((candidate) => candidate.id === group) || groups[0]
  const editorDialog = useRef<HTMLDivElement>(null)
  useEffect(()=>{
    const previousFocus = document.activeElement as HTMLElement|null
    const previousOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    editorDialog.current?.focus()
    return ()=>{document.body.style.overflow=previousOverflow;previousFocus?.focus()}
  },[])
  const drawerLocationMap = useMemo(() => buildLocationMap(groups), [groups])
  const [form, setForm] = useState<SiteContentWriteData>(() => item ? {
    content_type: item.content_type,
    location_key: item.location_key,
    title: item.title || '',
    subtitle: item.subtitle || '',
    summary: item.summary || '',
    body: item.body || '',
    image_url: item.image_url || '',
    link_url: item.link_url || '',
    source: item.source || '',
    external_id: item.external_id || '',
    tags: item.tags || [],
    metadata: item.metadata || {},
    status: item.status || 'draft',
    start_at: item.start_at,
    end_at: item.end_at,
    display_order: item.display_order || 0,
    is_pinned: !!item.is_pinned,
  } : makeEmptyForm(initialLocation || groupInfo?.locations[0]?.key, initialLocation ? drawerLocationMap[initialLocation] : groupInfo?.locations[0]))
  const formLocation = drawerLocationMap[form.location_key] || groupInfo.locations[0]
  const isFaq = form.location_key === FAQ_LOCATION
  const faqCategory = isFaq
    ? faqCategoryForSection(faqSectionTitle(form)) ?? (item ? undefined : FAQ_CATEGORIES[0])
    : undefined
  const isPhotographyPage = ['photography.winter', 'photography.summer'].includes(form.location_key)
  const isAboutPage = ['about.snowland', 'about.join-us'].includes(form.location_key)
  const isHomepagePresentation = ['homepage.hero','homepage.intro','homepage.coaches','homepage.contact'].includes(form.location_key)
  const isArticlePage = form.location_key === 'guides.packing' || (['guides.article-pages','guides.articles'].includes(form.location_key) && isRecord(form.metadata?.article) && guideArticleMode(form) === 'internal')
  const isSiteFooter = form.location_key === 'site.footer'
  const isTracking = form.location_key === 'site.tracking'
  const isWaiver = form.location_key === 'membership.waiver'
  const isInsuranceNotice = form.location_key === 'membership.insurance-notice'
  const isPreCourseDocument = isWaiver || isInsuranceNotice
  const policyPageKey = ({'policy.membership-terms':'membershipTerms','policy.privacy-policy':'privacyPolicy','policy.cancellation-policy':'cancellationPolicy'} as Record<string,string>)[form.location_key]
  const isCheckoutPolicy = !!policyPageKey
  const currentPolicies = useQuery({queryKey:['admin','checkout-policies',getTenantBasePath()],queryFn:fetchCheckoutPolicies,enabled:isCheckoutPolicy&&!item})
  useEffect(()=>{
    const page=currentPolicies.data?.pages[policyPageKey]
    if(isCheckoutPolicy&&!item&&page) setForm(previous=>previous.body?previous:{...previous,title:page.title,body:page.body})
  },[isCheckoutPolicy,item,currentPolicies.data,policyPageKey])
  const currentWaiver = useQuery({queryKey:['admin','current-waiver',currentClientCode()],queryFn:fetchCurrentWaiver,enabled:isWaiver&&!item})
  useEffect(()=>{
    if (!isWaiver || item || !currentWaiver.data) return
    const document = currentWaiver.data
    setForm(previous=>previous.body ? previous : {
      ...previous, title:previous.title||document.title, body:document.body, link_url:document.source_url,
      metadata:{...previous.metadata, questions:document.questions || [], is_draft:document.is_draft},
    })
  },[isWaiver,item,currentWaiver.data])
  const isStructuredPage = isPhotographyPage || isArticlePage || isAboutPage || isHomepagePresentation || isSiteFooter || isTracking || isPreCourseDocument || isCheckoutPolicy || form.location_key === 'course.areas'
  const isGuideListing = form.location_key === 'guides.articles'
  const isGuideCms = isGuideListing || isArticlePage
  const isOfferPage = ['offers.earlybird','offers.referral','offers.promo'].includes(form.location_key)
  const guideMode = guideArticleMode(form)
  const [articleUploads, setArticleUploads] = useState(0)
  const articleImageConfig = useQuery({
    queryKey: ['admin', 'article-image-config', currentClientCode()],
    queryFn: fetchArticleImageConfig,
    enabled: isGuideCms,
  })
  const articleImages: GuideImageOptions = {
    config: articleImageConfig.data,
    failed: articleImageConfig.isError,
    upload: async (image, progress) => {
      setArticleUploads(count => count + 1)
      try { return await uploadArticleImage(image, progress) }
      finally { setArticleUploads(count => count - 1) }
    },
  }
  const guideBlocks = isGuideCms ? readGuideBlocks(form.metadata, isArticlePage ? '' : form.body) : []
  const setGuideBlocks = (update: (blocks: GuideBlock[]) => GuideBlock[]) => setForm(previous => {
    const current = readGuideBlocks(previous.metadata, isArticlePage ? '' : previous.body)
    const blocks = update(current)
    const image_url = isArticlePage || (previous.image_url && previous.image_url !== firstGuideImage(current))
      ? previous.image_url : firstGuideImage(blocks)
    const stored = serializeGuideBlocks(blocks)
    const metadata: Record<string, unknown> = { ...previous.metadata, ...stored }
    delete metadata.blocks
    if (!stored.guide_interactive_blocks) delete metadata.guide_interactive_blocks
    return { ...previous, image_url, body: guideBlocksText(blocks),
      metadata }
  })
  const basePricingResortOptions = resortOptions.length && !resortOptions.some(option => option.value === 'off-piste-guide')
    ? [...resortOptions, {value: 'off-piste-guide', label: '野雪嚮導'}]
    : resortOptions
  const pricingResortOptions = basePricingResortOptions.length && form.external_id && !basePricingResortOptions.some((option) => option.value === form.external_id)
    ? [{ value: form.external_id, label: form.external_id }, ...basePricingResortOptions]
    : basePricingResortOptions
  const resortPageSlug = String(form.metadata?.slug || form.external_id || '')
  const pricingMetadata = isRecord(form.metadata?.pricing) ? form.metadata.pricing : {}
  const pricingPlans = isRecord(pricingMetadata.plans) ? pricingMetadata.plans : {}
  const pricingRows = (['discount', 'regular'] as const).flatMap((key) => {
    const plan = isRecord(pricingPlans[key]) ? pricingPlans[key] : {}
    return Array.isArray(plan.rows) ? plan.rows.filter(isRecord) : []
  })
  const pricingHasHalfDay = !Array.isArray(pricingMetadata.columns) || pricingMetadata.columns.includes('half')
  const hasIncompletePricingRows = pricingRows.some((row) => [row.label, row.full, ...(pricingHasHalfDay ? [row.half] : [])].some((value) => value === null || value === undefined || String(value).trim() === ''))
  const cannotPublishEmptyPricing = form.location_key === 'course.pricing' && form.status === 'active' && (!pricingRows.length || hasIncompletePricingRows)
  const draftBlocks = normalizeContentBlocks(form.metadata, form.body, form.image_url)
  const setDraftBlocks = (blocks: CmsContentBlock[]) => {
    setForm((prev) => ({
      ...prev,
      body: blocksToPlainText(blocks),
      image_url: !prev.image_url || prev.image_url === getFirstBlockImage(normalizeContentBlocks(prev.metadata, prev.body, prev.image_url))
        ? getFirstBlockImage(blocks) : prev.image_url,
      metadata: {
        ...(prev.metadata || {}),
        blocks,
      },
    }))
  }

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault()
    if (cannotPublishEmptyPricing || articleUploads > 0) return
    const normalizedBlocks = normalizeContentBlocks(form.metadata, form.body, form.image_url)
    const metadata = form.location_key === 'course.pricing'
      ? { ...form.metadata, pricing: { columns: ['full', 'half'], ...pricingMetadata } }
      : isFaq && !item && faqCategory ? { ...form.metadata, section: faqCategory.sections[0] } : form.metadata
    const preserveBody = isWaiver || isCheckoutPolicy || form.location_key === 'membership.insurance-notice' || isFaq
    const articleFields: Partial<Pick<SiteContentWriteData, 'title' | 'summary' | 'image_url'>> = {}
    if (isArticlePage) {
      const article = isRecord(metadata.article) ? metadata.article : {}
      const previous = isRecord(item?.metadata.article) ? item.metadata.article : {}
      for (const [field, source] of [['title', 'title'], ['summary', 'lead'], ['image_url', 'heroImage']] as const) {
        if (!item || article[source] !== previous[source]) articleFields[field] = String(article[source] || '')
      }
    }
    onSubmit({
      ...form,
      ...articleFields,
      external_id: form.location_key === 'course.resort-pages' ? resortPageSlug : form.external_id,
      body: preserveBody || isGuideCms ? form.body : blocksToPlainText(normalizedBlocks),
      image_url: isArticlePage ? articleFields.image_url ?? form.image_url
        : isGuideCms || isFaq ? form.image_url
        : form.image_url || getFirstBlockImage(normalizedBlocks),
      start_at: isFaq ? form.start_at : fromDateTimeInput(toDateTimeInput(form.start_at)),
      end_at: isFaq ? form.end_at : fromDateTimeInput(toDateTimeInput(form.end_at)),
      display_order: Number(form.display_order) || 0,
      tags: form.tags.map((tag) => tag.trim()).filter(Boolean),
      metadata: isTracking || isCheckoutPolicy || isInsuranceNotice || isFaq ? metadata : {
        ...(metadata || {}),
        ...(!isGuideCms && { blocks: normalizedBlocks }),
        ...(isArticlePage && isGuideListing && metadata.date !== item?.metadata.date
          ? {article:{...(metadata.article as Record<string,unknown>),date:metadata.date || ''}} : {}),
      },
    })
  }

  return (
    <div ref={editorDialog} role="dialog" aria-modal="true" aria-labelledby="site-content-editor-title" tabIndex={-1} className="fixed inset-0 z-50 flex justify-end bg-black/50 outline-none" onKeyDown={event=>{
      if(event.key==='Escape'&&!isSaving){event.preventDefault();onClose();return}
      if(event.key!=='Tab')return
      const focusable=Array.from(event.currentTarget.querySelectorAll<HTMLElement>('button, input, select, textarea, a[href], summary, [tabindex]')).filter(element=>!element.hasAttribute('disabled')&&element.tabIndex>=0&&element.getClientRects().length>0)
      const first=focusable[0],last=focusable[focusable.length-1]
      if(event.shiftKey&&(document.activeElement===first||document.activeElement===editorDialog.current)){event.preventDefault();last?.focus()}
      else if(!event.shiftKey&&document.activeElement===last){event.preventDefault();first?.focus()}
    }}>
      <form onSubmit={handleSubmit} className="flex h-full w-full max-w-[1440px] flex-col bg-white shadow-xl dark:bg-gray-900">
        <div className="flex items-center justify-between border-b border-gray-200 px-6 py-4 dark:border-gray-800">
          <div>
            <h2 id="site-content-editor-title" className="text-lg font-bold text-gray-900 dark:text-white">{item ? '編輯網站內容' : '新增網站內容'}</h2>
            <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">{isStructuredPage ? '依原版型修改欄位；儲存後官網才會更新。' : '填寫資料後，下方預覽會同步更新。'}</p>
          </div>
          <button type="button" aria-label="關閉內容編輯" onClick={onClose} className="min-h-11 min-w-11 rounded-lg p-2 text-gray-500 hover:bg-gray-100 dark:hover:bg-gray-800">
            <X size={18} />
          </button>
        </div>

        <div className="min-h-0 flex-1 overflow-y-auto lg:grid lg:grid-cols-12 lg:overflow-hidden">
          <div className="space-y-5 p-6 lg:col-span-7 lg:overflow-y-auto">
            <FormSection title="1. 這段內容放在哪裡">
              <div className="grid gap-4 md:grid-cols-2">
                <label className="block">
                  <span className="mb-1 block text-xs font-medium text-gray-500 dark:text-gray-400">網站位置</span>
                  <select
                    value={form.location_key}
                    disabled={isInsuranceNotice || Boolean(item && isCheckoutPolicy)}
                    onChange={(event) => {
                      const locationKey = event.target.value
                      setForm((prev) => ({
                        ...prev,
                        location_key: locationKey,
                        content_type: drawerLocationMap[locationKey]?.type || prev.content_type,
                        external_id: locationKey !== prev.location_key && ['course.pricing', 'course.resorts'].some((key) => key === locationKey || key === prev.location_key)
                          ? '' : prev.external_id,
                      }))
                    }}
                    className={inputClass}
                  >
                    {groupInfo.locations.filter(location => isInsuranceNotice || location.key !== 'membership.insurance-notice').map((location) => (
                      <option key={location.key} value={location.key}>
                        {location.label}
                      </option>
                    ))}
                  </select>
                  <p className="mt-1 text-xs text-gray-500">{drawerLocationMap[form.location_key]?.hint || getLocationHint(form.location_key)}</p>
                </label>

                <label className="block">
                  <span className="mb-1 block text-xs font-medium text-gray-500 dark:text-gray-400">狀態</span>
                  <select
                    value={form.status}
                    onChange={(event) => setForm((prev) => ({ ...prev, status: event.target.value as SiteContentStatus }))}
                    className={inputClass}
                  >
                    {STATUS_OPTIONS.map((status) => (
                      <option key={status.value} value={status.value} disabled={isInsuranceNotice && status.value === 'active' && Boolean(form.metadata?.is_draft)}>{isInsuranceNotice && status.value === 'active' ? '進行中 - 公開於會員課前資料' : `${status.label} - ${status.helper}`}</option>
                    ))}
                  </select>
                </label>
              </div>
              {isFaq && (
                <label className="mt-4 block">
                  <span className="mb-1 block text-xs font-medium text-gray-700 dark:text-gray-200">FAQ 分類</span>
                  <select
                    value={faqCategory?.slug ?? ''}
                    className={`${inputClass} min-h-11`}
                    onChange={(event) => {
                      const selected = FAQ_CATEGORIES.find(({ slug }) => slug === event.target.value)
                      if (selected) setForm((prev) => ({ ...prev, metadata: { ...prev.metadata, section: selected.sections[0] } }))
                    }}
                  >
                    {!faqCategory && <option value="" disabled>未分類</option>}
                    {FAQ_CATEGORIES.map(({ slug, label }) => <option key={slug} value={slug}>{label}</option>)}
                  </select>
                </label>
              )}
              {form.location_key === 'course.pricing' && (
                <label className="mt-4 block">
                  <span className="mb-1 block text-xs font-medium text-gray-700 dark:text-gray-200">這份價目要顯示在哪個雪場？</span>
                  {pricingResortOptions.length ? (
                    <select required value={form.external_id} onChange={(event) => setForm((prev) => ({ ...prev, external_id: event.target.value }))} className={inputClass}>
                      <option value="">請選擇雪場</option>
                      {pricingResortOptions.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
                    </select>
                  ) : (
                    <input required value={form.external_id} onChange={(event) => setForm((prev) => ({ ...prev, external_id: event.target.value.trim().toLowerCase() }))} placeholder="例如 tomamu" className={inputClass} />
                  )}
                  <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">{pricingResortOptions.length ? '選擇官網雪場列表中的雪場。' : '目前沒有雪場列表，請填入官網網址 /course/ 後面的雪場代號。'}</p>
                </label>
              )}
              {form.location_key === 'course.areas' && (
                <label className="mt-4 block">
                  <span className="mb-1 block text-xs font-medium text-gray-700 dark:text-gray-200">官網校區網址代號（建立後固定）</span>
                  <input required disabled={Boolean(item)} value={form.external_id} onChange={event=>setForm(prev=>({...prev,external_id:event.target.value.trim().toLowerCase()}))} placeholder="例如 tomamu-area" className={inputClass} />
                  <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">請以-area結尾；校區名稱、雪場分組及排序仍可隨時修改。</p>
                </label>
              )}
              {form.location_key === 'course.resorts' && <>
                <label className="mt-4 block">
                  <span className="mb-1 block text-xs font-medium text-gray-700 dark:text-gray-200">官網雪場網址代號</span>
                  <input required value={form.external_id} onChange={(event) => setForm((prev) => ({ ...prev, external_id: event.target.value.trim().toLowerCase() }))} placeholder="例如 tomamu" className={inputClass} />
                  <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">填入網址 /course/tomamu 中的 tomamu；後續價目會依此雪場連結顯示。</p>
                </label>
                <label className="mt-4 block">
                  <span className="mb-1 block text-xs font-medium text-gray-700 dark:text-gray-200">北海道地區</span>
                  <select
                    value={String(form.metadata?.region ?? '')}
                    onChange={(event) => setForm((prev) => ({
                      ...prev,
                      metadata: { ...prev.metadata, region: event.target.value },
                    }))}
                    className={inputClass}
                  >
                    <option value="">未設定</option>
                    {['道北', '道東', '道央', '道南'].map((region) => <option key={region}>{region}</option>)}
                  </select>
                </label>
              </>}
              {form.location_key === 'course.resort-pages' && (
                <label className="mt-4 block">
                  <span className="mb-1 block text-xs font-medium text-gray-700 dark:text-gray-200">這份介紹屬於哪個雪場？</span>
                  <select
                    required
                    value={resortPageSlug}
                    disabled={Boolean(item)}
                    onChange={(event) => setForm((prev) => ({
                      ...prev,
                      external_id: event.target.value,
                      metadata: { ...(prev.metadata || {}), slug: event.target.value },
                    }))}
                    className={inputClass}
                  >
                    <option value="">請選擇雪場</option>
                    {pricingResortOptions.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
                  </select>
                  <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">雪場介紹會顯示在該雪場的官網頁面；已建立的雪場代號不可變更。</p>
                </label>
              )}
            </FormSection>

            {isInsuranceNotice && <section aria-label="保險說明內容與版本" className="space-y-4 rounded-lg border border-gray-200 p-4 dark:border-gray-700">
              <h3 className="font-semibold text-gray-900 dark:text-white">保險說明內容與版本</h3>
              <p className="break-all text-xs text-gray-600 dark:text-gray-300">目前版本：{String(form.metadata?.version || '儲存時自動產生')}</p>
              <label className="block text-sm">保險說明標題<input required maxLength={200} value={form.title} onChange={event => setForm(prev => ({ ...prev, title: event.target.value }))} className={`mt-2 ${inputClass}`} /></label>
              <label className="block text-sm">保險說明完整正文<textarea required rows={12} value={form.body} onChange={event => setForm(prev => ({ ...prev, body: event.target.value }))} className={`mt-2 ${inputClass}`} /></label>
              <label className="flex min-h-11 items-start gap-3 text-sm leading-6">
                <input type="checkbox" className="mt-1 h-4 w-4 shrink-0" checked={Boolean(form.metadata?.is_draft)} onChange={event => {
                  const checked = event.target.checked
                  setForm(prev => ({ ...prev, status: checked ? 'draft' : prev.status, metadata: { ...prev.metadata, is_draft: checked } }))
                }} />
                文件仍待法務確認（儲存為草稿）
              </label>
              <p className="text-xs leading-6 text-gray-500 dark:text-gray-400">法務確認後，取消勾選並將狀態設為「進行中」再儲存。公開後會員可在學員投保資料區閱讀。</p>
            </section>}
            {isInsuranceNotice ? null : isCheckoutPolicy ? <section aria-label="訂課條款編輯" className="space-y-4"><p role="status" className="text-sm text-gray-600 dark:text-gray-300">草稿不會公開；公開後新訂單使用新版，原訂單同意的內容快照仍會保留。只有總部可變更。</p>{currentPolicies.isError && <p role="alert">現行條款載入失敗。<button type="button" className="min-h-11 px-3 underline" onClick={()=>currentPolicies.refetch()}>重試</button></p>}<label className="block text-sm text-gray-700 dark:text-gray-200">條款標題<input required value={form.title} onChange={event=>setForm(previous=>({...previous,title:event.target.value}))} className="mt-2 min-h-11 w-full rounded-lg border border-gray-300 bg-white p-3 text-gray-900 dark:border-gray-600 dark:bg-gray-900 dark:text-white" /></label><label className="block text-sm text-gray-700 dark:text-gray-200">條款完整正文<textarea required rows={16} value={form.body} onChange={event=>setForm(previous=>({...previous,body:event.target.value}))} className="mt-2 w-full rounded-lg border border-gray-300 bg-white p-3 text-gray-900 dark:border-gray-600 dark:bg-gray-900 dark:text-white" /></label></section> : isTracking ? <SiteTrackingFields value={form} onChange={patch=>setForm(prev=>({...prev,...patch}))}/> : isWaiver ? <><p role="status" className="text-xs text-gray-600 dark:text-gray-300">{currentWaiver.isError ? '現行文件尚未載入。' : currentWaiver.isLoading ? '正在讀取現行聲明書…' : !item ? '已帶入現行聲明書；儲存為草稿不會更改會員使用中的文件。' : '修改後儲存會更新這份文件；請先確認公開狀態。'}</p>{currentWaiver.isError&&<p role="alert" className="text-sm text-red-700 dark:text-red-200">現行文件無法載入。<button type="button" onClick={()=>currentWaiver.refetch()} className="min-h-11 px-2 underline">重試</button></p>}<WaiverDocumentFields value={form} onChange={patch=>setForm(prev=>({...prev,...patch}))}/></> : isSiteFooter ? <SiteFooterFields value={form} onChange={patch=>setForm(prev=>({...prev,...patch}))} /> : isHomepagePresentation ? <HomepagePresentationFields value={form} onChange={patch=>setForm(prev=>({...prev,...patch}))} /> : isArticlePage ? <p className="rounded-lg bg-gray-50 p-3 text-sm text-gray-600 dark:bg-gray-800 dark:text-gray-300">下方直接編輯文章標題、日期、首圖及原內文。</p> : form.location_key === 'course.pricing' || isPhotographyPage || isAboutPage ? (
              <FormSection title="2. 後台辨識名稱">
                <TextInput label="名稱（只在後台顯示）" value={form.title} placeholder="例如 26-27 星野課程價目" onChange={(value) => setForm((prev) => ({ ...prev, title: value }))} />
              </FormSection>
            ) : (
              <FormSection title="2. 前台會看到的標題">
                <div className="grid gap-4 md:grid-cols-2">
                  <TextInput label={form.content_type === 'review' ? '學員稱呼' : '標題'} value={form.title} onChange={(value) => setForm((prev) => ({ ...prev, title: value }))} />
                  <TextInput label={form.location_key === 'homepage.courses' ? '按鈕文字' : '副標題'} value={form.subtitle} onChange={(value) => setForm((prev) => ({ ...prev, subtitle: value }))} />
                </div>

                <label className="mt-4 block">
                  <span className="mb-1 block text-xs font-medium text-gray-500 dark:text-gray-400">短文字</span>
                  <textarea
                    value={form.summary}
                    onChange={(event) => setForm((prev) => ({ ...prev, summary: event.target.value }))}
                    className={`${inputClass} min-h-[76px]`}
                    placeholder="卡片上先看到的摘要"
                  />
                </label>
              </FormSection>
            )}

            {isHomepagePresentation || isSiteFooter || isInsuranceNotice || isWaiver || isTracking || isCheckoutPolicy ? null : form.location_key === 'course.areas' ? <CourseAreaFields metadata={form.metadata || {}} options={resortOptions} onChange={metadata=>setForm(prev=>({...prev,metadata}))} /> : form.location_key === 'homepage.courses' ? <p className="rounded-lg bg-gray-50 p-3 text-sm text-gray-600 dark:bg-gray-800 dark:text-gray-300">卡片使用上方的標題、按鈕文字與短文字；圖片、課程連結及順序在下方設定，不需要另外建立正文。</p> : isAboutPage ? <AboutPageEditor key={form.location_key} pageKey={form.location_key === 'about.snowland' ? 'about' : 'join-us'} metadata={form.metadata || {}} onChange={metadata => setForm(prev => ({...prev,metadata}))} /> : isArticlePage ? <>
              <ArticlePageEditor key={`${form.location_key}-${item?.id || 'new'}`} metadata={form.metadata} showDate={!isGuideListing}
                images={articleImages} onChange={metadata => setForm(prev => ({ ...prev, metadata }))} />
              <FormSection title="新增正文區塊"><GuideBlocksEditor blocks={guideBlocks} onChange={setGuideBlocks} images={articleImages} /></FormSection>
            </> : isPhotographyPage ? (
              <PhotographyPageEditor key={form.location_key} season={form.location_key.endsWith('winter') ? 'winter' : 'summer'} metadata={form.metadata || {}}
                onChange={metadata => setForm(prev => ({ ...prev, metadata }))} />
            ) : form.location_key === 'photography.gallery' ? (
              <GalleryFields metadata={form.metadata || {}} imageUrl={form.image_url} items={galleryItems} published={form.status === 'active'}
                onChange={metadata => setForm(prev => ({ ...prev, metadata }))} onImageChange={image_url => setForm(prev => ({ ...prev, image_url }))} />
            ) : form.location_key === 'course.pricing' ? (
              <CoursePricingEditor metadata={form.metadata || {}} onChange={(metadata) => setForm((prev) => ({ ...prev, metadata }))} />
            ) : form.location_key === 'course.resort-pages' ? (
              <ResortTabsEditor metadata={form.metadata || {}} onChange={(metadata) => setForm((prev) => ({ ...prev, metadata }))} />
            ) : isGuideListing ? guideMode === 'external' ? <p className="text-sm leading-6 text-gray-600 dark:text-gray-300">此文章使用既有網址，不需要重複填寫內文。文章連結請在下方設定。</p> : (
              <FormSection title="3. 正文區塊"><GuideBlocksEditor blocks={guideBlocks} onChange={setGuideBlocks} images={articleImages} /></FormSection>
            ) : (
              <FormSection title="3. 正文區塊（可圖字交錯）">
                <ContentBlocksEditor blocks={draftBlocks} onChange={setDraftBlocks} />
              </FormSection>
            )}

            {form.content_type === 'review' && <ReviewPlacementFields metadata={form.metadata || {}} onChange={metadata => setForm(prev => ({ ...prev, metadata }))} />}
            {isGuideListing && <GuideArticleFields metadata={{...form.metadata,category:form.metadata?.category ?? form.tags[0] ?? ''}} mode={guideMode} categories={articleCategories} onChange={metadata=>setForm(prev=>({...prev,metadata}))} />}
            <FormSection title={isStructuredPage || isOfferPage ? '4. 顯示順序' : '4. 連結與顯示順序'}>
              {!isStructuredPage && <div className="grid gap-4 md:grid-cols-2">
                {isGuideListing ? <div className="space-y-2">
                  <GuideImageField label="封面圖片" value={form.image_url} options={articleImages}
                    onChange={image_url => setForm(previous => ({ ...previous, image_url }))} />
                  {guideMode === 'internal' && <label className="block text-xs text-gray-700 dark:text-gray-200">封面圖說或版權
                    <input className={inputClass} value={String(form.metadata.cover_caption || '')} maxLength={2000}
                      onChange={event => setForm(previous => ({ ...previous, metadata: { ...previous.metadata, cover_caption: event.target.value } }))} />
                  </label>}
                </div> : form.location_key !== 'photography.gallery' && <TextInput label={isOfferPage ? '後台列表縮圖（官網圖片請在正文中修改）' : '封面圖片（可空白，會抓第一張正文圖片）'} value={form.image_url} placeholder="/homepage/example.jpg" onChange={(value) => setForm((prev) => ({ ...prev, image_url: value }))} />}
                {!isOfferPage && (!isGuideListing || guideMode === 'external') && <TextInput label={isGuideListing ? '既有文章網址' : '點擊後連結'} value={form.link_url} placeholder={isGuideListing ? 'https://example.com/article' : '/specialoffers/earlybird'} onChange={(value) => setForm((prev) => ({ ...prev, link_url: value }))} />}
              </div>}
              <div className="mt-4 grid gap-4 md:grid-cols-2">
                <TextInput
                  type="number"
                  label="排序"
                  value={String(form.display_order)}
                  onChange={(value) => setForm((prev) => ({ ...prev, display_order: Number(value) || 0 }))}
                />
                <label className="flex items-end gap-2 pb-2 text-sm text-gray-700 dark:text-gray-200">
                  <input
                    type="checkbox"
                    checked={form.is_pinned}
                    onChange={(event) => setForm((prev) => ({ ...prev, is_pinned: event.target.checked }))}
                    className="h-4 w-4 rounded border-gray-300 text-[#8b5cf6] focus:ring-[#8b5cf6]"
                  />
                  置頂顯示
                </label>
              </div>
            </FormSection>

            {!isPreCourseDocument && <FormSection title="5. 活動期間">
              <div className="grid gap-4 md:grid-cols-2">
                <TextInput
                  type="datetime-local"
                  label="開始時間"
                  value={toDateTimeInput(form.start_at)}
                  onChange={(value) => setForm((prev) => ({ ...prev, start_at: fromDateTimeInput(value) }))}
                />
                <TextInput
                  type="datetime-local"
                  label="結束時間"
                  value={toDateTimeInput(form.end_at)}
                  onChange={(value) => setForm((prev) => ({ ...prev, end_at: fromDateTimeInput(value) }))}
                />
              </div>
              <p className="mt-2 flex items-center gap-2 text-xs text-gray-500">
                <CalendarDays size={14} />
                不設定期間就會一直依狀態顯示；設定結束時間後，到期會自動變成已結束。
              </p>
            </FormSection>}

            <details className="rounded-lg border border-gray-200 bg-gray-50 p-4 dark:border-gray-800 dark:bg-gray-800/60">
              <summary className="cursor-pointer text-sm font-semibold text-gray-700 dark:text-gray-200">進階欄位</summary>
              <div className="mt-4 grid gap-4 md:grid-cols-2">
                <label className="block">
                  <span className="mb-1 block text-xs font-medium text-gray-500 dark:text-gray-400">內容類型</span>
                  <select
                    value={form.content_type}
                    onChange={(event) => setForm((prev) => ({ ...prev, content_type: event.target.value as SiteContentType }))}
                    className={inputClass}
                  >
                    {CONTENT_TYPES.filter((type) => !contentTypes || contentTypes.includes(type.value)).map((type) => (
                      <option key={type.value} value={type.value}>{type.label}</option>
                    ))}
                  </select>
                </label>
                <TextInput label="來源" value={form.source} placeholder="Google / Instagram / Facebook" onChange={(value) => setForm((prev) => ({ ...prev, source: value }))} />
                {!['course.areas','course.pricing','course.resorts','course.resort-pages'].includes(form.location_key) && <TextInput label="外部 ID" value={form.external_id} placeholder="貼文 ID / 評論 ID，可空白" onChange={(value) => setForm((prev) => ({ ...prev, external_id: value }))} />}
                <label className="block">
                  <span className="mb-1 block text-xs font-medium text-gray-500 dark:text-gray-400">標籤</span>
                  <input
                    value={form.tags.join(', ')}
                    onChange={(event) => setForm((prev) => ({
                      ...prev,
                      tags: event.target.value.split(',').map((tag) => tag.trim()).filter(Boolean),
                    }))}
                    className={inputClass}
                    placeholder="例如：限時活動, 早鳥優惠"
                  />
                </label>
              </div>
            </details>
          </div>

          <div className="border-t border-gray-200 bg-gray-50 p-5 dark:border-gray-800 dark:bg-gray-950 lg:col-span-5 lg:overflow-y-auto lg:border-l lg:border-t-0">
            <div className="mb-3">
              <div className="text-sm font-semibold text-gray-900 dark:text-white">{isStructuredPage && !isArticlePage ? '原版型內容檢查' : form.location_key === 'course.pricing' ? '價目草稿預覽' : '草稿預覽'}</div>
              <p className="mt-1 text-xs leading-5 text-gray-500 dark:text-gray-400">
                {isStructuredPage && !isArticlePage ? '使用既有官網版型，並非新增通用正文區塊。' : form.location_key === 'course.pricing' ? '此處預覽價目資料；官網版型請以正式頁為準，儲存後才會更新。' : '這裡照左邊目前資料即時產生；正式官網需儲存後才會更新。'}
              </p>
            </div>
            {isGuideCms && guideMode === 'internal' ? <GuideArticleDraftPreview form={form} /> : isStructuredPage ? <div className="rounded-xl border border-gray-200 bg-white p-4 text-sm leading-7 text-gray-700 dark:border-gray-700 dark:bg-gray-900 dark:text-gray-200">
              <p>{isTracking ? '公開且啟用後仍須訪客同意；本機不載入外部追蹤，實際平台收件需在部署環境驗收。' : isHomepagePresentation || isSiteFooter ? '直接修改左側有名稱的欄位，再按「儲存變更」。' : '請在左側展開區塊，或搜尋要修改的文字與方案。'}</p>
              <p>儲存後，可從外層「正式官網預覽」查看完整排版。</p>
              <p>{isPreCourseDocument ? '會員課前表單使用目前公開的文件；草稿不會替換現行文件。' : isSiteFooter ? '留空的社群不會顯示；IG自動同步仍須另外完成官方授權。' : '照片與說明各有對應欄位；實際收費不會在這裡變更。'}</p>
            </div> : <DraftContentPreview form={form} location={formLocation} blocks={draftBlocks} />}
          </div>
        </div>

        {saveError && <p role="alert" aria-live="assertive" className="max-h-28 shrink-0 overflow-y-auto border-t border-red-200 bg-red-50 px-6 py-3 text-sm text-red-700 dark:border-red-900 dark:bg-red-950/60 dark:text-red-200">{saveError}</p>}
        <div className="flex justify-end gap-3 border-t border-gray-200 px-6 py-4 dark:border-gray-800">
          {articleUploads > 0 && <p role="status" className="mr-auto self-center text-xs">圖片上傳中，完成後即可儲存。</p>}
          {cannotPublishEmptyPricing && <p role="alert" className="mr-auto self-center text-xs text-red-600 dark:text-red-400">公開前請至少新增一筆，並填完每筆人數與價格。</p>}
          <button
            type="button"
            onClick={onClose}
            disabled={isSaving}
            className="min-h-11 rounded-lg border border-gray-300 bg-white px-4 py-2 text-sm font-medium text-gray-700 hover:bg-gray-50 disabled:opacity-50 dark:border-gray-700 dark:bg-gray-800 dark:text-gray-200"
          >
            取消
          </button>
          <button
            type="submit"
            disabled={isSaving || cannotPublishEmptyPricing || articleUploads > 0}
            className="inline-flex min-h-11 items-center gap-2 rounded-lg px-4 py-2 text-sm font-medium text-white disabled:opacity-50"
            style={{ backgroundColor: PRIMARY }}
          >
            {isSaving && <Loader2 size={14} className="animate-spin" />}
            儲存變更
          </button>
        </div>
      </form>
    </div>
  )
}

function StructureDrawer({
  groups,
  activeGroupId,
  onClose,
  onSubmit,
  isSaving,
}: {
  groups: GroupInfo[]
  activeGroupId?: ContentGroup
  onClose: () => void
  onSubmit: (groups: GroupInfo[]) => void
  isSaving: boolean
}) {
  const [draftGroups, setDraftGroups] = useState<GroupInfo[]>(() => JSON.parse(JSON.stringify(groups)))
  const [selection, setSelection] = useState<
    { kind: 'group'; groupId: string } | { kind: 'location'; groupId: string; locationKey: string }
  >(() => ({ kind: 'group', groupId: activeGroupId || groups[0]?.id || '' }))
  const [openGroupIds, setOpenGroupIds] = useState<Set<string>>(() => {
    const defaultGroupId = activeGroupId || groups[0]?.id
    return new Set(defaultGroupId ? [defaultGroupId] : [])
  })

  const selectedGroupIndex = Math.max(0, draftGroups.findIndex((group) => group.id === selection.groupId))
  const selectedGroup = draftGroups[selectedGroupIndex] || draftGroups[0]
  const selectedLocationIndex = selection.kind === 'location' && selectedGroup
    ? selectedGroup.locations.findIndex((location) => location.key === selection.locationKey)
    : -1
  const selectedLocation = selectedLocationIndex >= 0 ? selectedGroup.locations[selectedLocationIndex] : null

  const selectGroup = (group: GroupInfo) => {
    setSelection({ kind: 'group', groupId: group.id })
  }

  const selectLocation = (group: GroupInfo, location: LocationInfo) => {
    setOpenGroupIds((current) => new Set([...current, group.id]))
    setSelection({ kind: 'location', groupId: group.id, locationKey: location.key })
  }

  const toggleGroup = (groupId: string) => {
    setOpenGroupIds((current) => {
      const next = new Set(current)
      if (next.has(groupId)) next.delete(groupId)
      else next.add(groupId)
      return next
    })
  }

  const expandAll = () => {
    setOpenGroupIds(new Set(draftGroups.map((group) => group.id)))
  }

  const collapseAll = () => {
    setOpenGroupIds(new Set())
  }

  const updateGroup = (groupIndex: number, patch: Partial<GroupInfo>) => {
    const oldId = draftGroups[groupIndex]?.id
    if (patch.id && oldId && patch.id !== oldId) {
      setOpenGroupIds((current) => {
        const next = new Set(current)
        if (next.delete(oldId)) next.add(patch.id as string)
        return next
      })
      setSelection((current) => current.groupId === oldId ? { ...current, groupId: patch.id as string } : current)
    }
    setDraftGroups((current) => current.map((group, index) => index === groupIndex ? { ...group, ...patch } : group))
  }

  const moveGroup = (groupIndex: number, offset: number) => {
    const nextIndex = groupIndex + offset
    if (nextIndex < 0 || nextIndex >= draftGroups.length) return
    setDraftGroups((current) => {
      const next = [...current]
      const [item] = next.splice(groupIndex, 1)
      next.splice(nextIndex, 0, item)
      return next
    })
  }

  const addGroup = () => {
    const label = `新頁面 ${draftGroups.length + 1}`
    const id = `custom-${Date.now()}`
    setOpenGroupIds((current) => new Set([...current, id]))
    setSelection({ kind: 'group', groupId: id })
    setDraftGroups((current) => ([
      ...current,
      {
        id,
        label,
        description: '',
        locations: [{
          key: `${id}.main`,
          label: '主要內容',
          hint: '',
          type: 'page',
        }],
      },
    ]))
  }

  const removeGroup = (groupIndex: number) => {
    const group = draftGroups[groupIndex]
    if (!group) return
    if (!confirm(`確定刪除頁面「${group.label}」？底下區塊設定會一起移除，但已建立的內容資料不會刪除。`)) return
    setOpenGroupIds((current) => {
      const next = new Set(current)
      next.delete(group.id)
      return next
    })
    setSelection((current) => current.groupId === group.id
      ? { kind: 'group', groupId: draftGroups[groupIndex === 0 ? 1 : 0]?.id || '' }
      : current)
    setDraftGroups((current) => current.filter((_, index) => index !== groupIndex))
  }

  const updateLocation = (groupIndex: number, locationIndex: number, patch: Partial<LocationInfo>) => {
    const oldKey = draftGroups[groupIndex]?.locations[locationIndex]?.key
    if (patch.key && oldKey && patch.key !== oldKey) {
      setSelection((current) => current.kind === 'location' && current.locationKey === oldKey
        ? { ...current, locationKey: patch.key as string }
        : current)
    }
    setDraftGroups((current) => current.map((group, index) => {
      if (index !== groupIndex) return group
      return {
        ...group,
        locations: group.locations.map((location, innerIndex) => innerIndex === locationIndex ? { ...location, ...patch } : location),
      }
    }))
  }

  const moveLocation = (groupIndex: number, locationIndex: number, offset: number) => {
    setDraftGroups((current) => current.map((group, index) => {
      if (index !== groupIndex) return group
      const nextIndex = locationIndex + offset
      if (nextIndex < 0 || nextIndex >= group.locations.length) return group
      const nextLocations = [...group.locations]
      const [item] = nextLocations.splice(locationIndex, 1)
      nextLocations.splice(nextIndex, 0, item)
      return { ...group, locations: nextLocations }
    }))
  }

  const addLocation = (groupIndex: number) => {
    const group = draftGroups[groupIndex]
    if (!group) return
    const locationLabel = `新區塊 ${group.locations.length + 1}`
    const locationKey = `${group.id}.${createSlug(locationLabel, `section-${group.locations.length + 1}`)}`
    setOpenGroupIds((current) => new Set([...current, group.id]))
    setSelection({ kind: 'location', groupId: group.id, locationKey })
    setDraftGroups((current) => current.map((group, index) => {
      if (index !== groupIndex) return group
      return {
        ...group,
        locations: [
          ...group.locations,
          {
            key: locationKey,
            label: locationLabel,
            hint: '',
            type: 'page',
          },
        ],
      }
    }))
  }

  const removeLocation = (groupIndex: number, locationIndex: number) => {
    const location = draftGroups[groupIndex]?.locations[locationIndex]
    if (!location) return
    if (!confirm(`確定移除區塊「${location.label}」？已建立的內容資料不會刪除，只是不再出現在這個選單。`)) return
    setSelection((current) => current.kind === 'location' && current.locationKey === location.key
      ? { kind: 'group', groupId: draftGroups[groupIndex]?.id || '' }
      : current)
    setDraftGroups((current) => current.map((group, index) => {
      if (index !== groupIndex) return group
      const nextLocations = group.locations.filter((_, innerIndex) => innerIndex !== locationIndex)
      return {
        ...group,
        locations: nextLocations.length ? nextLocations : [{
          key: `${group.id}.main`,
          label: '主要內容',
          hint: '',
          type: 'page',
        }],
      }
    }))
  }

  const resetDefaults = () => {
    if (!confirm('確定恢復預設頁面與區塊？目前自訂選單會被取代，但內容資料不會刪除。')) return
    const defaults = JSON.parse(JSON.stringify(DEFAULT_GROUPS)) as GroupInfo[]
    setDraftGroups(defaults)
    setOpenGroupIds(new Set(defaults[0]?.id ? [defaults[0].id] : []))
    setSelection({ kind: 'group', groupId: defaults[0]?.id || '' })
  }

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault()
    const normalizedGroups = normalizeCmsStructureGroups({ groups: draftGroups })
    const groupIds = normalizedGroups.map((group) => group.id)
    const locationKeys = normalizedGroups.flatMap((group) => group.locations.map((location) => location.key))
    if (new Set(groupIds).size !== groupIds.length) {
      alert('頁面識別碼不能重複，請調整後再儲存。')
      return
    }
    if (new Set(locationKeys).size !== locationKeys.length) {
      alert('區塊識別碼不能重複，請調整後再儲存。')
      return
    }
    onSubmit(normalizedGroups)
  }

  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-black/50">
      <form onSubmit={handleSubmit} className="flex h-full w-full max-w-5xl flex-col bg-white shadow-xl dark:bg-gray-900">
        <div className="flex items-center justify-between border-b border-gray-200 px-6 py-4 dark:border-gray-800">
          <div>
            <h2 className="text-lg font-bold text-gray-900 dark:text-white">管理頁面與區塊</h2>
            <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">這裡控制左側「選擇官網頁面 / 頁面區塊」的顯示、順序與分類。</p>
          </div>
          <button type="button" onClick={onClose} className="rounded-lg p-2 text-gray-500 hover:bg-gray-100 dark:hover:bg-gray-800">
            <X size={18} />
          </button>
        </div>

        <div className="min-h-0 flex-1 overflow-y-auto p-6">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap gap-2">
              <button type="button" onClick={addGroup} className="inline-flex items-center gap-2 rounded-lg px-3 py-2 text-sm font-semibold text-white" style={{ backgroundColor: PRIMARY }}>
                <Plus size={15} />新增頁面
              </button>
              <button type="button" onClick={resetDefaults} className="rounded-lg border border-gray-300 px-3 py-2 text-sm font-semibold text-gray-700 hover:bg-gray-50 dark:border-gray-700 dark:text-gray-200 dark:hover:bg-gray-800">
                恢復預設
              </button>
            </div>
            <div className="flex flex-wrap gap-2">
              <button type="button" onClick={expandAll} className="rounded-lg border border-gray-300 px-3 py-2 text-sm font-semibold text-gray-700 hover:bg-gray-50 dark:border-gray-700 dark:text-gray-200 dark:hover:bg-gray-800">
                全部展開
              </button>
              <button type="button" onClick={collapseAll} className="rounded-lg border border-gray-300 px-3 py-2 text-sm font-semibold text-gray-700 hover:bg-gray-50 dark:border-gray-700 dark:text-gray-200 dark:hover:bg-gray-800">
                全部收起
              </button>
            </div>
          </div>

          <div className="mt-4 grid min-h-[520px] gap-4 lg:grid-cols-[360px_minmax(0,1fr)]">
            <section className="rounded-xl border border-gray-200 bg-white dark:border-gray-800 dark:bg-gray-900">
              <div className="border-b border-gray-200 px-4 py-3 dark:border-gray-800">
                <div className="text-sm font-bold text-gray-900 dark:text-white">頁面架構</div>
                <div className="mt-1 text-xs text-gray-500 dark:text-gray-400">左邊只調整順序與選取項目，右邊編輯細節。</div>
              </div>
              <div className="max-h-[640px] space-y-2 overflow-y-auto p-3">
                {draftGroups.map((group, groupIndex) => {
                  const groupOpen = openGroupIds.has(group.id)
                  const groupSelected = selection.kind === 'group' && selection.groupId === group.id
                  return (
                    <div key={`${group.id}-${groupIndex}`} className="rounded-lg border border-gray-200 bg-gray-50 dark:border-gray-800 dark:bg-gray-800/70">
                      <div className="flex items-center gap-1 p-2">
                        <button
                          type="button"
                          onClick={() => toggleGroup(group.id)}
                          className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md text-gray-500 hover:bg-white dark:text-gray-300 dark:hover:bg-gray-900"
                          aria-label={groupOpen ? '收起頁面' : '展開頁面'}
                        >
                          {groupOpen ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
                        </button>
                        <button
                          type="button"
                          onClick={() => selectGroup(group)}
                          className={`min-w-0 flex-1 rounded-md px-2 py-2 text-left ${groupSelected ? 'bg-[#8b5cf6]/15 text-[#8b5cf6]' : 'text-gray-800 hover:bg-white dark:text-gray-100 dark:hover:bg-gray-900'}`}
                        >
                          <span className="block truncate text-sm font-bold">{groupIndex + 1}. {group.label}</span>
                          <span className="mt-0.5 block truncate text-xs opacity-75">{group.locations.length} 個區塊</span>
                        </button>
                      </div>
                      <div className="flex gap-1 px-3 pb-2">
                        <button type="button" onClick={() => moveGroup(groupIndex, -1)} disabled={groupIndex === 0} className="rounded-md border border-gray-300 px-2 py-1 text-xs text-gray-600 disabled:opacity-40 dark:border-gray-700 dark:text-gray-300">上移</button>
                        <button type="button" onClick={() => moveGroup(groupIndex, 1)} disabled={groupIndex === draftGroups.length - 1} className="rounded-md border border-gray-300 px-2 py-1 text-xs text-gray-600 disabled:opacity-40 dark:border-gray-700 dark:text-gray-300">下移</button>
                        <button type="button" onClick={() => addLocation(groupIndex)} className="rounded-md border border-gray-300 px-2 py-1 text-xs text-gray-600 dark:border-gray-700 dark:text-gray-300">新增區塊</button>
                        <button type="button" onClick={() => removeGroup(groupIndex)} className="ml-auto rounded-md border border-red-200 px-2 py-1 text-xs font-semibold text-red-600 hover:bg-red-50 dark:border-red-900/70 dark:hover:bg-red-950/40">刪除</button>
                      </div>
                      {groupOpen && (
                        <div className="space-y-1 border-t border-gray-200 p-2 dark:border-gray-800">
                          {group.locations.map((location, locationIndex) => {
                            const locationSelected = selection.kind === 'location' && selection.locationKey === location.key
                            return (
                              <div key={`${location.key}-${locationIndex}`} className="flex items-center gap-1">
                                <button
                                  type="button"
                                  onClick={() => selectLocation(group, location)}
                                  className={`min-w-0 flex-1 rounded-md px-3 py-2 text-left ${locationSelected ? 'bg-[#8b5cf6]/15 text-[#8b5cf6]' : 'text-gray-700 hover:bg-white dark:text-gray-200 dark:hover:bg-gray-900'}`}
                                >
                                  <span className="block truncate text-xs font-bold">{locationIndex + 1}. {location.label}</span>
                                  <span className="mt-0.5 block truncate text-[11px] opacity-70">{getTypeLabel(location.type)}</span>
                                </button>
                                <button type="button" onClick={() => moveLocation(groupIndex, locationIndex, -1)} disabled={locationIndex === 0} className="rounded-md px-2 py-1 text-xs text-gray-500 hover:bg-white disabled:opacity-30 dark:text-gray-300 dark:hover:bg-gray-900">↑</button>
                                <button type="button" onClick={() => moveLocation(groupIndex, locationIndex, 1)} disabled={locationIndex === group.locations.length - 1} className="rounded-md px-2 py-1 text-xs text-gray-500 hover:bg-white disabled:opacity-30 dark:text-gray-300 dark:hover:bg-gray-900">↓</button>
                                <button type="button" onClick={() => removeLocation(groupIndex, locationIndex)} className="rounded-md px-2 py-1 text-xs font-semibold text-red-600 hover:bg-red-50 dark:hover:bg-red-950/40">刪</button>
                              </div>
                            )
                          })}
                        </div>
                      )}
                    </div>
                  )
                })}
              </div>
            </section>

            <section className="rounded-xl border border-gray-200 bg-white dark:border-gray-800 dark:bg-gray-900">
              <div className="border-b border-gray-200 px-5 py-4 dark:border-gray-800">
                <div className="text-xs font-semibold uppercase tracking-[0.22em] text-gray-400">
                  {selection.kind === 'location' ? 'SECTION' : 'PAGE'}
                </div>
                <h3 className="mt-1 text-lg font-bold text-gray-900 dark:text-white">
                  {selection.kind === 'location' && selectedLocation ? selectedLocation.label : selectedGroup?.label || '尚未選擇'}
                </h3>
                <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">
                  {selection.kind === 'location'
                    ? '這裡設定這個區塊在 CMS 裡的名稱、類型與提示。'
                    : '這裡設定官網導覽大分類，底下區塊會顯示在左側選單。'}
                </p>
              </div>

              <div className="space-y-5 p-5">
                {selectedGroup && selection.kind === 'group' && (
                  <>
                    <div className="grid gap-4 md:grid-cols-2">
                      <TextInput label="頁面名稱" value={selectedGroup.label} onChange={(value) => updateGroup(selectedGroupIndex, { label: value })} />
                      <TextInput label="識別碼" value={selectedGroup.id} onChange={(value) => updateGroup(selectedGroupIndex, { id: createSlug(value, selectedGroup.id) })} />
                    </div>
                    <TextInput label="說明" value={selectedGroup.description} onChange={(value) => updateGroup(selectedGroupIndex, { description: value })} />
                    <div className="rounded-lg border border-gray-200 bg-gray-50 p-4 text-xs leading-relaxed text-gray-600 dark:border-gray-800 dark:bg-gray-800/60 dark:text-gray-300">
                      這個頁面底下目前有 <span className="font-bold text-gray-900 dark:text-white">{selectedGroup.locations.length}</span> 個區塊。要修改區塊細節，請從左邊點選區塊名稱。
                    </div>
                  </>
                )}

                {selectedGroup && selectedLocation && selection.kind === 'location' && (
                  <>
                    <div className="grid gap-4 md:grid-cols-[minmax(0,1fr)_180px]">
                      <TextInput label="區塊名稱" value={selectedLocation.label} onChange={(value) => updateLocation(selectedGroupIndex, selectedLocationIndex, { label: value })} />
                      <label className="block">
                        <span className="mb-1 block text-xs font-medium text-gray-500 dark:text-gray-400">類型</span>
                        <select value={selectedLocation.type} onChange={(event) => updateLocation(selectedGroupIndex, selectedLocationIndex, { type: event.target.value as SiteContentType })} className={inputClass}>
                          {CONTENT_TYPES.map((type) => (
                            <option key={type.value} value={type.value}>{type.label}</option>
                          ))}
                        </select>
                      </label>
                    </div>
                    <TextInput label="區塊識別碼" value={selectedLocation.key} onChange={(value) => updateLocation(selectedGroupIndex, selectedLocationIndex, { key: value.trim() })} />
                    <TextInput label="提示說明" value={selectedLocation.hint} onChange={(value) => updateLocation(selectedGroupIndex, selectedLocationIndex, { hint: value })} />
                    <div className="rounded-lg border border-gray-200 bg-gray-50 p-4 text-xs leading-relaxed text-gray-600 dark:border-gray-800 dark:bg-gray-800/60 dark:text-gray-300">
                      區塊識別碼會影響前台讀哪一份資料。一般只改「區塊名稱」和「提示說明」即可，識別碼確定要換再修改。
                    </div>
                  </>
                )}
              </div>
            </section>
          </div>
        </div>

        <div className="flex justify-end gap-3 border-t border-gray-200 px-6 py-4 dark:border-gray-800">
          <button type="button" onClick={onClose} disabled={isSaving} className="rounded-lg border border-gray-300 bg-white px-4 py-2 text-sm font-medium text-gray-700 hover:bg-gray-50 disabled:opacity-50 dark:border-gray-700 dark:bg-gray-800 dark:text-gray-200">
            取消
          </button>
          <button type="submit" disabled={isSaving} className="inline-flex items-center gap-2 rounded-lg px-4 py-2 text-sm font-medium text-white disabled:opacity-50" style={{ backgroundColor: PRIMARY }}>
            {isSaving && <Loader2 size={14} className="animate-spin" />}
            儲存頁面設定
          </button>
        </div>
      </form>
    </div>
  )
}

function ContentBlocksEditor({
  blocks,
  onChange,
}: {
  blocks: CmsContentBlock[]
  onChange: (blocks: CmsContentBlock[]) => void
}) {
  const [search, setSearch] = useState('')
  const [matchedIds, setMatchedIds] = useState<string[] | null>(null)
  const visibleBlocks = blocks.map((block, index) => ({ block, index }))
    .filter(({ block }) => !search.trim() || matchedIds?.includes(block.id))
  const addBlock = (type: CmsContentBlock['type']) => {
    setSearch('')
    setMatchedIds(null)
    const nextBlock: CmsContentBlock =
      type === 'heading'
        ? { id: createBlockId(), type: 'heading', text: '新的小標題', level: 2 }
        : type === 'image'
        ? { id: createBlockId(), type: 'image', src: '', alt: '' }
        : type === 'list'
        ? { id: createBlockId(), type: 'list', items: ['第一點'], ordered: false }
        : { id: createBlockId(), type: 'paragraph', text: '' }
    onChange([...blocks, nextBlock])
  }

  const updateBlock = (id: string, patch: Partial<CmsContentBlock>) => {
    onChange(blocks.map((block) => (block.id === id ? ({ ...block, ...patch } as CmsContentBlock) : block)))
  }

  const removeBlock = (id: string) => {
    onChange(blocks.filter((block) => block.id !== id))
  }

  const moveBlock = (index: number, offset: number) => {
    const nextIndex = index + offset
    if (nextIndex < 0 || nextIndex >= blocks.length) return
    const next = [...blocks]
    const [item] = next.splice(index, 1)
    next.splice(nextIndex, 0, item)
    onChange(next)
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap gap-2">
        <button type="button" onClick={() => addBlock('heading')} className="min-h-11 rounded-lg border border-gray-300 px-3 py-2 text-xs font-semibold text-gray-700 hover:bg-gray-50 dark:border-gray-700 dark:text-gray-200 dark:hover:bg-gray-800">
          + 小標題
        </button>
        <button type="button" onClick={() => addBlock('paragraph')} className="min-h-11 rounded-lg border border-gray-300 px-3 py-2 text-xs font-semibold text-gray-700 hover:bg-gray-50 dark:border-gray-700 dark:text-gray-200 dark:hover:bg-gray-800">
          + 文字
        </button>
        <button type="button" onClick={() => addBlock('image')} className="min-h-11 rounded-lg border border-gray-300 px-3 py-2 text-xs font-semibold text-gray-700 hover:bg-gray-50 dark:border-gray-700 dark:text-gray-200 dark:hover:bg-gray-800">
          + 圖片
        </button>
        <button type="button" onClick={() => addBlock('list')} className="min-h-11 rounded-lg border border-gray-300 px-3 py-2 text-xs font-semibold text-gray-700 hover:bg-gray-50 dark:border-gray-700 dark:text-gray-200 dark:hover:bg-gray-800">
          + 條列
        </button>
      </div>

      {(blocks.length > 10 || search) && <label className="block text-sm text-gray-700 dark:text-gray-200">搜尋原頁內容（{visibleBlocks.length}/{blocks.length} 區塊）
        <input type="search" value={search} className={inputClass} placeholder="輸入要修改的文字、圖片說明或網址" onChange={event => {
          const query = event.target.value.trim().toLowerCase()
          setSearch(event.target.value)
          setMatchedIds(blocks.filter(block => JSON.stringify(block).toLowerCase().includes(query)).map(block => block.id))
        }} />
      </label>}
      {search && !visibleBlocks.length && <p className="text-sm text-gray-500 dark:text-gray-400">找不到符合的區塊。<button type="button" onClick={() => setSearch('')} className="ml-2 min-h-11 underline">清除搜尋</button></p>}
      {blocks.length === 0 ? (
        <div className="rounded-lg border border-dashed border-gray-300 bg-gray-50 p-6 text-center text-sm text-gray-500 dark:border-gray-700 dark:bg-gray-800/60 dark:text-gray-400">
          還沒有正文區塊。先加一段文字或圖片，右邊會立即看到草稿排版。
        </div>
      ) : (
        <div className="space-y-3">
          {visibleBlocks.map(({ block, index }) => (
            <div key={block.id} className="rounded-xl border border-gray-200 bg-gray-50 p-4 dark:border-gray-800 dark:bg-gray-800/60">
              <div className="mb-3 flex items-center justify-between gap-3">
                <div className="text-xs font-bold text-gray-700 dark:text-gray-200">
                  {index + 1}. {block.type === 'heading' ? '小標題' : block.type === 'paragraph' ? '文字段落' : block.type === 'image' ? '圖片' : '條列清單'}
                </div>
                <div className="flex gap-1">
                  <button type="button" onClick={() => moveBlock(index, -1)} disabled={index === 0} className="min-h-11 min-w-11 rounded-md border border-gray-300 px-2 py-1 text-xs text-gray-600 disabled:opacity-40 dark:border-gray-700 dark:text-gray-300">
                    上移
                  </button>
                  <button type="button" onClick={() => moveBlock(index, 1)} disabled={index === blocks.length - 1} className="min-h-11 min-w-11 rounded-md border border-gray-300 px-2 py-1 text-xs text-gray-600 disabled:opacity-40 dark:border-gray-700 dark:text-gray-300">
                    下移
                  </button>
                  <button type="button" onClick={() => removeBlock(block.id)} className="min-h-11 min-w-11 rounded-md border border-red-200 px-2 py-1 text-xs font-semibold text-red-600 hover:bg-red-50 dark:border-red-900/70 dark:hover:bg-red-950/40">
                    刪除
                  </button>
                </div>
              </div>

              {block.type === 'heading' && (
                <div className="grid gap-3 md:grid-cols-[120px_minmax(0,1fr)]">
                  <label className="block">
                    <span className="mb-1 block text-xs font-medium text-gray-500 dark:text-gray-400">層級</span>
                    <select value={block.level} onChange={(event) => updateBlock(block.id, { level: Number(event.target.value) as 1 | 2 | 3 | 4 })} className={inputClass}>
                      <option value={1}>主標題（原稿）</option>
                      <option value={2}>大標</option>
                      <option value={3}>小標</option>
                      <option value={4}>次小標（原稿）</option>
                    </select>
                  </label>
                  <TextInput label="標題文字" value={block.text} onChange={(value) => updateBlock(block.id, { text: value })} />
                </div>
              )}

              {block.type === 'paragraph' && (
                <label className="block">
                  <span className="mb-1 block text-xs font-medium text-gray-500 dark:text-gray-400">文字內容</span>
                  <textarea value={block.text} onChange={(event) => updateBlock(block.id, { text: event.target.value })} className={`${inputClass} min-h-[110px]`} placeholder="輸入這一段文字" />
                </label>
              )}

              {block.type === 'image' && (
                <div className="grid gap-3 md:grid-cols-2">
                  <TextInput label="圖片路徑" value={block.src} placeholder="/homepage/example.jpg" onChange={(value) => updateBlock(block.id, { src: value })} />
                  <TextInput label="圖片說明（可空白）" value={block.alt} placeholder="圖片替代文字" onChange={(value) => updateBlock(block.id, { alt: value })} />
                </div>
              )}

              {block.type === 'list' && (
                <div className="space-y-3">
                  <label className="inline-flex items-center gap-2 text-sm text-gray-700 dark:text-gray-200">
                    <input type="checkbox" checked={block.ordered} onChange={(event) => updateBlock(block.id, { ordered: event.target.checked })} className="h-4 w-4 rounded border-gray-300 text-[#8b5cf6] focus:ring-[#8b5cf6]" />
                    使用數字清單
                  </label>
                  <label className="block">
                    <span className="mb-1 block text-xs font-medium text-gray-500 dark:text-gray-400">每行一點</span>
                    <textarea
                      value={block.items.join('\n')}
                      onChange={(event) => updateBlock(block.id, { items: event.target.value.split('\n') })}
                      className={`${inputClass} min-h-[100px]`}
                      placeholder={'第一點\n第二點\n第三點'}
                    />
                  </label>
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

function ResortTabsEditor({ metadata, onChange }: { metadata: Record<string, unknown>; onChange: (metadata: Record<string, unknown>) => void }) {
  const resort = isRecord(metadata.resort) ? metadata.resort : {}
  const tabs = Array.isArray(resort.tabs) ? resort.tabs.filter(isRecord) : []
  const tabOptions = [
    { slug: 'ski-slope', title: '雪道介紹' },
    { slug: 'rental', title: '租借雪具' },
    { slug: 'lift', title: '雪票' },
    { slug: 'accommodation', title: '住宿' },
    { slug: 'access', title: '交通' },
    { slug: 'nursery', title: '雪場托兒' },
  ]
  const availableTabs = tabOptions.filter((option) => !tabs.some((tab) => tab.slug === option.slug))
  const [newTabSlug, setNewTabSlug] = useState('ski-slope')
  const [activeIndex, setActiveIndex] = useState(0)
  const selectedIndex = Math.min(activeIndex, Math.max(tabs.length - 1, 0))
  const selectedTab = tabs[selectedIndex]
  const updateTab = (index: number, changes: Record<string, unknown>) => {
    onChange({
      ...metadata,
      resort: {
        ...resort,
        tabs: tabs.map((tab, tabIndex) => tabIndex === index ? { ...tab, ...changes } : tab),
      },
    })
  }
  const addTab = () => {
    const option = availableTabs.find((candidate) => candidate.slug === newTabSlug) || availableTabs[0]
    if (!option) return
    onChange({ ...metadata, resort: { ...resort, tabs: [...tabs, { ...option, html: '', presentation: 'cms' }] } })
    setActiveIndex(tabs.length)
  }

  return (
    <FormSection title="3. 雪場介紹分頁">
      <p className="mb-4 text-sm leading-6 text-gray-600 dark:text-gray-300">
        先選分頁，再直接點內容中的文字或表格格子修改。圖片與原有版面會保留；按「儲存變更」後，官網才會更新。
      </p>
      {tabs.length ? (
        <>
          <div className="flex flex-wrap gap-2" role="tablist" aria-label="雪場介紹分頁">
            {tabs.map((tab, index) => (
              <button
                key={String(tab.slug || index)}
                type="button"
                role="tab"
                aria-selected={index === selectedIndex}
                onClick={() => setActiveIndex(index)}
                className={`rounded-lg border px-3 py-2 text-sm font-medium ${index === selectedIndex ? 'border-[#8b5cf6] bg-[#8b5cf6]/10 text-[#6d28d9] dark:text-[#c4b5fd]' : 'border-gray-200 text-gray-600 dark:border-gray-700 dark:text-gray-300'}`}
              >
                {String(tab.title || tab.slug || `分頁 ${index + 1}`)}
              </button>
            ))}
          </div>
          {selectedTab && (
            <div key={String(selectedTab.slug || selectedIndex)} className="mt-4 space-y-3" role="tabpanel">
              <TextInput label="分頁名稱" value={String(selectedTab.title || '')} onChange={(value) => updateTab(selectedIndex, { title: value })} />
              <div>
                <div className="mb-2 text-xs font-medium text-gray-700 dark:text-gray-200">官網顯示內容（可直接編輯）</div>
                <p className="mb-2 text-xs text-gray-500 dark:text-gray-400">手機看表格時，可在框內左右滑動。</p>
                <ResortHtmlEditor
                  key={String(selectedTab.slug || selectedIndex)}
                  label={`${String(selectedTab.title || '雪場')}內容`}
                  html={String(selectedTab.html || '')}
                  onChange={(html) => updateTab(selectedIndex, { html })}
                />
                <p className="mt-2 text-xs text-gray-500 dark:text-gray-400">這裡適合更新日期、票價、營業資訊等文字；複雜圖片與表格排版請交由網站管理員處理。</p>
              </div>
            </div>
          )}
        </>
      ) : (
        <div className="rounded-lg border border-amber-200 bg-amber-50 p-4 text-sm text-amber-900 dark:border-amber-900 dark:bg-amber-950/30 dark:text-amber-200">
          此雪場尚無介紹分頁。請在下方選擇分頁並新增。
        </div>
      )}
      {availableTabs.length > 0 && (
        <div className="mt-4 flex flex-wrap items-end gap-2">
          <label className="min-w-44 flex-1 text-xs font-medium text-gray-700 dark:text-gray-200">
            新增分頁
            <select value={availableTabs.some((option) => option.slug === newTabSlug) ? newTabSlug : availableTabs[0].slug} onChange={(event) => setNewTabSlug(event.target.value)} className={`mt-1 ${inputClass}`}>
              {availableTabs.map((option) => <option key={option.slug} value={option.slug}>{option.title}</option>)}
            </select>
          </label>
          <button type="button" onClick={addTab} className="inline-flex items-center gap-1 rounded-lg border border-[#8b5cf6] px-3 py-2 text-sm font-semibold text-[#7c3aed] dark:text-[#c4b5fd]">
            <Plus size={14} />新增分頁
          </button>
        </div>
      )}
    </FormSection>
  )
}

function resortHtmlForDisplay(html: string) {
  return prepareGuideArticleHtml(html, { legacyToc: true, sandboxVideo: true }).html
}

function ResortHtmlEditor({ label, html, onChange }: { label: string; html: string; onChange: (html: string) => void }) {
  const editorRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    // Keep the source form value until an actual edit fires the input event.
    if (editorRef.current) editorRef.current.innerHTML = resortHtmlForDisplay(html)
  }, [])

  return (
    <div
      ref={editorRef}
      role="textbox"
      aria-label={label}
      aria-multiline="true"
      contentEditable
      suppressContentEditableWarning
      onInput={(event) => onChange(event.currentTarget.innerHTML)}
      onPaste={(event) => {
        event.preventDefault()
        document.execCommand('insertText', false, event.clipboardData.getData('text/plain'))
      }}
      className="min-h-44 max-h-[520px] overflow-auto rounded-lg border border-gray-200 bg-white p-4 text-sm leading-7 text-gray-800 outline-none focus:border-[#8b5cf6] focus:ring-2 focus:ring-[#8b5cf6]/15 dark:border-gray-700 dark:bg-gray-900 dark:text-gray-100 [&_img]:max-w-full [&_table]:min-w-[520px] [&_table]:border-collapse [&_td]:border [&_td]:border-gray-300 [&_td]:p-2 [&_th]:border [&_th]:border-gray-300 [&_th]:p-2"
    />
  )
}

function DraftContentPreview({
  form,
  location,
  blocks,
}: {
  form: SiteContentWriteData
  location: LocationInfo
  blocks: CmsContentBlock[]
}) {
  const previewUrl = buildOfficialPreviewUrl(location.key, location.key === 'course.resort-pages' ? String(form.metadata?.slug || form.external_id || '') : form.external_id)
  const pricing = isRecord(form.metadata?.pricing) ? form.metadata.pricing : {}
  const plans = isRecord(pricing.plans) ? pricing.plans : {}
  const resort = isRecord(form.metadata?.resort) ? form.metadata.resort : {}
  const resortTabs = Array.isArray(resort.tabs) ? resort.tabs.filter(isRecord) : []
  const showHalfDay = Array.isArray(pricing.columns) ? pricing.columns.includes('half') : true
  const visibleBlocks = blocks.filter((block) => {
    if (block.type === 'heading' || block.type === 'paragraph') return block.text.trim()
    if (block.type === 'image') return block.src.trim()
    if (block.type === 'list') return block.items.some((item) => item.trim())
    return false
  })

  return (
    <div className="overflow-hidden rounded-2xl border border-gray-200 bg-white shadow-sm dark:border-gray-800 dark:bg-[#0f1724]">
      <div className="flex items-center justify-between gap-3 border-b border-gray-200 bg-gray-50 px-4 py-3 dark:border-gray-800 dark:bg-gray-900">
        <div className="min-w-0">
          <div className="truncate text-sm font-bold text-gray-900 dark:text-white">左側草稿排版</div>
          <div className="mt-1 truncate text-xs text-gray-500 dark:text-gray-400">{location.label}</div>
        </div>
        <a href={previewUrl} target="_blank" rel="noreferrer" className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-gray-300 px-3 py-1.5 text-xs font-semibold text-gray-700 hover:bg-white dark:border-gray-700 dark:text-gray-200 dark:hover:bg-gray-800">
          <ExternalLink size={13} />正式頁
        </a>
      </div>

      <div className="max-h-[680px] overflow-y-auto bg-[#f7f8fa]">
        <div className="border-b border-[#e2e8f0] bg-white px-5 py-4">
          <div className="text-xs font-bold tracking-[0.24em] text-[#2b5f8f]">SNOWLAND</div>
        </div>
        <article className="px-5 py-10">
          <div className="mx-auto max-w-2xl">
            <div className="text-center">
              {form.location_key === 'course.pricing' ? (
                <h1 className="text-xl font-semibold text-[#1f2937]">官網展示價目</h1>
              ) : (
                <>
                  <p className="text-xs font-semibold uppercase tracking-[0.28em] text-[#94a3b8]">{form.subtitle || 'SnowLand'}</p>
                  <h1 className="mt-4 text-2xl font-semibold tracking-wide text-[#1f2937]">{form.title || '未命名內容'}</h1>
                  {form.summary && <p className="mt-5 text-sm leading-7 text-[#64748b]">{form.summary}</p>}
                </>
              )}
            </div>

            {form.location_key === 'course.pricing' ? (
              <div className="mt-8 space-y-5">
                <p className="text-center text-sm font-semibold text-[#2b5f8f]">{String(pricing.season_label || '課程價格')}</p>
                {(['discount', 'regular'] as const).map((key) => {
                  const plan = isRecord(plans[key]) ? plans[key] : {}
                  const rows = Array.isArray(plan.rows) ? plan.rows.filter(isRecord) : []
                  return (
                    <div key={key} className="rounded-lg border border-[#e2e8f0] bg-white p-4">
                      <h2 className="font-semibold text-[#1f2937]">{String(plan.label || (key === 'discount' ? '優惠時段' : '一般時段'))}</h2>
                      {Boolean(plan.period) && <p className="mt-1 text-xs text-[#64748b]">{String(plan.period)}</p>}
                      {rows.length ? rows.map((row, index) => (
                        <div key={index} className="mt-3 flex flex-wrap justify-between gap-2 border-t border-[#e2e8f0] pt-3 text-sm text-[#334155]">
                          <span>{String(row.label || '未填人數')}</span>
                          <span>全天 {String(pricing.currency || 'NT$')}{String(row.full ?? '—')}{showHalfDay ? ` ／ 半天 ${String(pricing.currency || 'NT$')}${String(row.half ?? '—')}` : ''}</span>
                        </div>
                      )) : <p className="mt-3 text-sm text-[#64748b]">尚未新增人數價格</p>}
                    </div>
                  )
                })}
              </div>
            ) : form.location_key === 'course.resort-pages' ? (
              <div className="mt-8 space-y-5">
                {resortTabs.length ? resortTabs.map((tab, index) => (
                  <section key={String(tab.slug || index)} className="rounded-lg border border-[#e2e8f0] bg-white p-4">
                    <h2 className="mb-3 text-base font-semibold text-[#1f2937]">{String(tab.title || tab.slug || '未命名分頁')}</h2>
                    {tab.html ? <div className="max-h-72 overflow-auto text-sm leading-7 text-[#475569] [&_img]:max-w-full [&_table]:min-w-[520px] [&_table]:border-collapse [&_td]:border [&_td]:border-[#e2e8f0] [&_td]:p-2 [&_th]:border [&_th]:border-[#e2e8f0] [&_th]:p-2" dangerouslySetInnerHTML={{ __html: resortHtmlForDisplay(String(tab.html)) }} /> : <p className="text-sm text-[#64748b]">尚未填寫內容</p>}
                  </section>
                )) : <p className="rounded-lg border border-dashed border-[#cbd5e1] bg-white p-6 text-center text-sm text-[#64748b]">尚未新增雪場分頁</p>}
              </div>
            ) : visibleBlocks.length === 0 ? (
              <div className="mt-10 rounded-lg border border-dashed border-[#cbd5e1] bg-white p-8 text-center text-sm text-[#64748b]">
                左邊新增正文區塊後，這裡會照順序預覽。
              </div>
            ) : (
              <div className="mt-10 space-y-6">
                {visibleBlocks.map((block, index) => (
                  <DraftBlock key={block.id} block={block} index={index} />
                ))}
              </div>
            )}
          </div>
        </article>
      </div>
    </div>
  )
}

function DraftBlock({ block, index }: { block: CmsContentBlock; index: number }) {
  if (block.type === 'heading') {
    const HeadingTag = `h${block.level}` as 'h1' | 'h2' | 'h3' | 'h4'
    const size = {1:'text-2xl',2:'text-xl',3:'text-lg',4:'text-base'}[block.level]
    return <HeadingTag className={`${size} font-semibold text-[#1f2937]`}>{block.text}</HeadingTag>
  }
  if (block.type === 'paragraph') {
    return <p className="whitespace-pre-line text-sm leading-7 text-[#475569]">{block.text}</p>
  }
  if (block.type === 'image') {
    let safe = block.src.startsWith('/') && !block.src.startsWith('//')
    try { const url = new URL(block.src); safe = ['http:', 'https:'].includes(url.protocol) && Boolean(url.hostname) } catch { /* Relative paths are checked above. */ }
    if (!safe || /[\\\u0000-\u001f]/.test(block.src)) return <p role="alert" className="rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700">圖片網址格式不正確，請使用完整http/https網址或站內路徑。</p>
    return (
      <figure className="overflow-hidden rounded-sm bg-[#e2e8f0]">
        <img src={block.src} alt={block.alt || `內容圖片 ${index + 1}`} className="h-auto w-full" />
        {block.alt && <figcaption className="bg-white px-3 py-2 text-xs text-[#64748b]">{block.alt}</figcaption>}
      </figure>
    )
  }
  if (block.type === 'list') {
    const ListTag = block.ordered ? 'ol' : 'ul'
    return (
      <ListTag className={`${block.ordered ? 'list-decimal' : 'list-disc'} space-y-2 pl-5 text-sm leading-7 text-[#475569]`}>
        {block.items.filter((item) => item.trim()).map((item, itemIndex) => (
          <li key={`${block.id}-${itemIndex}`}>{item}</li>
        ))}
      </ListTag>
    )
  }
  return null
}

function FormSection({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="rounded-lg border border-gray-200 bg-white p-4 dark:border-gray-800 dark:bg-gray-900">
      <h3 className="mb-4 text-sm font-semibold text-gray-900 dark:text-white">{title}</h3>
      {children}
    </section>
  )
}

function TextInput({
  label,
  value,
  onChange,
  type = 'text',
  min,
  placeholder = '',
}: {
  label: string
  value: string
  onChange: (value: string) => void
  type?: string
  min?: number
  placeholder?: string
}) {
  return (
    <label className="block">
      <span className="mb-1 block text-xs font-medium text-gray-500 dark:text-gray-400">{label}</span>
      <input
        type={type}
        min={min}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        placeholder={placeholder}
        className={inputClass}
      />
    </label>
  )
}
