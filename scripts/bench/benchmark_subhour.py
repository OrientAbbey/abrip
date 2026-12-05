"""Benchmark reproductible de la vectorisation de `subhour_withdrawal` (O2).

Compare la boucle Python historique (conservée dans les tests comme oracle) à
l'implémentation Polars, sur au moins 10 000 fenêtres de 15 minutes générées de
façon déterministe. Le détecteur reste désactivé en production : ce script ne
mesure que le coût de calcul.

Usage :
    uv run --locked python scripts/bench/benchmark_subhour.py --prefixes 200 --buckets 50
"""

from __future__ import annotations

import argparse
import json
import random
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

import polars as pl

from abrip.anomaly.base import DetectionContext, confidence_from_peers
from abrip.anomaly.subhour import SubHourWithdrawalDetector
from abrip.models import Event

JOUR = date(2026, 8, 24)
DEBUT = datetime(2026, 8, 24, 0, 0)
CONFIG = {
    "window_minutes": 15,
    "min_peers": 6,
    "ratio": 3.0,
    "max_duration_minutes": 60,
}


def _elements(prefixes: int, buckets: int, seed: int = 7) -> pl.LazyFrame:
    rng = random.Random(seed)
    rows: list[dict[str, Any]] = []
    for index in range(prefixes):
        prefix = f"198.51.{index % 256}.{index // 256}.0/24"
        for bucket_index in range(buckets):
            # Majoritairement du bruit, avec des pics occasionnels suivis d'un
            # retour : la proportion d'incidents reste réaliste (rare).
            count = rng.choice([0, 1, 1, 2, 3, 3, 5, 40])
            when = DEBUT + timedelta(minutes=15 * bucket_index)
            for peer in range(count):
                rows.append(
                    {
                        "ts": when,
                        "prefix": prefix,
                        "origin_asn": 37100,
                        "peer_asn": 1000 + peer,
                        "elem_type": "W",
                        "collector": "rrc19",
                    }
                )
    return pl.DataFrame(rows).lazy()


def _reference(context: DetectionContext, config: dict[str, Any]) -> list[Event]:
    """Boucle historique, copiée pour la mesure (l'oracle de test reste dans pytest)."""
    detector = SubHourWithdrawalDetector(config)
    window = max(1, int(config.get("window_minutes", 15)))
    min_peers = max(2, int(config.get("min_peers", 6)))
    ratio = max(1.5, float(config.get("ratio", 3.0)))
    max_duration = max(window, int(config.get("max_duration_minutes", 60)))

    rows = (
        context.elements.filter(pl.col("elem_type") == "W")
        .with_columns(pl.col("ts").dt.truncate(f"{window}m").alias("bucket"))
        .group_by(["prefix", "origin_asn", "bucket"])
        .agg(
            pl.len().alias("withdrawals"),
            pl.col("peer_asn").n_unique().alias("peers"),
        )
        .sort(["prefix", "origin_asn", "bucket"])
        .collect(engine="streaming")
        .to_dicts()
    )
    groups: dict[tuple[str | None, int | None], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        groups[(row["prefix"], row["origin_asn"])].append(row)

    events: list[Event] = []
    for (prefix, asn), group in groups.items():
        for index, row in enumerate(group):
            if row["peers"] < min_peers:
                continue
            baseline = group[index - 1]["withdrawals"] if index else 0
            expected = max(min_peers, int(baseline * ratio))
            if row["withdrawals"] < expected:
                continue
            following = group[index + 1] if index + 1 < len(group) else None
            if following is None:
                continue
            duration = (following["bucket"] - row["bucket"]).total_seconds() / 60
            if duration > max_duration:
                continue
            recovered = following["withdrawals"] <= max(baseline, row["withdrawals"] // 4)
            if not recovered:
                continue
            start = row["bucket"]
            end = min(following["bucket"], start + timedelta(minutes=max_duration))
            events.append(
                detector.build_event(
                    context=context,
                    prefix=prefix,
                    asns=[int(asn)] if asn is not None else [],
                    first_seen=start,
                    last_seen=end,
                    score=min(1.0, 0.35 + 0.5 * row["peers"] / min_peers),
                    confidence=confidence_from_peers(row["peers"]),
                    evidence={
                        "window_minutes": window,
                        "withdrawals": row["withdrawals"],
                        "baseline_withdrawals": baseline,
                        "peers": row["peers"],
                        "duration_minutes": round(duration, 1),
                    },
                    explanation="référence",
                )
            )
    return events


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefixes", type=int, default=200)
    parser.add_argument("--buckets", type=int, default=50)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    buckets_total = args.prefixes * args.buckets
    if buckets_total < 10_000:
        parser.error(f"au moins 10 000 buckets requis (ici {buckets_total})")

    context = DetectionContext(
        start=JOUR, end=JOUR, elements=_elements(args.prefixes, args.buckets)
    )
    detector = SubHourWithdrawalDetector(CONFIG)

    durees: dict[str, list[float]] = {"reference": [], "vectorise": []}
    for _ in range(args.repeats):
        depart = time.perf_counter()
        attendus = _reference(context, CONFIG)
        durees["reference"].append(time.perf_counter() - depart)

        depart = time.perf_counter()
        obtenus = detector.detect(context)
        durees["vectorise"].append(time.perf_counter() - depart)

        assert sorted(e.event_id for e in obtenus) == sorted(e.event_id for e in attendus)

    reference = sorted(durees["reference"])[len(durees["reference"]) // 2]
    vectorise = sorted(durees["vectorise"])[len(durees["vectorise"]) // 2]
    rapport = {
        "buckets": buckets_total,
        "evenements": len(obtenus),
        "reference_secondes": round(reference, 4),
        "vectorise_secondes": round(vectorise, 4),
        "gain": round(reference / vectorise, 2) if vectorise else None,
    }
    print(json.dumps(rapport, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
