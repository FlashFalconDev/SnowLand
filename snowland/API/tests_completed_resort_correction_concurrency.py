import threading
from datetime import timedelta

from django.contrib.auth.models import User
from django.db import connection, connections
from django.test import TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone

from Client.models import Client
from Resorts.models import Campus, OperatingPolicy, Resorts
from booking.models import Reservation, ReservationGroup
from booking.operations import correct_completed_resort


@skipUnlessDBFeature('has_select_for_update')
class CompletedResortCorrectionConcurrencyTests(TransactionTestCase):
    """Two orders swapping resorts at once must both succeed (no 1213 deadlock, no retry)."""

    def test_concurrent_swap_between_two_orders_does_not_deadlock(self):
        if connection.vendor != 'mysql':
            self.skipTest('needs MySQL row locks')
        tenant = Client.objects.create(name='SnowLand', internal_code='snowland')
        OperatingPolicy.objects.create(client=tenant)
        resort_a = Resorts.objects.create(client=tenant, name='a', display_name='A 雪場')
        resort_b = Resorts.objects.create(client=tenant, name='b', display_name='B 雪場')
        campus = Campus.objects.create(client=tenant, name='校區', code='c')
        campus.resorts.add(resort_a, resort_b)
        actor = User.objects.create_superuser('root', 'root@example.com', 'test-password')
        student = User.objects.create_user('student', 'student@example.test')
        day = timezone.localdate() - timedelta(days=2)
        rows = []
        for resort in (resort_a, resort_b):
            group = ReservationGroup.objects.create(client=tenant, campus=campus, user=student, name=f'訂單{resort.pk}')
            reservation = Reservation.objects.create(group=group, resort=resort, status='completed', number_of_people=1, course_fee=100)
            rows.append((group, reservation, resort_b if resort == resort_a else resort_a))

        for _ in range(8):
            barrier = threading.Barrier(2)
            errors = []

            def swap(group, reservation, target):
                try:
                    barrier.wait(timeout=10)
                    correct_completed_resort(group.pk, reservation.pk, target.pk, tenant=tenant, actor=actor, reason='互換')
                except Exception as exc:  # noqa: BLE001 - report any failure, including OperationalError 1213
                    errors.append(repr(exc))
                finally:
                    connections.close_all()

            threads = [threading.Thread(target=swap, args=row) for row in rows]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
            self.assertEqual(errors, [])
            # Next round swaps them back: each order now sits at the other's former target.
            rows = [
                (rows[0][0], rows[0][1], rows[1][2]),
                (rows[1][0], rows[1][1], rows[0][2]),
            ]
