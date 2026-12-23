"""A small in-memory stand-in for ``qdrant_client``, used when the optional extra is not installed.

CI installs only the ``dev`` extra, so without this the semantic-search code is never run there. It
implements just what intake calls; where the real client is installed, the tests use it instead.
"""

from __future__ import annotations

import math
import sys
from types import ModuleType, SimpleNamespace

_STORES: dict[str, dict] = {}


def _matches(payload: dict, flt) -> bool:
    for cond in flt.must if flt else []:
        value = payload.get(cond.key)
        match = cond.match
        if value not in (match.any if hasattr(match, "any") else [match.value]):
            return False
    return True


def _cosine(a, b) -> float:
    norm = math.hypot(*a) * math.hypot(*b)
    return sum(x * y for x, y in zip(a, b, strict=True)) / norm if norm else 0.0


class QdrantClient:
    def __init__(self, path: str):
        self._collections = _STORES.setdefault(path, {})

    def close(self) -> None:
        pass

    def collection_exists(self, name: str) -> bool:
        return name in self._collections

    def create_collection(self, name: str, vectors_config) -> None:
        self._collections[name] = {}

    def upsert(self, name: str, points) -> None:
        for point in points:
            self._collections[name][point.id] = point

    def delete(self, name: str, points_selector) -> None:
        points = self._collections[name]
        ids = getattr(points_selector, "points", None)
        if ids is None:
            flt = points_selector.filter
            ids = [i for i, p in points.items() if _matches(p.payload, flt)]
        for point_id in ids:
            points.pop(point_id, None)

    def scroll(self, name: str, limit: int, offset=None, **_kwargs):
        points = list(self._collections[name].values())
        start = offset or 0
        more = start + limit if start + limit < len(points) else None
        return points[start : start + limit], more

    def query_points(self, name: str, query, limit: int, query_filter=None, **_kwargs):
        scored = [
            SimpleNamespace(id=p.id, payload=p.payload, score=_cosine(query, p.vector))
            for p in self._collections[name].values()
            if _matches(p.payload, query_filter)
        ]
        scored.sort(key=lambda p: p.score, reverse=True)
        return SimpleNamespace(points=scored[:limit])


def install() -> None:
    """Register the stand-in as ``qdrant_client`` unless the real package can be imported."""
    try:
        import qdrant_client  # noqa: F401
    except ImportError:
        module = ModuleType("qdrant_client")
        module.QdrantClient = QdrantClient
        names = (
            "VectorParams",
            "PointStruct",
            "PointIdsList",
            "FilterSelector",
            "Filter",
            "FieldCondition",
            "MatchAny",
            "MatchValue",
        )
        module.models = SimpleNamespace(
            Distance=SimpleNamespace(COSINE="cosine"), **{n: SimpleNamespace for n in names}
        )
        sys.modules["qdrant_client"] = module
