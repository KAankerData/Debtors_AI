"""Stand up a usable Debtors AI: a team, an admin, and a few accounts.

    python manage.py seed_demo

Idempotent — safe to run repeatedly; it only fills in what is missing.

**The team id is taken from Stock AI**, via `whoami` on the configured gateway. That is
not a nicety: team ids are shared between the two systems so the centralized-database
merge does not collide, and a locally-invented tenant would have to be unpicked by hand
later. With no link configured it falls back to team 1 and says so.
"""

from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction

from accounts.models import Team, User, UserRole
from accounts.tenancy import set_current_team
from debtors.models import Customer

D = Decimal

ACCOUNTS = [
    # name, code, terms, credit limit, on hold
    ("Roma Deli", "ROMA", 30, D("25000"), False),
    ("Harbour Bistro", "HARB", 30, D("15000"), False),
    ("Corner Cafe", "CORN", 14, D("5000"), False),
    ("Blue Door Catering", "BLUE", 45, D("40000"), False),
    ("Station Kiosk", "STAT", 7, D("2000"), True),
]


class Command(BaseCommand):
    help = "Seed a team, an admin user and a few customer accounts."

    def add_arguments(self, parser):
        parser.add_argument("--password", default="admin",
                            help="Password for the admin user (default: admin).")

    @transaction.atomic
    def handle(self, *args, **options):
        team_id, team_name = self._team_from_stock()

        team, created = Team.objects.get_or_create(
            id=team_id, defaults={"name": team_name})
        set_current_team(team.id)
        self.stdout.write(
            f"{'Created' if created else 'Using'} team {team.id}: {team.name}")

        user, created = User.objects.get_or_create(
            username="admin",
            defaults={"email": "admin@example.com", "role": UserRole.ADMIN,
                      "team": team, "is_staff": True, "is_superuser": True})
        if created:
            user.set_password(options["password"])
            user.save()
            self.stdout.write(self.style.SUCCESS(
                f"Created admin / {options['password']}"))
        else:
            # Keep the team pointing at the right tenant if the link changed.
            if user.team_id != team.id:
                user.team = team
                user.save(update_fields=["team"])
            self.stdout.write("admin user already exists — left alone")

        made = 0
        for name, code, terms, limit, hold in ACCOUNTS:
            _row, was_new = Customer.objects.get_or_create(
                code=code,
                defaults={"name": name, "payment_terms_days": terms,
                          "credit_limit": limit, "on_hold": hold,
                          "email": f"accounts@{code.lower()}.example",
                          "contact_name": "Accounts"})
            made += 1 if was_new else 0
        self.stdout.write(f"{made} customer account(s) created "
                          f"({Customer.objects.count()} total)")
        self.stdout.write("")
        self.stdout.write("Sign in at http://localhost:8001/  —  admin / "
                          + options["password"])

    def _team_from_stock(self):
        """Mirror Stock AI's team id, or fall back and say so."""
        from stocklink.base import StockError, StockUnavailable, get_gateway

        try:
            info = get_gateway().whoami()
        except (StockError, StockUnavailable, Exception) as exc:  # noqa: BLE001
            self.stdout.write(self.style.WARNING(
                f"Couldn't reach Stock AI to read the team id ({exc}). "
                f"Falling back to team 1 — if that is wrong, fix STOCK_API_TOKEN and "
                f"re-run before entering any data."))
            return 1, "Debtors"
        return info.get("team_id") or 1, info.get("team") or "Debtors"
