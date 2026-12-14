import { Routes, Route, Navigate, useLocation } from 'react-router-dom'
import AdminLayout from './layout/AdminLayout'
import RoleGuard from './components/RoleGuard'
import DashboardPage from './pages/DashboardPage'
import ContactInboxPage from './pages/ContactInboxPage'
import RecruitmentPage from './pages/cms/RecruitmentPage'
import SiteTranslationsPage from './pages/cms/SiteTranslationsPage'
import SocialSyncPage from './pages/SocialSyncPage'
import SocialDashboardPage from './pages/SocialDashboardPage'
import CoachesPage from './pages/CoachesPage'
import ResortsPage from './pages/ResortsPage'
import BookingClosuresPage from './pages/BookingClosuresPage'
import CampusesPage from './pages/CampusesPage'
import CourseTypesPage from './pages/CourseTypesPage'
import PricingPage from './pages/PricingPage'
import DiscountsPage from './pages/DiscountsPage'
import OrdersPage from './pages/OrdersPage'
import OrderImportPage from './pages/OrderImportPage'
import OrderDateBackfillPage from './pages/OrderDateBackfillPage'
import OrderMonthlyReportPage from './pages/OrderMonthlyReportPage'
import BankReconcilePage from './pages/BankReconcilePage'
import CustomersPage from './pages/CustomersPage'
import SchedulingPage from './pages/SchedulingPage'
import VehiclePage from './pages/VehiclePage'
import VehiclePettyCashPage from './pages/VehiclePettyCashPage'
import VehicleGuidePage from './pages/help/VehicleGuidePage'
import CoachWorkloadPanel from './components/CoachWorkloadPanel'
import CoachLeavesPage from './pages/CoachLeavesPage'
import StaffPermissionsPage from './pages/StaffPermissionsPage'
import EmailSettingsPage from './pages/EmailSettingsPage'
import PaymentSettingsPage from './pages/PaymentSettingsPage'
import ChatSupportPage from './pages/ChatSupportPage'
import CoachEditorPage from './pages/cms/CoachEditorPage'
import SiteContentPage from './pages/cms/SiteContentPage'
import PendingConfirmationsPage from './pages/my/PendingConfirmationsPage'
import MyCoursesPage from './pages/my/MyCoursesPage'
import MyCalendarPage from './pages/my/MyCalendarPage'
import MyLeavesPage from './pages/my/MyLeavesPage'
import ApplyLeavePage from './pages/my/ApplyLeavePage'
import MyPayrollPage from './pages/my/MyPayrollPage'
import OperationsHubPage from './pages/OperationsHubPage'
import ReferralFeesPage from './pages/ReferralFeesPage'
import FrontendSupportPage from './pages/FrontendSupportPage'

import type { ReactElement } from 'react'
import type { SiteContentType } from './api/siteContent'
import { consoleNavigation, vehicleGuidePage, type ConsolePath } from './consoleNavigation'

