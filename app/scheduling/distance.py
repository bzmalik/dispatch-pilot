"""Distance estimation for proximity scoring.

Pluggable by design: HaversineProvider is the free, deterministic default
(good enough for scoring — we rank slots, we don't quote ETAs). A
Google Distance Matrix / OpenRouteService provider slots in behind the same
protocol later, with caching at zip-centroid granularity (spec §11).
"""

import math
from typing import Protocol


class DistanceProvider(Protocol):
    def km_between(
        self, a: tuple[float, float] | None, b: tuple[float, float] | None
    ) -> float | None: ...


# DESIGN DECISION: zip-centroid granularity, not street addresses. Proximity
# here only *ranks* technicians — a few km of error almost never flips a
# ranking, and centroids cost nothing while geocoding every address costs an
# API call per request. The spec (§11) plans the same centroid-level caching
# even after a real distance API lands. Static table is fine at pilot scale;
# it becomes a lookup service the day a second metro area exists.
# Approximate centroids for the seeded service area (Chicago north side).
ZIP_CENTROIDS: dict[str, tuple[float, float]] = {
    "60614": (41.9227, -87.6533),
    "60618": (41.9464, -87.7043),
    "60625": (41.9713, -87.7043),
    "60630": (41.9702, -87.7570),
    "60640": (41.9724, -87.6628),
    "60641": (41.9464, -87.7467),
    "60646": (41.9942, -87.7597),
    "60659": (41.9910, -87.7043),
    "60660": (41.9911, -87.6628),
}


def zip_to_latlng(zip_code: str | None) -> tuple[float, float] | None:
    return ZIP_CENTROIDS.get(zip_code or "")


class HaversineProvider:
    def km_between(self, a, b):
        if a is None or b is None:
            return None
        lat1, lng1, lat2, lng2 = map(math.radians, (*a, *b))
        dlat, dlng = lat2 - lat1, lng2 - lng1
        h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
        return 2 * 6371.0 * math.asin(math.sqrt(h))
