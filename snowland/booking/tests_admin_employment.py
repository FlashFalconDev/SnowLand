from datetime import date, time

from django.forms import modelform_factory
from django.test import TestCase

from Client.models import Client
from Coach.models import Coach

from .admin import BookingAdminForm
from .models import Booking, Reservation, ReservationGroup


class BookingAdminEmploymentTests(TestCase):
    def test_cannot_schedule_an_unscheduled_lesson_with_a_retired_coach(self):
        tenant = Client.objects.create(name='測試學校', internal_code='test-employment')
        coach = Coach.objects.create(client=tenant, employment_end=date(2027, 1, 10))
        group = ReservationGroup.objects.create(client=tenant)
        reservation = Reservation.objects.create(group=group, preferred_coach=coach)
        booking = Booking.objects.create(
            reservation=reservation, date=date(2027, 1, 11), start_time=time(9), end_time=time(13),
            is_scheduled=False,
        )
        form_class = modelform_factory(Booking, form=BookingAdminForm, fields=(
            'reservation', 'date', 'start_time', 'end_time', 'is_scheduled',
        ))
        form = form_class({
            'reservation': reservation.pk, 'date': '2027-01-11',
            'start_time': '09:00', 'end_time': '13:00', 'is_scheduled': True,
        }, instance=booking)
        self.assertFalse(form.is_valid())
        self.assertIn('不在職', form.errors['date'][0])
