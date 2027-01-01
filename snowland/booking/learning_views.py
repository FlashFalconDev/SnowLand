import re
from collections.abc import Mapping
from os.path import splitext

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.http import Http404
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .course_timing import ended_sessions
from .insurance_order_sync import lock_order
from .learning_portal import (
    CONFIRMED_COURSE_STATES, album_asset_payload, bind_profile,
    owned_places, profile_id, profile_options, profile_rename_permission, scoped_profiles,
)
from .media_files import private_file_response
from .models import Booking, CourseAlbumAsset, LearnerProfile, MemberDetail, Reservation
from .lesson_member_origins import current_origins, live_origins, members_for_booking


def tenant_for(code):
    from .api_views import TenantResolutionError, resolve_tenant_client

    try:
        return resolve_tenant_client(code)
    except TenantResolutionError as exc:
        raise Http404 from exc


def member_album_bookings(tenant, user):
    reservations = MemberDetail.objects.live().filter(owned_places(user), reservation__group__client=tenant).values('reservation_id')
    mapped = current_origins().filter(booking__reservation_id=OuterRef('reservation_id'), booking__is_deleted=False)
    owned = live_origins().filter(booking_id=OuterRef('pk')).filter(
        Q(original_member__guardian=user) | Q(original_member__guardian__isnull=True, original_member__user=user),
    )
    bookings = Booking.objects.live().filter(
        (Q(reservation_id__in=reservations) & ~Exists(mapped)) | Exists(owned),
        reservation__status__in=CONFIRMED_COURSE_STATES, reservation__group__client=tenant,
    )
    return ended_sessions(bookings, tenant)


class PrivateLearningAPI(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.method in {'GET', 'HEAD'}:
            get_token(request._request)


class LearnerProfileAPI(PrivateLearningAPI):
    def get(self, request, client_code):
        return Response({'profiles': profile_options(tenant_for(client_code), request.user.pk, include_rename=True)})

    @transaction.atomic
    def post(self, request, client_code):
        if not isinstance(request.data, Mapping):
            return Response({'error': '學員資料格式錯誤'}, status=400)
        action = request.data.get('action')
        try:
            tenant = tenant_for(client_code)
        except Http404:
            if action == 'rename':
                return Response({'error': '找不到可使用的學員檔案'}, status=404)
            raise
        if action in ('create', 'rename'):
            name = request.data.get('name')
            name = name.strip() if isinstance(name, str) else ''
            if not 1 <= len(name) <= 120:
                return Response({'error': '請填寫學員姓名（最多 120 字）'}, status=400)
            if action == 'rename':
                return self._rename(tenant, request.user.pk, request.data.get('profile_id'), name)
            if not User.objects.select_for_update().filter(pk=request.user.pk, is_active=True).exists():
                return Response({'error': '會員帳號已停用，請重新登入'}, status=403)
            profile = LearnerProfile.objects.create(client=tenant, owner=request.user, name=name)
            return Response({'id': profile.pk, 'name': profile.name}, status=201)
        if action != 'bind':
            return Response({'error': '不支援的學員操作'}, status=400)
        try:
            member_id = profile_id(request.data.get('member_id'))
            place_query = MemberDetail.objects.live().filter(owned_places(request.user), pk=member_id, reservation__group__client=tenant)
            candidate = get_object_or_404(place_query.select_related('reservation'))
            order_id = candidate.reservation.group_id
            lock_order(order_id)
            # Django Admin may have moved the course group or seat out of the locked order.
            place = get_object_or_404(place_query.filter(reservation__group_id=order_id))
            reservation = get_object_or_404(Reservation.objects.live(), pk=place.reservation_id, group_id=order_id)
            if reservation.status in {'completed', 'cancelled', 'deleted'} or place.evaluations.filter(completed_at__isnull=False).exists():
                return Response({'error': '已結束的課程須請學校核對學員紀錄'}, status=409)
            if place.learner_id:
                return Response({'error': '此名額已連結學員，若需更正請聯繫學校'}, status=409)
            bind_profile(place, request.data.get('profile_id'), client=tenant, actor=request.user)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)
        return Response({'id': place.learner_id})

    def _rename(self, tenant, owner_id, value, name):
        try:
            target_id = profile_id(value)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)
        profiles = scoped_profiles(tenant, owner_id).filter(pk=target_id)
        profile = profiles.select_for_update().first()
        if profile is None:
            return Response({'error': '找不到可使用的學員檔案'}, status=404)
        if not profiles.filter(profile_rename_permission(tenant)).exists():
            return Response({'error': '目前無法修改此學員檔案的姓名'}, status=403)
        profile.name = name
        profile.save(update_fields=['name'])
        return Response({'id': profile.pk, 'name': profile.name, 'can_rename': True})


