"""Shared fixtures.

`set_current_team` is required before touching any team-owned model — scoping is
fail-closed, so without it every query returns nothing and every insert fails on the
team FK.
"""

from decimal import Decimal

import pytest

from accounts.models import Team, User, UserRole
from accounts.tenancy import set_current_team
from stocklink.fake import FakeStockGateway

D = Decimal


@pytest.fixture
def team(db):
    t = Team.objects.create(name="Tony's Roma")
    set_current_team(t.id)
    return t


@pytest.fixture
def stock():
    """The in-memory stock system. Tests never need a live Stock AI."""
    return FakeStockGateway()


@pytest.fixture
def customer(team):
    from debtors.models import Customer

    return Customer.objects.create(
        name="Roma Deli", code="ROMA", payment_terms_days=30)


@pytest.fixture
def clerk(team):
    return User.objects.create_user(
        username="clerk", password="pw", role=UserRole.CLERK, team=team)


@pytest.fixture
def signed_in(client, team, clerk):
    """A signed-in clerk whose requests leave the test's team scope intact.

    `CurrentTeamMiddleware` clears the thread-local in a `finally`, so after any request
    the test's own ORM queries would silently see nothing. Re-assert it after each call.
    """
    client.force_login(clerk)
    for verb in ("get", "post"):
        original = getattr(client, verb)

        def _wrapped(*args, _original=original, **kwargs):
            try:
                return _original(*args, **kwargs)
            finally:
                set_current_team(team.id)
        setattr(client, verb, _wrapped)
    return client
