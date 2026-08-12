"""Team scoping — the security boundary. Carried over from Stock AI unchanged in spirit.

A thread-local holds the current team id for the request; team-owned models filter to
it and refuse to return anything when no team is set (**fail-closed**). A missing team
context can never leak another team's data.

**Team ids are shared with Stock AI, deliberately.** Debtors does not mint its own
tenants: a team here has the same integer id as the same team over there, because the
destination is one centralized database shared by several Pegasus apps (owner,
2026-08-12). Independent tenant sequences would collide at the merge and there is no
tidy way back. During the standalone phase the API token is what ties the two together —
it is bound to one Stock AI team, and `stocklink.whoami()` reports which.
"""

import threading

from django.db import models

_state = threading.local()


def set_current_team(team_id):
    _state.team_id = team_id
    _state.memo = {}


def get_current_team():
    return getattr(_state, "team_id", None)


def clear_current_team():
    _state.team_id = None
    _state.memo = {}


def scoped_memo():
    """A dict emptied whenever the current team changes, i.e. once per request."""
    memo = getattr(_state, "memo", None)
    if memo is None:
        memo = _state.memo = {}
    return memo


def set_current_actor(name):
    _state.actor = name or None


def get_current_actor():
    return getattr(_state, "actor", None)


def clear_current_actor():
    _state.actor = None


_BYPASS = threading.local()


def bypass_team_scope(enabled=True):
    """Seeding / cross-team admin only. Never in request-handling code."""
    _BYPASS.on = enabled


def _is_bypassed():
    return getattr(_BYPASS, "on", False)


class TeamQuerySet(models.QuerySet):
    def for_current_team(self):
        if _is_bypassed():
            return self
        team_id = get_current_team()
        if team_id is None:
            return self.none()          # fail-closed
        return self.filter(team_id=team_id)


class TeamManager(models.Manager):
    """Default manager: scopes every query to the current team, fail-closed."""

    def get_queryset(self):
        return TeamQuerySet(self.model, using=self._db).for_current_team()


class TeamOwned(models.Model):
    """Abstract base for every team-scoped entity."""

    team = models.ForeignKey(
        "accounts.Team", on_delete=models.CASCADE, related_name="+", db_index=True
    )

    objects = TeamManager()            # scoped (use everywhere in app code)
    all_objects = models.Manager()     # unscoped (seeding, migrations, admin)

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if self.team_id is None:
            team_id = get_current_team()
            if team_id is not None:
                self.team_id = team_id
        super().save(*args, **kwargs)
