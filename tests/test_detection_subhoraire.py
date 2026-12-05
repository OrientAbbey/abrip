"""Détecteur d'incidents sub-horaires : pic court puis retour à la normale."""

from __future__ import annotations

import random
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

import polars as pl
from _demo import requires_demo

from abrip.anomaly.base import DetectionContext, confidence_from_peers
from abrip.anomaly.engine import run_detection
from abrip.anomaly.subhour import SubHourWithdrawalDetector
from abrip.config import get_settings
from abrip.models import Event
from abrip.storage.catalog import Catalog

JOUR = datetime(2026, 8, 24, tzinfo=UTC).date()
DEBUT = datetime(2026, 8, 24, 12, 0, tzinfo=UTC).replace(tzinfo=None)

CONFIG = {
    "window_minutes": 15,
    "min_peers": 4,
    "ratio": 3.0,
    "max_duration_minutes": 60,
}


def _elements(scenarios: dict[str, list[int]]) -> pl.LazyFrame:
    rows = []
    for prefix, counts in scenarios.items():
        for index, count in enumerate(counts):
            when = DEBUT + timedelta(minutes=15 * index)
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


def _contexte(scenarios: dict[str, list[int]]) -> DetectionContext:
    return DetectionContext(
        start=JOUR,
        end=JOUR,
        elements=_elements(scenarios),
        asn_country={37100: "ZA"},
        run_id="test-subhour",
    )


def _reference(detector: SubHourWithdrawalDetector, context: DetectionContext) -> list[Event]:
    """Boucle historique, conservée comme oracle d'équivalence (hors production)."""
    window = max(1, int(detector.config.get("window_minutes", 15)))
    min_peers = max(2, int(detector.config.get("min_peers", 6)))
    ratio = max(1.5, float(detector.config.get("ratio", 3.0)))
    max_duration = max(window, int(detector.config.get("max_duration_minutes", 60)))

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


def _empreinte(events: list[Event]) -> list[tuple[Any, ...]]:
    return [
        (
            event.event_id,
            event.prefix,
            tuple(event.asns_involved),
            event.first_seen,
            event.last_seen,
            event.score,
            event.confidence,
            event.evidence,
        )
        for event in events
    ]


def test_vectorisation_equivaut_a_la_boucle_de_reference():
    rng = random.Random(42)
    scenarios: dict[str, list[int]] = {}
    for groupe in range(40):
        prefix = f"198.51.{groupe}.0/24"
        scenarios[prefix] = [rng.choice([0, 1, 2, 5, 8, 12, 20]) for _ in range(12)]
    context = _contexte(scenarios)
    detector = SubHourWithdrawalDetector(CONFIG)

    obtenus = _empreinte(detector.detect(context))
    assert obtenus, "le scénario aléatoire doit produire des incidents (non-vacuité)"
    assert obtenus == _empreinte(_reference(detector, context))


def test_vectorisation_equivaut_sur_origine_nulle_et_donnees_vides():
    detector = SubHourWithdrawalDetector(CONFIG)
    vide = DetectionContext(
        start=JOUR,
        end=JOUR,
        elements=pl.DataFrame(
            {
                "ts": pl.Series([], dtype=pl.Datetime("us")),
                "prefix": pl.Series([], dtype=pl.String),
                "origin_asn": pl.Series([], dtype=pl.UInt32),
                "peer_asn": pl.Series([], dtype=pl.UInt32),
                "elem_type": pl.Series([], dtype=pl.String),
            }
        ).lazy(),
    )
    assert detector.detect(vide) == []

    rows = []
    for index, count in enumerate([1, 9, 1, 1, 9, 1]):
        for peer in range(count):
            rows.append(
                {
                    "ts": DEBUT + timedelta(minutes=15 * index),
                    "prefix": "203.0.113.0/24",
                    "origin_asn": None,
                    "peer_asn": 1000 + peer,
                    "elem_type": "W",
                    "collector": "rrc19",
                }
            )
    contexte = DetectionContext(
        start=JOUR, end=JOUR, elements=pl.DataFrame(rows).lazy(), run_id="nul"
    )
    assert _empreinte(detector.detect(contexte)) == _empreinte(_reference(detector, contexte))


def test_pic_court_est_detecte_une_seule_fois():
    scenarios = {
        "197.1.0.0/24": [1, 8, 1],  # pic puis retour : signalé
        "197.1.1.0/24": [1, 8, 8],  # pas de retour : ignoré
        "197.1.2.0/24": [1, 2, 1],  # moins de 4 peers : ignoré
    }
    events = SubHourWithdrawalDetector(CONFIG).detect(_contexte(scenarios))
    assert len(events) == 1
    event = events[0]
    assert event.detector == "subhour_withdrawal"
    assert event.prefix == "197.1.0.0/24"
    assert event.asns_involved == [37100]
    assert event.first_seen == DEBUT + timedelta(minutes=15)
    assert event.evidence["duration_minutes"] == 15


def test_sans_retour_dans_la_fenetre_aucun_evenement():
    events = SubHourWithdrawalDetector(CONFIG).detect(_contexte({"197.1.0.0/24": [1, 8, 0]}))
    assert events == []


def test_desactive_par_defaut():
    config = get_settings().detection["detectors"]["subhour_withdrawal"]
    assert config["enabled"] is False
    assert config["window_minutes"] == 15


@requires_demo
def test_integration_dans_le_moteur(tmp_path):
    settings = get_settings().model_copy(deep=True)
    settings.detection["detectors"]["subhour_withdrawal"]["enabled"] = True
    resultat = run_detection(
        settings,
        Catalog(tmp_path / "catalog.duckdb"),
        JOUR,
        JOUR,
        detectors=["subhour_withdrawal"],
    )
    assert "subhour_withdrawal" in resultat["per_detector"]
