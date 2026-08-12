"""Human document numbers: PREFIX-00001, per team.

Carried over from Stock AI unchanged. Not concurrency-safe under heavy parallel
creation; the unique (team, number) constraint rejects a collision.

Derived from the max existing suffix (not count()+1) so it survives deletions and gaps —
discarding a document then creating another must not reuse a number and trip the
constraint.
"""

import re

from accounts.tenancy import get_current_team


def next_number(model, field, prefix, scope=None):
    team_id = get_current_team()
    qs = model.all_objects.filter(team_id=team_id) if team_id else model.all_objects.all()
    if scope:
        qs = qs.filter(**scope)
    existing = qs.filter(**{f"{field}__startswith": f"{prefix}-"}).values_list(field, flat=True)
    highest = 0
    for value in existing:
        match = re.search(r"(\d+)$", value or "")
        if match:
            highest = max(highest, int(match.group(1)))
    return f"{prefix}-{highest + 1:05d}"