class MemberCourseAlbumsAPI(PrivateLearningAPI):
    def get(self, request, client_code):
        tenant = tenant_for(client_code)
        bookings = member_album_bookings(tenant, request.user).filter(
            album_assets__isnull=False,
        ).distinct().select_related('reservation__group', 'reservation__resort').prefetch_related(
            'album_assets__tagged_members', 'reservation__members__learner',
        ).order_by('-date', 'start_time', 'pk')
        albums = []
        for booking in bookings:
            own = [place for place in members_for_booking(booking) if (place.guardian_id or place.user_id) == request.user.pk]
            ids = {place.pk for place in own}
            albums.append({
                'id': booking.pk, 'date': str(booking.date), 'start_time': str(booking.start_time)[:5],
                'course_name': booking.course_name, 'order_number': booking.reservation.group.order_number,
                'members': [{'id': place.pk, 'name': place.learner.name if place.learner_id else place.display_name}
                            for place in own],
                'assets': [album_asset_payload(asset, tenant, ids) for asset in booking.album_assets.all()],
            })
        return Response({'albums': albums})

    @transaction.atomic
    def patch(self, request, client_code):
        tenant = tenant_for(client_code)
        if not isinstance(request.data, Mapping):
            return Response({'error': '相簿資料格式錯誤'}, status=400)
        try:
            asset_id = profile_id(request.data.get('asset_id'))
            member_id = profile_id(request.data.get('member_id'))
            if type(request.data.get('tagged')) is not bool:
                raise ValueError('請選擇認領或取消認領')
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)
        asset = get_object_or_404(CourseAlbumAsset.objects.select_for_update(), pk=asset_id,
                                  booking__in=member_album_bookings(tenant, request.user))
        place = get_object_or_404(members_for_booking(asset.booking).select_for_update().filter(owned_places(request.user)),
                                   pk=member_id)
        if request.data['tagged']:
            asset.tagged_members.add(place)
        else:
            asset.tagged_members.remove(place)
        return Response({'tagged': request.data['tagged']})


class CourseAlbumFileAPI(PrivateLearningAPI):
    permission_key = 'evaluations'

    def get(self, request, client_code, asset_id):
        tenant = tenant_for(client_code)
        asset = get_object_or_404(CourseAlbumAsset.objects.select_related('booking__reservation'),
                                  Booking.live_filter('booking'), pk=asset_id, booking__reservation__group__client=tenant)
        from API.admin_views import IsTenantCoach, IsTenantManager
        from API.learning_views import coach_album_bookings, manager_album_bookings

        booking = asset.booking
        allowed = member_album_bookings(tenant, request.user).filter(pk=booking.pk).exists()
        if not allowed:
            allowed = IsTenantCoach().has_permission(request, self) and coach_album_bookings(request, booking.pk).exists()
        if not allowed and IsTenantManager().has_permission(request, self):
            allowed = manager_album_bookings(request).filter(pk=booking.pk).exists()
        if not allowed:
            raise Http404
        download_filename = None
        if request.query_params.get('download') == '1':
            group = booking.reservation.group
            order_tail = re.sub(r'[^A-Za-z0-9]', '', group.order_number.rsplit('-', 1)[-1]) or str(group.pk)
            # Both console album views list assets in primary-key order.
            position = booking.album_assets.filter(pk__lt=asset.pk).count() + 1
            extension = splitext(asset.file.name)[1]
            download_filename = f'{booking.date:%Y%m%d}_{order_tail}_{position:02d}{extension}'
        try:
            return private_file_response(asset, request.headers.get('Range'), download_filename=download_filename)
        except OSError as exc:
            raise Http404 from exc
