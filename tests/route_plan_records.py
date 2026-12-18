"""Direct readers over a ``RoutePlan``'s record tuples, for tests."""

from __future__ import annotations

from nf_metro.layout.route_plan import RoutePlan
from nf_metro.layout.route_reservations import RealisedRouteReservation


def realised_reservation(
    plan: RoutePlan, reservation_id: object
) -> RealisedRouteReservation | None:
    """The realisation of *reservation_id*, ``None`` for an unrealised canvas claim."""
    for item in plan.realised_reservations:
        if item.reservation_id == reservation_id:
            return item
    return None