const REVIEW_TYPES: SiteContentType[] = ['review']
const MEDIA_TYPES: SiteContentType[] = ['media']
const pages: Record<ConsolePath, ReactElement> = {
  '': <DashboardPage />,
  'orders': <OrdersPage />,
  'orders/edit': <OrdersPage key="edit" mode="edit" />,
  'orders/payments': <OrdersPage key="payments" mode="payments" />,
  'orders/refunds': <OrdersPage key="refunds" mode="refunds" />,
  'booking-links': <OperationsHubPage initialTab="links" fixed />,
  'orders/bank-reconcile': <BankReconcilePage />,
  'orders/import': <OrderImportPage />,
  'orders/date-backfill': <OrderDateBackfillPage />,
  'orders/export': <OrdersPage mode="export" />,
  'orders/monthly-report': <OrderMonthlyReportPage />,
  'contact-inbox': <ContactInboxPage />,
  'social/dashboard': <SocialDashboardPage />,
  'social/inbox': <ChatSupportPage />,
  'notifications': <OperationsHubPage initialTab="notifications" fixed />,
  'customers': <CustomersPage />,
  'insurance': <OperationsHubPage initialTab="insurance" fixed />,
  'insurance/ledger': <OperationsHubPage initialTab="insurance-ledger" fixed />,
  'customers/loyalty': <CustomersPage key="loyalty" loyalty />,
  'cms/membership': <SiteContentPage initialGroup="membership" section="course_documents" />,
  'scheduling': <SchedulingPage />,
  'vehicles/review': <VehiclePage key="vehicle-review" mode="review" />,
  'vehicles/finance': <VehiclePage key="vehicle-finance" mode="finance" />,
  'my/vehicles': <VehiclePage key="vehicle-coach" mode="coach" />,
  'my/vehicle-petty-cash': <VehiclePettyCashPage key="petty-cash-coach" personal />,
  'vehicles/petty-cash': <VehiclePettyCashPage key="petty-cash-finance" />,
  'coach-workload': <CoachWorkloadPanel />,
  'coaches': <CoachesPage />,
  'coaches/leaves': <CoachLeavesPage />,
  'evaluations': <OperationsHubPage initialTab="evaluations" fixed />,
  'my/pending': <PendingConfirmationsPage />,
  'my/courses': <MyCoursesPage />,
  'my/calendar': <MyCalendarPage />,
  'my/evaluations': <OperationsHubPage initialTab="evaluations" fixed coachView />,
  'my/leaves': <MyLeavesPage />,
  'my/leaves/apply': <ApplyLeavePage />,
  'course-types': <CourseTypesPage />,
  'pricing': <PricingPage />,
  'resorts': <ResortsPage />,
  'booking-closures': <BookingClosuresPage />,
  'payment-settings': <PaymentSettingsPage section="accounts" />,
  'payroll/rules': <OperationsHubPage initialTab="payroll-rules" fixed />,
  'payroll': <OperationsHubPage initialTab="payroll" fixed />,
  'payroll/referrals': <ReferralFeesPage />,
  'payroll/incentives': <OperationsHubPage initialTab="staff-incentives" fixed />,
  'payroll/documents': <OperationsHubPage initialTab="payroll-documents" fixed />,
  'my/payroll': <MyPayrollPage />,
  'discounts': <DiscountsPage />,
  'cms/offers': <SiteContentPage initialGroup="news" section="site_campaigns" />,
  'social/channels': <SocialSyncPage />,
  'social/line-oa': <SocialSyncPage settingsChannel="line" />,
  'social/meta': <SocialSyncPage settingsChannel="facebook" />,
  'cms/homepage': <SiteContentPage initialGroup="homepage" section="site_home" />,
  'cms/courses': <SiteContentPage initialGroup="courses" section="site_courses" />,
  'cms/photography': <SiteContentPage initialGroup="photography" section="site_photography" />,
  'cms/guides': <SiteContentPage initialGroup="guides" section="site_guides" />,
  'cms/news': <SiteContentPage initialGroup="news" section="site_news" />,
  'cms/recruitment': <RecruitmentPage />,
  'cms/translations': <SiteTranslationsPage />,
  'cms/about': <SiteContentPage initialGroup="about" section="site_about" />,
  'cms/coaches': <CoachEditorPage />,
  'reviews/manual': <SiteContentPage contentTypes={REVIEW_TYPES} />,
  'media': <SiteContentPage initialGroup="photography" contentTypes={MEDIA_TYPES} />,
  'cms/tracking': <SiteContentPage initialGroup="homepage" section="site_tracking" />,
  'cms/structure': <SiteContentPage section="site_structure" />,
  'campuses': <CampusesPage />,
  'staff': <StaffPermissionsPage />,
  'email-settings': <EmailSettingsPage />,
  'cms/policies': <SiteContentPage initialGroup="membership" section="checkout_policies" />,
  'booking-form-settings': <PaymentSettingsPage section="booking-form" />,
  'system/support': <FrontendSupportPage />,
}

// Existing bookmarks continue to open the owning tab and its permission guard.
const legacyPaths: Record<string, ConsolePath> = {
  'cms/resorts': 'cms/courses',
  'cms/faq': 'cms/guides',
  'cms/articles': 'cms/guides',
  'reviews/google': 'reviews/manual',
  'chat-support': 'social/inbox',
}

function LegacyConsoleRoute({ destination }: { destination: ConsolePath }) {
  const { search, hash } = useLocation()
  return <Navigate to={'../' + destination + search + hash} replace />
}

export default function AdminRoutes() {
  return (
    <Routes>
      <Route element={<AdminLayout />}>
        {consoleNavigation.flatMap(group => group.pages.map(page => (
          <Route key={page.path} element={<RoleGuard page={page} />}>
            {page.path ? <Route path={page.path} element={pages[page.path]} /> : <Route index element={pages['']} />}
            {page.path === 'social/channels' && <>
              <Route path="social/channels/:channel" element={<SocialSyncPage />} />
              <Route path="social/channels/:channel/settings" element={<SocialSyncPage settings />} />
              <Route path="social-sync/:channel?" element={<SocialSyncPage legacy />} />
            </>}
          </Route>
        )))}
        <Route element={<RoleGuard page={vehicleGuidePage} />}>
          <Route path={vehicleGuidePage.path} element={<VehicleGuidePage />} />
        </Route>
        {Object.entries(legacyPaths).map(([path, destination]) => (
          <Route key={path} path={path} element={<LegacyConsoleRoute destination={destination} />} />
        ))}
      </Route>
    </Routes>
  )
}
