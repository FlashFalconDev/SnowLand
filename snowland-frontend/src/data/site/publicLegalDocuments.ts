import type { SiteLocale } from '@/utils/siteLocale'

// TODO：法律上的公司名稱待確認後替換。
const operator = 'SnowLand 滑雪學校'
export const legalContact = 'land110602@gmail.com'
export const legalUpdatedOn = '2026-12-06'
export type LegalDocument = 'privacy' | 'terms'

type DocumentCopy = {
  title: string
  introduction: string
  sections: [heading: string, text: string][]
}

export const publicLegalDocuments: Record<SiteLocale, Record<LegalDocument, DocumentCopy>> = {
  'zh-Hant': {
    privacy: {
      title: '隱私權政策',
      introduction: `${operator}透過本網站提供會員、滑雪課程預約及相關服務。本政策說明我們如何蒐集、使用、保存及保護您的個人資料。`,
      sections: [
        ['蒐集的資料', '我們依所使用的功能蒐集姓名、電子郵件、電話、訂課與付款紀錄，以及投保所需的學員資料。您選擇 Google 登入時，我們會收到用於驗證身分的憑證及 Google 帳號基本資料，例如電子郵件、顯示名稱和大頭照網址。'],
        ['使用目的', '我們使用資料管理帳號、安排課程、聯繫學員、處理付款與退款、辦理投保、提供客服及維護網站安全。Google 帳號資料用於驗證身分、建立或登入帳號及顯示會員資料。我們會將建立帳號所需的資料保存在會員紀錄中，不會出售 Google 帳號資料或用於廣告。'],
        ['資料提供對象', 'Google 提供登入驗證。金流服務商處理付款與退款，保險公司取得投保或理賠所需資料，執行課程的教練取得上課與聯繫所需資料。我們也可能在維運網站或依法配合主管機關時提供必要資料。資料會透過電子系統處理，依服務及接收方所在地，可能在臺灣、日本或服務商營運的其他地區處理。'],
        ['保存期間與保護', '會員資料於帳號有效期間內依服務需要保存。訂課、交易及保險紀錄保存至服務、對帳及相關查核完成。依法須保存或有爭議待處理時，依適用期限或處理所需期間保存。保存目的消失且無須繼續保存時，我們會刪除資料或使其無法識別個人，並在保存期間限制資料存取。'],
        ['登入與網站分析', '網站使用 Cookie 維持登入，並在瀏覽器保存語言等偏好，以及供登入後顯示的會員資料，例如電子郵件、名稱和大頭照網址。若網站啟用選用分析，只有在您同意後才會載入對應的 Google 或 Meta 工具。您可透過網站的隱私設定撤回選擇。選用分析不使用 Google 登入資料。'],
        ['您的選擇與權利', '您可來信查詢、閱覽、請求複製、補充或更正資料，也可請求停止蒐集、處理或使用，或刪除資料。我們得為確認身分請您提供必要資訊。您可選擇其他可用的登入方式。若未提供必要的訂課或投保資料，相關服務可能無法完成。'],
      ],
    },
    terms: {
      title: '服務條款',
      introduction: `本條款適用於${operator}透過本網站提供的滑雪課程預約及相關服務。`,
      sections: [
        ['預約與付款', '送出預約前，請核對課程、日期、雪場、人數、費用及付款期限。預約以本校的訂單確認通知為準。請提供正確的學員資料及聯絡方式，並依訂單指示完成付款。'],
        ['取消、改期與退款', '如需取消或改期，請儘早聯絡客服。我們依預約時提供的取消更改規定、訂單約定及適用法令處理變更與退款。遇到雪場關閉、天候或其他影響安全的情況，本校會通知學員並協調改期或退款。'],
        ['課程安全與保險', '請如實告知滑雪程度與影響安全的狀況，備妥適合的裝備，並遵守教練指示及雪場規定。若課程包含保險，請在指定時間提供正確的投保資料。承保資格、範圍及理賠依保險公司及保單條款辦理。'],
        ['帳號與個人資料', '請妥善保管登入資訊，發現帳號有異常時請聯絡客服。若代他人預約，請先取得對方同意並轉告本網站的隱私權政策。'],
      ],
    },
  },
  en: {
    privacy: {
      title: 'Privacy policy',
      introduction: `${operator} (SnowLand Ski School) provides membership, ski lesson booking and related services through this website. This policy explains how we collect, use, retain and protect your personal information.`,
      sections: [
        ['Information we collect', 'Depending on the features you use, we collect names, email addresses, phone numbers, booking and payment records, and student details required for insurance. If you choose Google Sign-In, we receive an identity credential and basic Google Account details such as your email address, display name and profile picture URL.'],
        ['How we use information', 'We use information to manage accounts, arrange lessons, contact students, process payments and refunds, arrange insurance, provide support and maintain website security. We use Google Account information to verify identity, create or sign in to accounts, and display member details. We retain the information needed to create an account in our membership records. We do not sell Google Account information or use it for advertising.'],
        ['Who receives information', 'Google provides sign-in verification. Payment providers process payments and refunds. Insurers receive information needed for coverage or claims, and instructors receive lesson and contact details needed to teach. We may also provide necessary information for website operations or as required by authorities under applicable law. We handle information electronically, and it may be processed in Taiwan, Japan or other locations where providers operate.'],
        ['Retention and protection', 'We retain member information as needed while an account is active. We keep booking, transaction and insurance records until we complete the service, reconciliation and related checks. We keep information longer where applicable law or a dispute requires it. Once we no longer need the information or have a reason to retain it, we delete or de-identify it. We restrict access while we retain it.'],
        ['Sign-in and website analytics', 'The website uses cookies to keep you signed in. It uses browser storage for preferences such as language and for member details shown after sign-in, such as email address, name and profile picture URL. If optional analytics are enabled, the website loads the corresponding Google or Meta tools only after you consent. You can withdraw your choices in the website privacy settings. Optional analytics do not use Google Sign-In information.'],
        ['Your choices and rights', 'You can email us to ask about, review, request a copy of, supplement or correct your information. You can also ask us to stop collecting, processing or using it, or to delete it. We may ask for information needed to confirm your identity. You can choose another available sign-in method. We may be unable to complete a booking or arrange coverage without the required details.'],
      ],
    },
    terms: {
      title: 'Terms of service',
      introduction: `These terms apply to ski lesson bookings and related services offered through this website by ${operator} (SnowLand Ski School).`,
      sections: [
        ['Booking and payment', 'Before submitting a booking, review the lesson, date, resort, group size, price and payment deadline. Your booking is confirmed when you receive our order confirmation. Provide accurate student and contact details and follow the payment instructions for your order.'],
        ['Cancellations, changes and refunds', 'Contact support as soon as possible if you need to cancel or reschedule. We handle changes and refunds under the cancellation and change rules provided at booking, the terms of your order and applicable law. If a resort closure, weather or other conditions affect safety, we will notify students and coordinate rescheduling or refunds.'],
        ['Lesson safety and insurance', 'Tell us accurately about your skiing ability and any circumstances affecting safety. Bring suitable equipment and follow instructor directions and resort rules. If a lesson includes insurance, provide accurate insurance information by the stated deadline. The insurer and policy determine eligibility, coverage and claims.'],
        ['Accounts and personal information', 'Protect your sign-in details and contact support if you notice unusual account activity. If you book for someone else, obtain their permission first and tell them about this website’s privacy policy.'],
      ],
    },
  },
  ja: {
    privacy: {
      title: 'プライバシーポリシー',
      introduction: `${operator}（SnowLandスキースクール）は、本サイトで会員サービス、スキーレッスンの予約および関連サービスを提供します。本ポリシーでは、個人情報の取得、利用、保存および保護について説明します。`,
      sections: [
        ['取得する情報', 'ご利用の機能に応じて、氏名、メールアドレス、電話番号、予約・支払いの記録、保険加入に必要な受講者情報を取得します。Google ログインを選択した場合は、本人確認用の認証情報と、メールアドレス、表示名、プロフィール画像のURLなどの Google アカウントの基本情報を受け取ります。'],
        ['利用目的', '取得した情報は、アカウント管理、レッスンの手配、受講者への連絡、決済・返金、保険手続き、お問い合わせ対応、サイトの安全管理に利用します。Google アカウント情報は、本人確認、アカウントの作成・ログイン、会員情報の表示に利用します。アカウントの作成に必要な情報は会員記録に保存し、Google アカウント情報の販売や広告利用は行いません。'],
        ['情報の提供先', 'ログイン認証には Google を利用します。決済事業者には決済・返金に、保険会社には保険加入や請求に、担当インストラクターにはレッスンの実施や連絡に必要な情報を提供します。サイトの運用や法令に基づく当局への対応に必要な情報を提供する場合もあります。情報は電子的に取り扱い、台湾、日本または事業者が業務を行うその他の地域で処理される場合があります。'],
        ['保存期間と保護', '会員情報は、アカウントが有効な間、サービスの提供に必要な範囲で保存します。予約、取引および保険の記録は、サービス提供、照合および関連する確認が完了するまで保存します。法令や紛争への対応に必要な場合は、該当する期間保存します。保存の必要がなくなった情報は、削除するか個人を識別できない形にし、保存中はアクセスを制限します。'],
        ['ログインとサイト分析', '本サイトは、ログイン状態の維持に Cookie を使用します。ブラウザーのストレージには、言語などの設定や、ログイン後に表示するメールアドレス、氏名、プロフィール画像のURLなどの会員情報を保存します。任意の分析機能が有効な場合、同意をいただいた後にのみ、該当する Google または Meta のツールを読み込みます。同意はサイトのプライバシー設定で撤回できます。任意の分析には Google ログインの情報を使用しません。'],
        ['お客様の選択と権利', '情報の照会、閲覧、写しの交付、補足・訂正、取得・処理・利用の停止または削除は、メールでご依頼いただけます。本人確認に必要な情報をお願いする場合があります。他の利用可能な方法でもログインできます。必要な情報をご提供いただけない場合は、予約や保険の手続きができないことがあります。'],
      ],
    },
    terms: {
      title: '利用規約',
      introduction: `本規約は、${operator}（SnowLandスキースクール）が本サイトで提供するスキーレッスンの予約および関連サービスに適用します。`,
      sections: [
        ['予約とお支払い', '予約を送信する前に、レッスン内容、日程、スキー場、人数、料金および支払期限をご確認ください。当校の注文確定通知をもって予約が確定します。正確な受講者情報と連絡先を提供し、注文の案内に従ってお支払いください。'],
        ['キャンセル・日程変更・返金', 'キャンセルや日程変更をご希望の場合は、お早めにお問い合わせください。ご予約時にご案内した変更・キャンセル規定、ご注文の条件および適用法令に従って変更や返金を行います。スキー場の閉鎖、天候などにより安全に影響がある場合は、受講者に連絡し、日程変更や返金を調整します。'],
        ['レッスンの安全と保険', 'スキーの習熟度や安全に影響する事情を正確にお知らせください。適切な装備を用意し、インストラクターの指示とスキー場の規則に従ってください。レッスンに保険が含まれる場合は、指定の期限までに正確な加入情報をご提供ください。加入資格、補償範囲および保険金請求は、保険会社および保険契約の条件に従います。'],
        ['アカウントと個人情報', 'ログイン情報を適切に管理し、アカウントに異常があればお問い合わせください。他の方に代わって予約する場合は、事前に本人の同意を得て、本サイトのプライバシーポリシーをお伝えください。'],
      ],
    },
  },
}
