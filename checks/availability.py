from datetime import timedelta
from itertools import chain

from .models import Flip


def availability(check, now, days):
    """Calculate availability over monitored time in the trailing window."""
    first = check.pings.order_by("received_at").values_list("received_at", flat=True).first()
    if not first:
        return None
    start = max(first, now - timedelta(days=days))
    prior = check.flips.filter(occurred_at__lt=start).first()
    state = prior.kind if prior else None
    events = check.flips.filter(occurred_at__range=(start, now)).order_by("occurred_at", "id")
    monitored = downtime = timedelta()
    transitions = events.values_list("occurred_at", "kind")
    for end, next_state in chain(transitions, [(now, None)]):
        if state != Flip.Kind.PAUSE:
            monitored += end - start
        if state == Flip.Kind.TIMEOUT:
            downtime += end - start
        state = next_state
        start = end
    if monitored <= timedelta():
        return None
    return {
        "percent": 100 * (1 - downtime / monitored),
        "minutes_down": downtime.total_seconds() / 60,
    }
