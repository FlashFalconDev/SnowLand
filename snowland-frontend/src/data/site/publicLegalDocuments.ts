import type { SiteLocale } from '@/utils/siteLocale'

// TODO：法律上的公司名稱待確認後替換。
const operator = 'SnowLand 滑雪學校'
export const legalContact = 'land110602@gmail.com'
export const legalUpdatedOn = '2026-12-06'
export type LegalDocument = 'privacy' | 'terms'

export type LegalListItem = string | [text: string, items: LegalListItem[]]

type DocumentCopy = {
  title: string
  introduction: string
  sections: [heading: string, content: string | LegalListItem[]][]
}

export const publicLegalDocuments: Record<SiteLocale, Record<LegalDocument, DocumentCopy>> = {
  'zh-Hant': {
    privacy: {
      title: '隱私權政策',
      introduction: `${operator}透過本網站提供會員、滑雪課程預約及相關服務。本政策說明我們如何蒐集、使用、保存及保護您的個人資料。`,
      sections: [
        ["客戶隱私權保障", [
          "隱私權聲明政策：關於您註冊或使用本服務時所提供之個人資料，本公司將依「隱私權政策」為利用與保護。",
          "資料記錄有效性：會員使用本服務時，其使用過程中所有的資料記錄，以本服務資料庫所記錄之資料為準，如有任何糾紛，以本服務資料庫所記錄之電子資料為認定標準，但客戶如能提出其他資料並證明為真實者則不在此限。",
        ]],
        ["隱私政策", [
          ["隱私權保護政策的適用範圍", [
            "隱私權保護政策內容，包括本網站如何處理在您使用網站服務時收集到的個人識別資料。隱私權保護政策不適用於本網站以外的相關連結網站，也不適用於非本網站所委託或參與管理的人員。",
          ]],
          ["個人資料的蒐集、處理及利用方式", [
            "當您造訪本網站或使用本網站所提供之功能服務時，我們將視該服務功能性質，請您提供必要的個人資料，並在該特定目的範圍內處理及利用您的個人資料；非經您書面同意，本網站不會將個人資料用於其他用途。",
            "本網站在您使用服務信箱、問卷調查等互動性功能時，會保留您所提供的姓名、電子郵件地址、聯絡方式及使用時間等。",
            "於一般瀏覽時，伺服器會自行記錄相關行徑，包括您使用連線設備的 IP 位址、使用時間、使用的瀏覽器、瀏覽及點選資料記錄等，做為我們增進網站服務的參考依據，此記錄為內部應用，決不對外公佈。",
            "為提供精確的服務，我們會將收集的問卷調查內容進行統計與分析，分析結果之統計數據或說明文字呈現，除供內部研究外，我們會視需要公佈統計數據及說明文字，但不涉及特定個人之資料。",
            "您可以隨時向我們提出請求，以更正或刪除本網站所蒐集您錯誤或不完整的個人資料。",
          ]],
          ["資料之保護", [
            "本網站主機均設有防火牆、防毒系統等相關的各項資訊安全設備及必要的安全防護措施，加以保護網站及您的個人資料採用嚴格的保護措施，只由經過授權的人員才能接觸您的個人資料，相關處理人員皆簽有保密合約，如有違反保密義務者，將會受到相關的法律處分。",
            "如因業務需要有必要委託其他單位提供服務時，本網站亦會嚴格要求其遵守保密義務，並且採取必要檢查程序以確定其將確實遵守。",
            "網站對外的相關連結",
            "本網站的網頁提供其他網站的網路連結，您也可經由本網站所提供的連結，點選進入其他網站。但該連結網站不適用本網站的隱私權保護政策，您必須參考該連結網站中的隱私權保護政策。",
          ]],
          ["與第三人共用個人資料之政策", [
            "本網站絕不會提供、交換、出租或出售任何您的個人資料給其他個人、團體、私人企業或公務機關，但有法律依據或合約義務者，不在此限。",
            ["前項但書之情形包括不限於：", [
              "經由您書面同意。",
              "法律明文規定。",
              "為免除您生命、身體、自由或財產上之危險。",
              "與公務機關或學術研究機構合作，基於公共利益為統計或學術研究而有必要，且資料經過提供者處理或蒐集者依其揭露方式無從識別特定之當事人。",
              "當您在網站的行為，違反服務條款或可能損害或妨礙網站與其他使用者權益或導致任何人遭受損害時，經網站管理單位研析揭露您的個人資料是為了辨識、聯絡或採取法律行動所必要者。",
              "有利於您的權益。",
              "本網站委託廠商協助蒐集、處理或利用您的個人資料時，將對委外廠商或個人善盡監督管理之責。",
              "隱私權保護政策之修正",
              "本網站隱私權保護政策將因應需求隨時進行修正，修正後的條款將刊登於網站上。",
            ]],
          ]],
        ]],
        ['蒐集的資料', '我們依所使用的功能蒐集姓名、電子郵件、電話、訂課與付款紀錄，以及投保所需的學員資料。您選擇 Google 登入時，我們會收到用於驗證身分的憑證及 Google 帳號基本資料，例如電子郵件、顯示名稱和大頭照網址。'],
        ['使用目的', '我們使用資料管理帳號、安排課程、聯繫學員、處理付款與退款、辦理投保、提供客服及維護網站安全。Google 帳號資料用於驗證身分、建立或登入帳號及顯示會員資料。我們會將建立帳號所需的資料保存在會員紀錄中，不會出售 Google 帳號資料或用於廣告。'],
        ['資料提供對象', 'Google 提供登入驗證。金流服務商處理付款與退款，保險公司取得投保或理賠所需資料，執行課程的教練取得上課與聯繫所需資料。我們也可能在維運網站或依法配合主管機關時提供必要資料。資料會透過電子系統處理，依服務及接收方所在地，可能在臺灣、日本或服務商營運的其他地區處理。'],
        ['保存期間與保護', '會員資料於帳號有效期間內依服務需要保存。訂課、交易及保險紀錄保存至服務、對帳及相關查核完成。依法須保存或有爭議待處理時，依適用期限或處理所需期間保存。保存目的消失且無須繼續保存時，我們會刪除資料或使其無法識別個人，並在保存期間限制資料存取。'],
        ['登入與網站分析', '網站使用 Cookie 維持登入，並在瀏覽器保存語言等偏好，以及供登入後顯示的會員資料，例如電子郵件、名稱和大頭照網址。若網站啟用選用分析，只有在您同意後才會載入對應的 Google 或 Meta 工具。您可透過網站的隱私設定撤回選擇。選用分析不使用 Google 登入資料。'],
        ['您的選擇與權利', '您可來信查詢、閱覽、請求複製、補充或更正資料，也可請求停止蒐集、處理或使用，或刪除資料。我們得為確認身分請您提供必要資訊。您可選擇其他可用的登入方式。若未提供必要的訂課或投保資料，相關服務可能無法完成。'],
      ],
    },
    terms: {
      title: '會員條款',
      introduction: `本條款適用於${operator}透過本網站提供的滑雪課程預約及相關服務。`,
      sections: [
        ["客戶服務與權利義務", [
          "您完成SnowLand雪域創遊網站的會員註冊程序，表示您同意遵守本條款及隱私權保護政策。",
          "若您為未滿二十歲之未成年人，應於您的法定代理人閱讀、瞭解並同意本約定書之所有內容及其後修改變更後，方得註冊為會員、使用或繼續使用本服務。當您使用或繼續使用本服務時，即表示您的法定代理人已閱讀、瞭解並同意接受本約定書之所有內容及其後修改變更。",
          "本服務保留終止違反法律規定、未遵循雙方約定、惡意濫用服務權益之客戶帳戶服務之權利。",
          "當本服務需要通知客戶相關訊息時，將使用客戶所提供的聯繫方式進行通知。客戶應隨時更新個人資料以維持其正確性、即時性及完整性。若因客戶提供的資料錯誤、過期或其他非可歸責於本公司的原因，致本公司送達的訊息無法接受，仍視為本公司已完成該通知的送達。",
        ]],
        ["智慧財產權", [
          "未經書面授權請勿任意使用本公司任何商標、LOGO、服務標誌、公司名稱，並禁止進行全部或部份的複製或模仿。",
          "SnowLand雪域創遊網站上的所有內容，包括但不限於著作、圖片、檔案、資訊、資料、網站架構、網站畫面的安排、網頁設計、軟體、影音，均由本公司依法擁有其智慧財產權，包括但不限於商標權、專利權、著作權、營業秘密與專有技術等。除SnowLand雪域創遊網站明示同意，任何人不得逕自使用、修改、重製、公開播送、改作、散布、發行、公開發表。若您欲引用或轉載前述軟體、程式或網站內容，必須依法取得SnowLand雪域創遊網站事前書面同意。如有違反，您應對本公司負損害賠償責任（包括但不限於訴訟費用及律師費用等）。",
        ]],
        ["客戶交易行為", [
          "商品交易頁面呈現之商品名稱、價格、內容、規格、型號及其他相關資訊，皆為會員與本公司締結契約之一部分。",
          "會員同意使用本服務訂購商品或服務時，於本服務通知確認交易成立前，本服務仍保有不接受訂單或取消之權利。會員向本服務發出訂購通知後，系統將自動發出接受通知，但此通知並非訂單確認通知，關於交易成立與否本服務將另行告知。",
          "會員若於使用本服務訂購產品後倘任意取消訂單、或有任何本服務認為不適當而造成本服務作業上之困擾或損害之行為，本服務將可視情況採取拒絕交易、暫停或永久取消會員資格辦理。",
        ]],
        ["使用者的守法義務及承諾", [
          "會員承諾絕不為任何非法目的或以任何非法方式使用本服務，並承諾遵守中華民國相關法規及一切使用網際網路之國際慣例。會員若係中華民國以外之使用者，並同意遵守所屬國家或地域之法令。會員同意並保證不得利用本服務從事侵害他人權益或違法之行為，包括但不限於： 公布或傳送任何誹謗、侮辱、具威脅性、攻擊性、不雅、猥褻、不實、違反公共秩序或善良風俗或其他不法之文字、圖片或任何形式的檔案。 b. 侵害或毀損本公司或他人名譽、隱私權、營業秘密、商標權、著作權、專利權、其他智慧財產權及其他權利。 c. 違反依法律或契約所應負之保密義務。 d. 冒用他人名義使用本服務。 e. 傳輸或散佈電腦病毒。 f. 從事未經本公司事前授權的商業行為。 g. 刊載、傳輸、發送垃圾郵件、連鎖信、違法或未經本公司許可之多層次傳銷訊息及廣告等；或儲存任何侵害他人智慧財產權或違反法令之資料。 h. 對本服務其他用戶或第三人產生困擾、不悅或違反一般網路禮節致生反感之行為。 i. 其他不符本服務所提供的使用目的之行為或本公司有正當理由認為不適當之行為。",
        ]],
        ["滑雪課程安全性免責聲明", [
          "參與滑雪課程時，請注意滑雪課程涉及一定的風險，包括但不限於意外摔跌、碰撞其他人或物體、天氣變化、地形條件、裝備故障以及他人行為可能對自身安全造成的潛在威脅。參與者應自行評估自身的能力和健康狀況，並自願承擔相應的風險。",
          "參與者同意自行負責檢查和確保所使用的滑雪裝備符合安全標準，並承擔由於裝備問題引起的任何損失或傷害。",
          "參與者應遵守滑雪課程中的安全規則和指示，並尊重他人的安全和利益。如有不遵守或不尊重的行為，可能導致參與者被取消參與資格。",
          "參與者保證自身具有合法的年齡和能力參與滑雪課程，並擁有必要的家長或監護人授權。",
          "參與者同意遵守所有與滑雪課程相關的規定和指引，並配合活動組織者和指導人員的要求。",
        ]],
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
