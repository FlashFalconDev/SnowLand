from .client_info import client_info
from django.urls import path, re_path
from . import views
from .payment_email import PaymentEmailAPI
from .class_group_qr import ClassGroupQRAPI
from .learning_views import CourseAlbumFileAPI, LearnerProfileAPI, MemberCourseAlbumsAPI
from .regional_forecast import ResortWeatherAPI
from API.contact_inbox import PublicContactAPI
from API.recruitment import PublicRecruitmentAPI
from API.site_translations import PublicSiteTranslationsAPI
from .api_views import (
    CheckoutPoliciesAPI,
    SiteContentListAPI,
    CoachListAPI,
    WebsiteCoachListAPI,
    CoachBookingsAPI,
    CalculatePriceAPI,
    CourseCategoryListAPI,
    ResortListAPI,
    CourseTypeListAPI,
    CourseTemplateListAPI,
    CourseSessionListAPI,
    CourseAvailableDatesAPI,
    DiscountPreviewAPI,
    CreateReservationAPI,
    SuperScheduleAPI,
    PaymentInfoAPI,
    CurrencyOptionsAPI,
    ProcessPaymentAPI,
    ReservationHistoryAPI,
    GoogleLoginAPI,
    MemberAuthAPI,
    CancelFailedReservationsAPI,
    StaffBookingLinkResolveAPI,
    MemberCenterAPI,
    MemberCancellationAPI,
    MemberAmendmentsAPI,
    GuestAmendmentTopupAPI,
    CourseMediaFileAPI,
    ParticipantInvitationAPI,
    MemberNotificationsAPI,
    MemberNotificationReadAPI,
)

app_name = 'booking'


