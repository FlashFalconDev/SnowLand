from django.core.management.base import BaseCommand

from booking.tasks import auto_cancel_unpaid_reservations


class Command(BaseCommand):
    help = 'Expire unpaid payment holds and release eligible reservations.'

    def handle(self, *args, **options):
        self.stdout.write(auto_cancel_unpaid_reservations())
