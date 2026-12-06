"""Benchmark reproductible de l'index par préfixe dans `correlate` (O7).

Compare le parcours historique (chaque événement filtre tous les buckets) à
l'index `prefix -> buckets` du moteur, sur au moins 10 000 événements générés de
façon déterministe. Les deux voies doivent produire les mêmes incidents.

Usage :
    uv run --locked python scripts/bench/benchmark_correlate.py --events 10000
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import time
from datetime import datetime, timedelta
from typing import Any

from abrip.anomaly import engine
from abrip.anomaly.base import severity_from_score
from abrip.models import Confidence, Event, Incident

BASE = datetime(2026, 11, 20, 0, 0)
CONFIG: dict[str, Any] = {"correlation": {"incident_window_minutes": 60}}


def _events(count: int, seed: int = 11) -> list[Event]:
    rng = random.Random(seed)
    prefixes = [f"198.51.{i % 64}.0/24" for i in range(256)]
    events: list[Event] = []
    for index in range(count):
        prefix = rng.choice(prefixes)
        first = BASE + timedelta(minutes=rng.randrange(24 * 60))
        detector = rng.choice(["moas", "bogon", "rpki_invalid", "churn_spike"])
        score = round(rng.uniform(0.2, 0.9), 3)
        events.append(
            Event(
                event_id=Event.make_id(detector, prefix, [64500 + index % 7], first),
                detector=detector,
                severity=severity_from_score(score),
                score=score,
                confidence=Confidence.MEDIUM,
                first_seen=first,
                last_seen=first + timedelta(minutes=5),
                prefix=prefix,
                asns_involved=[64500 + index % 7],
            )
        )
    return events


def _reference(events: list[Event], config: dict[str, Any]) -> list[Incident]:
    """Parcours historique : chaque événement examine tous les buckets."""
    if not events:
        return []
    minutes = int((config.get("correlation", {}) or {}).get("incident_window_minutes", 60))
    span = timedelta(minutes=minutes)
    buckets: list[tuple[str, list[Event]]] = []
    for event in sorted(events, key=lambda e: (e.prefix or "", e.first_seen)):
        for key, group in buckets:
            if not key.startswith(f"{event.prefix or '-'}|"):
                continue
            if abs(group[0].first_seen - event.first_seen) <= span:
                group.append(event)
                break
        else:
            buckets.append((f"{event.prefix or '-'}|{event.first_seen.isoformat()}", [event]))

    incidents: list[Incident] = []
    for key, group in buckets:
        detectors = sorted({e.detector for e in group})
        base = max(e.score for e in group)
        bonus = min(0.25, 0.08 * (len(detectors) - 1))
        score = min(1.0, base + bonus)
        incidents.append(
            Incident(
                incident_id=hashlib.sha1(key.encode()).hexdigest()[:16],
                prefix=group[0].prefix,
                severity=severity_from_score(score, config),
                score=round(score, 3),
                first_seen=min(e.first_seen for e in group),
                last_seen=max(e.last_seen for e in group),
                event_ids=[e.event_id for e in group],
                detectors=detectors,
                summary=engine._summarise(group, detectors),
            )
        )
    return sorted(incidents, key=lambda i: (-i.score, i.first_seen))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", type=int, default=10_000)
    parser.add_argument("--repeats", type=int, default=2)
    args = parser.parse_args()
    if args.events < 10_000:
        parser.error("au moins 10 000 événements requis")
    events = _events(args.events)

    durees: dict[str, list[float]] = {"reference": [], "indexe": []}
    for _ in range(args.repeats):
        depart = time.perf_counter()
        attendus = _reference(events, CONFIG)
        durees["reference"].append(time.perf_counter() - depart)

        depart = time.perf_counter()
        obtenus = engine.correlate(events, CONFIG)
        durees["indexe"].append(time.perf_counter() - depart)

        assert [i.model_dump() for i in attendus] == [i.model_dump() for i in obtenus]

    reference = sorted(durees["reference"])[len(durees["reference"]) // 2]
    indexe = sorted(durees["indexe"])[len(durees["indexe"]) // 2]
    rapport = {
        "evenements": args.events,
        "incidents": len(obtenus),
        "reference_secondes": round(reference, 4),
        "indexe_secondes": round(indexe, 4),
        "gain": round(reference / indexe, 2) if indexe else None,
    }
    print(json.dumps(rapport, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