urlpatterns = [
    path('snowland/api/resort-weather/<slug:slug>/', ResortWeatherAPI.as_view(), name='api_resort_weather'),
    path('<str:client_code>/api/client-info/', client_info, name='api_client_info'),
    path('<str:client_code>/api/currency-options/', CurrencyOptionsAPI.as_view(), name='api_currency_options_client'),
    path('<str:client_code>/api/contact/', PublicContactAPI.as_view(), name='api_contact_client'),
    path('<str:client_code>/api/recruitment/', PublicRecruitmentAPI.as_view(), name='api_recruitment_client'),
    path('<str:client_code>/api/site-translations/', PublicSiteTranslationsAPI.as_view(), name='api_site_translations_client'),
    # ========== 指定 client_code 的路由 ==========
    path('<str:client_code>/', views.home, name='home'),
    path('<str:client_code>/payment/', views.payment, name='payment'),

    # ========== 新的 RESTful API 端點（支援 client_code） ==========
    # 資料查詢 API
    path('<str:client_code>/api/course-categories/', CourseCategoryListAPI.as_view(), name='api_course_categories_client'),
    path('<str:client_code>/api/site-content/', SiteContentListAPI.as_view(), name='api_site_content_client'),
    path('<str:client_code>/api/resorts/', ResortListAPI.as_view(), name='api_resorts_client'),
    path('<str:client_code>/api/course-types/', CourseTypeListAPI.as_view(), name='api_course_types_client'),
    path('<str:client_code>/api/course-templates/', CourseTemplateListAPI.as_view(), name='api_course_templates_client'),
    path('<str:client_code>/api/course-sessions/', CourseSessionListAPI.as_view(), name='api_course_sessions_client'),
    path('<str:client_code>/api/course-templates/<int:template_id>/available-dates/', CourseAvailableDatesAPI.as_view(), name='api_course_available_dates_client'),

    # 教練和預約 API
    path('<str:client_code>/api/coaches/', CoachListAPI.as_view(), name='api_coaches_client'),
    path('<str:client_code>/api/website-coaches/', WebsiteCoachListAPI.as_view(), name='api_website_coaches_client'),
    path('<str:client_code>/api/coach-bookings/', CoachBookingsAPI.as_view(), name='api_coach_bookings_client'),
    path('<str:client_code>/api/coach_bookings/', views.API, {'tunnel': 'coach_bookings'}, name='api_coach_bookings_legacy_client'),
    path('<str:client_code>/api/calculate-price/', CalculatePriceAPI.as_view(), name='api_calculate_price_client'),
    path('<str:client_code>/api/discount-preview/', DiscountPreviewAPI.as_view(), name='api_discount_preview_client'),
    path('<str:client_code>/api/create-reservation/', CreateReservationAPI.as_view(), name='api_create_reservation_client'),
    path('<str:client_code>/api/create_reservation/', views.API, {'tunnel': 'create_reservation'}, name='api_create_legacy_reservation_client'),
    path('<str:client_code>/api/super-schedule/', SuperScheduleAPI.as_view(), name='api_super_schedule_client'),
    path('<str:client_code>/api/cancel-failed-reservations/', CancelFailedReservationsAPI.as_view(), name='api_cancel_failed_client'),

    # 付款 API
    path('<str:client_code>/api/payment-info/', PaymentInfoAPI.as_view(), name='api_payment_info_client'),
    path('<str:client_code>/api/checkout-policies/', CheckoutPoliciesAPI.as_view(), name='api_checkout_policies_client'),
    path('<str:client_code>/api/process-payment/', ProcessPaymentAPI.as_view(), name='api_process_payment_client'),

    # 歷史紀錄 API
    path('<str:client_code>/api/reservation-history/', ReservationHistoryAPI.as_view(), name='api_reservation_history_client'),
    path('<str:client_code>/api/member-cancellations/<int:group_id>/', MemberCancellationAPI.as_view(), name='api_member_cancellation_client'),
    path('<str:client_code>/api/member-amendments/<int:group_id>/', MemberAmendmentsAPI.as_view(), name='api_member_amendments_client'),
    path('<str:client_code>/api/amendment-topup/<int:group_id>/<int:amendment_id>/', GuestAmendmentTopupAPI.as_view(), name='api_guest_amendment_topup_client'),
    path('<str:client_code>/api/member-center/', MemberCenterAPI.as_view(), name='api_member_center_client'),
    path('<str:client_code>/api/learner-profiles/', LearnerProfileAPI.as_view(), name='api_learner_profiles_client'),
    path('<str:client_code>/api/course-albums/', MemberCourseAlbumsAPI.as_view(), name='api_course_albums_client'),
    path('<str:client_code>/api/course-album-files/<int:asset_id>/', CourseAlbumFileAPI.as_view(), name='api_course_album_file_client'),
    path('<str:client_code>/api/class-group-qr/<int:group_id>/', ClassGroupQRAPI.as_view(), name='api_class_group_qr_client'),
    path('<str:client_code>/api/participant-invitations/<uuid:token>/', ParticipantInvitationAPI.as_view(), name='api_participant_invitation_client'),
    path('<str:client_code>/api/member-notifications/', MemberNotificationsAPI.as_view(), name='api_member_notifications_client'),
    path('<str:client_code>/api/member-notifications/<int:delivery_id>/read/', MemberNotificationReadAPI.as_view(), name='api_member_notification_read_client'),
    path('<str:client_code>/api/course-media/<int:media_id>/', CourseMediaFileAPI.as_view(), name='api_course_media_file_client'),
    path('<str:client_code>/api/staff-booking-link/<uuid:token>/', StaffBookingLinkResolveAPI.as_view(), name='api_staff_booking_link_client'),

    # Google 登入 API（預約系統專用，不檢查管理員權限）
    path('<str:client_code>/api/google-login/', GoogleLoginAPI.as_view(), name='api_google_login_client'),
    path('<str:client_code>/api/member-auth/', MemberAuthAPI.as_view(), name='api_member_auth_client'),

    # ========== 向後相容的 API 端點（無 client_code） ==========
    path('api/course-categories/', CourseCategoryListAPI.as_view(), name='api_course_categories'),
    path('api/site-content/', SiteContentListAPI.as_view(), name='api_site_content'),
    path('api/resorts/', ResortListAPI.as_view(), name='api_resorts'),
    path('api/course-types/', CourseTypeListAPI.as_view(), name='api_course_types'),
    path('api/course-templates/', CourseTemplateListAPI.as_view(), name='api_course_templates'),
    path('api/course-sessions/', CourseSessionListAPI.as_view(), name='api_course_sessions'),
    path('api/coaches/', CoachListAPI.as_view(), name='api_coaches'),
    path('api/website-coaches/', WebsiteCoachListAPI.as_view(), name='api_website_coaches'),
    path('api/coach-bookings/', CoachBookingsAPI.as_view(), name='api_coach_bookings'),
    path('api/calculate-price/', CalculatePriceAPI.as_view(), name='api_calculate_price'),
    path('api/discount-preview/', DiscountPreviewAPI.as_view(), name='api_discount_preview'),
    path('api/create-reservation/', CreateReservationAPI.as_view(), name='api_create_reservation'),
    path('api/super-schedule/', SuperScheduleAPI.as_view(), name='api_super_schedule'),
    path('api/cancel-failed-reservations/', CancelFailedReservationsAPI.as_view(), name='api_cancel_failed'),
    path('api/payment-info/', PaymentInfoAPI.as_view(), name='api_payment_info'),
    path('api/process-payment/', ProcessPaymentAPI.as_view(), name='api_process_payment'),
    path('api/reservation-history/', ReservationHistoryAPI.as_view(), name='api_reservation_history'),
    path('api/google-login/', GoogleLoginAPI.as_view(), name='api_google_login'),
    path('api/member-auth/', MemberAuthAPI.as_view(), name='api_member_auth'),

    # ========== 舊的 API 端點（逐步棄用） ==========
    # 單獨驗證真正登入身分，不經舊版以 Email／jwt 字串查人的裝飾器。
    path('api/payment_gmail/', PaymentEmailAPI.as_view(), name='api_payment_email_legacy'),
    path('api/calculate_price/', views.calculate_price_api, name='calculate_price_legacy'),
    re_path(r'^api/(?!member_detail/)(?P<tunnel>[^/]+)/$', views.API, name='API'),
]
