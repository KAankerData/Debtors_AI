"""Per-request team scope. Fail-closed, exactly as in Stock AI.

Anonymous or team-less users get no team, so every team-owned query returns nothing
rather than everything.
"""

from .tenancy import (
    clear_current_actor, clear_current_team, set_current_actor, set_current_team,
)


class CurrentTeamMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        team_id = user.team_id if (user is not None and user.is_authenticated) else None
        if team_id:
            set_current_team(team_id)
            set_current_actor(user.get_username())
        else:
            clear_current_team()
            clear_current_actor()
        try:
            return self.get_response(request)
        finally:
            # Cleared in a `finally`, so anything running AFTER the response (a test's
            # own ORM queries, for instance) sees no team. Re-assert it there.
            clear_current_team()
            clear_current_actor()
