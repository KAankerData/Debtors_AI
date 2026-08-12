"""Tenancy and identity for Debtors AI.

`Team` **mirrors** Stock AI's team: same id, same name. Debtors does not invent tenants —
the destination is one centralized database shared by several Pegasus apps, and two
independent team sequences would collide there with no clean way back (see
`accounts/tenancy.py` and the design doc §0 rule 3).

`User` is trimmed compared to Stock AI's: no `home_branch`, no `default_location`, no
`UserLocationAccess`. Those all point at stock tables this service does not have, and a
debtors clerk's working context is an ACCOUNT, not a stock location. The location an
invoice issues from is chosen per invoice, from the list the gateway returns.
"""

from django.contrib.auth.models import AbstractUser
from django.db import models
from django.utils import timezone


class UserRole(models.IntegerChoices):
    """Kept numerically identical to Stock AI's `UserRole` so the two agree at the
    merge — the same rule as every other shared enum: never renumber."""
    VIEWER = 1, "Viewer"
    CLERK = 2, "Clerk"
    MANAGER = 3, "Manager"
    ADMIN = 4, "Admin"


class Team(models.Model):
    """The tenant boundary. Its `id` is the SAME integer Stock AI uses for this team.

    `prices_include_tax` is mirrored from Stock AI rather than owned here: it describes
    how SELLING prices were captured over there, and the stock system is the authority.
    It is refreshed from `/pricing/convention` and is only a local cache — every invoice
    snapshots the value it was raised under anyway, so a stale copy can misprice a new
    invoice but can never restate an old one.
    """
    name = models.CharField(max_length=200, unique=True)
    is_active = models.BooleanField(default=True)
    created_utc = models.DateTimeField(default=timezone.now)
    prices_include_tax = models.BooleanField(default=False)

    def __str__(self):
        return self.name


class User(AbstractUser):
    role = models.IntegerField(choices=UserRole.choices, default=UserRole.VIEWER)
    team = models.ForeignKey(
        Team, on_delete=models.SET_NULL, null=True, blank=True, related_name="users")
    is_super_admin = models.BooleanField(default=False)

    def __str__(self):
        return self.get_full_name() or self.username or self.email

    @property
    def can_view_debtors(self):
        return self.role >= UserRole.VIEWER

    @property
    def can_manage_debtors(self):
        """Raise invoices, receipt payments, credit accounts."""
        return self.role >= UserRole.CLERK

    @property
    def can_write_off(self):
        """A financial credit note against an account is a manager's call."""
        return self.role >= UserRole.MANAGER
