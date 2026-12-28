"""(Removed) leaderboard helpers.

The star leaderboards — global, weekly, Ramadan and Friday — were deleted:
they ranked people against each other, and each recorded act paid four Redis
writes for them. Nothing imports this module any more; it is kept as an empty
shell only so an older deployment image that still imports it cannot crash
during a rolling update. Delete it once the current image is live.
"""
