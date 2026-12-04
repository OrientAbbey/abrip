"""Équivalence des optimisations mémoire du lot 25.

Chaque test compare le nouveau chemin au calcul de référence conservé ici :
une optimisation qui change un événement, un incident ou un ordre doit échouer.
"""

from __future__ import annotations

import hashlib
import random
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Any, cast

import polars as pl
import pytest

from abrip.anomaly import engine
from abrip.anomaly.base import DetectionContext, confidence_from_peers, severity_from_score
from abrip.anomaly.detectors import BogonDetector, VisibilityDropDetector
from abrip.config import get_settings
from abrip.etl.normalize import is_bogon_prefix, is_private_asn
from abrip.models import Confidence, DataplaneVerdict, Event, Incident, Severity
from abrip.storage.catalog import Catalog

BASE = datetime(2026, 11, 20, 0, 0)


def _visibility_reference(
    detector: VisibilityDropDetector, context: DetectionContext
) -> list[Event]:
    """Ancienne implémentation, conservée comme oracle d'équivalence."""
    assert context.rib is not None
    relative_drop = float(detector.config.get("relative_drop", 0.40))
    min_collectors = int(detector.config.get("min_collectors", 2))
    min_baseline = float(detector.config.get("min_baseline_ratio", 0.30))

    rib = detector._active_rib(context)
    totals = rib.group_by(["snapshot_ts", "collector"]).agg(
        peers_total=pl.col("peer_asn").n_unique()
    )
    seen = (
        rib.with_columns(
            (pl.col("collector").cast(pl.Utf8) + "/" + pl.col("peer_asn").cast(pl.Utf8)).alias(
                "vantage"
            )
        )
        .group_by(["snapshot_ts", "prefix"])
        .agg(
            peers_seeing=pl.col("vantage").n_unique(),
            collectors_seeing=pl.col("collector").n_unique(),
            origin_asn=pl.col("origin_asn").mode().first(),
        )
    )
    per_snapshot_total = (
        totals.group_by("snapshot_ts")
        .agg(
            peers_total=pl.col("peers_total").sum(),
            collectors_active=pl.col("collector").n_unique(),
        )
        .collect(engine="streaming")
    )
    if per_snapshot_total.is_empty():
        return []
    expected_collectors = int(cast(Any, per_snapshot_total["collectors_active"].max()) or 0)
    gap_snapshots = set(
        per_snapshot_total.filter(pl.col("collectors_active") < expected_collectors)
        .get_column("snapshot_ts")
        .to_list()
    )

    frame = (
        seen.join(per_snapshot_total.lazy(), on="snapshot_ts", how="left")
        .with_columns((pl.col("peers_seeing") / pl.col("peers_total")).alias("ratio"))
        .select(
            "snapshot_ts",
            "prefix",
            "peers_seeing",
            "collectors_seeing",
            "origin_asn",
            "ratio",
        )
        .collect(engine="streaming")
    )
    if frame.is_empty():
        return []

    candidates: list[dict[str, Any]] = []
    for prefix, group in frame.group_by("prefix"):
        prefix_str = prefix[0] if isinstance(prefix, tuple) else prefix
        rows = group.sort("snapshot_ts").to_dicts()
        usable = [r for r in rows if r["snapshot_ts"] not in gap_snapshots]
        if len(usable) < 3:
            continue
        ratios = [r["ratio"] for r in usable if r["ratio"] is not None]
        baseline = float(cast(Any, pl.Series(ratios).median()) or 0.0)
        if baseline < min_baseline:
            continue
        for row in usable:
            ratio = row["ratio"] or 0.0
            if ratio >= baseline * (1 - relative_drop):
                continue
            if int(row["collectors_seeing"]) > 0 and int(row["collectors_seeing"]) < min_collectors:
                continue
            drop = 1 - (ratio / baseline if baseline else 1)
            candidates.append(
                {
                    "prefix": prefix_str,
                    "snapshot_ts": row["snapshot_ts"],
                    "peers_seeing": int(row["peers_seeing"]),
                    "collectors_seeing": int(row["collectors_seeing"]),
                    "origin_asn": row["origin_asn"],
                    "ratio": ratio,
                    "baseline": baseline,
                    "drop": drop,
                    "excluded_gap_snapshots": len(rows) - len(usable),
                }
            )

    # L'ancienne implémentation triait les candidats avant de créer les
    # événements : l'oracle doit conserver cet ordre pour comparer les listes.
    candidates.sort(key=lambda candidate: (candidate["prefix"], candidate["snapshot_ts"]))

    collector_rows = (
        rib.filter(
            pl.col("prefix").is_in([c["prefix"] for c in candidates])
            & pl.col("snapshot_ts").is_in([c["snapshot_ts"] for c in candidates])
        )
        .group_by(["snapshot_ts", "prefix"])
        .agg(collectors=pl.col("collector").unique())
        .collect(engine="streaming")
    )
    collectors_by_key = {
        (row["snapshot_ts"], row["prefix"]): sorted(set(row["collectors"]))
        for row in collector_rows.iter_rows(named=True)
    }

    events: list[Event] = []
    for candidate in candidates:
        origin = int(candidate["origin_asn"]) if candidate["origin_asn"] is not None else None
        collectors = collectors_by_key.get((candidate["snapshot_ts"], candidate["prefix"]), [])
        ratio = float(candidate["ratio"])
        baseline = float(candidate["baseline"])
        drop = float(candidate["drop"])
        events.append(
            detector.build_event(
                context=context,
                prefix=candidate["prefix"],
                asns=[origin] if origin else [],
                first_seen=candidate["snapshot_ts"],
                last_seen=candidate["snapshot_ts"] + timedelta(hours=8),
                score=min(0.7, 0.3 + drop * 0.5),
                confidence=(
                    Confidence.MEDIUM
                    if int(candidate["collectors_seeing"]) >= min_collectors
                    else Confidence.LOW
                ),
                collectors=collectors,
                evidence={
                    "visibility_ratio": round(ratio, 3),
                    "baseline_ratio": round(baseline, 3),
                    "relative_drop": round(drop, 3),
                    "collectors_seeing": int(candidate["collectors_seeing"]),
                    "collectors_expected": expected_collectors,
                    "excluded_gap_snapshots": int(candidate["excluded_gap_snapshots"]),
                },
                explanation=(
                    f"{candidate['prefix']} n'est plus vu que par {ratio:.0%} des peers contre "
                    f"{baseline:.0%} habituellement (calculé sur les seuls instantanés où "
                    f"tous les collecteurs attendus ont rapporté). Perte de visibilité "
                    f"possible : retrait volontaire, panne, ou simple changement de "
                    f"politique."
                ),
            )
        )
    return events


def _visibility_context() -> DetectionContext:
    rib_rows: list[dict[str, Any]] = []
    peers = {"c1": [65001, 65002], "c2": [65002, 65003]}
    for index, snapshot in enumerate(
        [BASE, BASE + timedelta(hours=1), BASE + timedelta(hours=2), BASE + timedelta(hours=3)]
    ):
        active = ["c1"] if index == 2 else ["c1", "c2"]
        for collector in active:
            for peer in peers[collector]:
                # Le préfixe "bon" est vu par tous ; "chute" perd un collecteur
                # complet à l'instant 1, tout en restant vu par les deux.
                rib_rows.append(
                    {
                        "snapshot_ts": snapshot,
                        "collector": collector,
                        "peer_asn": peer,
                        "prefix": "192.0.2.0/24",
                        "origin_asn": 64500,
                    }
                )
                if index != 1 or (collector, peer) in {("c1", 65001), ("c2", 65002)}:
                    rib_rows.append(
                        {
                            "snapshot_ts": snapshot,
                            "collector": collector,
                            "peer_asn": peer,
                            "prefix": "198.51.100.0/24",
                            "origin_asn": 64500,
                        }
                    )
    elements_rows = [
        {"collector": "c1", "elem_type": "A", "ts": BASE, "prefix": "192.0.2.0/24"},
        {"collector": "c2", "elem_type": "A", "ts": BASE, "prefix": "192.0.2.0/24"},
    ]
    return DetectionContext(
        start=date(2026, 11, 20),
        end=date(2026, 11, 20),
        elements=pl.DataFrame(elements_rows).lazy(),
        rib=pl.DataFrame(rib_rows).lazy(),
        run_id="run-lot25",
        config={},
    )


def test_visibility_drop_equivalent_a_la_reference_et_accents():
    context = _visibility_context()
    detector = VisibilityDropDetector(
        {"relative_drop": 0.40, "min_collectors": 2, "min_baseline_ratio": 0.30}
    )

    reference = _visibility_reference(detector, context)
    detectes = detector.detect(context)

    assert [e.model_dump() for e in reference] == [e.model_dump() for e in detectes]
    assert detectes
    assert "visibilité" in detectes[0].explanation
    assert "visibilit?" not in detectes[0].explanation
    assert detectes[0].evidence["collectors_seeing"] == 2
    assert detectes[0].evidence["excluded_gap_snapshots"] == 1


def test_visibility_drop_partitionnee_equivalente_sur_plusieurs_lots():
    """Plusieurs préfixes, collecteurs et trous : le partitionnement ne change rien."""
    rng = random.Random(20261120)
    snapshots = [BASE + timedelta(minutes=10 * index) for index in range(8)]
    collectors = ["c1", "c2", "c3"]
    prefixes = [f"10.{index}.0.0/16" for index in range(160)]
    rib_rows: list[dict[str, Any]] = []
    for snapshot_index, snapshot in enumerate(snapshots):
        active = [
            collector for collector in collectors if not (snapshot_index == 3 and collector == "c3")
        ]
        for collector in active:
            for prefix_index, prefix in enumerate(prefixes):
                if rng.random() < 0.12:
                    continue
                base_peer = {"c1": 65000, "c2": 65100, "c3": 65200}[collector]
                for offset in range(rng.randint(1, 3)):
                    rib_rows.append(
                        {
                            "snapshot_ts": snapshot,
                            "collector": collector,
                            "peer_asn": base_peer + offset,
                            "prefix": prefix,
                            "origin_asn": 64500 + (prefix_index % 7),
                        }
                    )
    elements_rows = [
        {"collector": collector, "elem_type": "A", "ts": BASE, "prefix": prefixes[0]}
        for collector in collectors
    ]
    context = DetectionContext(
        start=date(2026, 11, 20),
        end=date(2026, 11, 20),
        elements=pl.DataFrame(elements_rows).lazy(),
        rib=pl.DataFrame(rib_rows).lazy(),
        run_id="run-lot25-buckets",
        config={},
    )
    detector = VisibilityDropDetector(
        {"relative_drop": 0.40, "min_collectors": 2, "min_baseline_ratio": 0.30}
    )

    reference = _visibility_reference(detector, context)
    detectes = detector.detect(context)

    assert [e.model_dump() for e in reference] == [e.model_dump() for e in detectes]
    assert len(detectes) > 1
    assert [e.prefix for e in detectes] == sorted(e.prefix or "" for e in detectes)


def _bogon_reference(detector: BogonDetector, context: DetectionContext) -> list[Event]:
    frame = (
        context.elements.filter(pl.col("elem_type") == "A")
        .group_by(["prefix", "origin_asn"])
        .agg(
            peers=pl.col("peer_asn").n_unique(),
            collectors=pl.col("collector").unique(),
            first_seen=pl.col("ts").min(),
            last_seen=pl.col("ts").max(),
        )
        .collect(engine="streaming")
    )
    events: list[Event] = []
    for row in frame.iter_rows(named=True):
        origin = int(row["origin_asn"]) if row["origin_asn"] is not None else None
        reasons: list[str] = []
        if is_bogon_prefix(row["prefix"]):
            reasons.append("préfixe non routable sur l'Internet public")
        if origin is not None and is_private_asn(origin):
            reasons.append(f"AS d'origine réservé ou privé (AS{origin})")
        if not reasons:
            continue
        collectors = sorted(set(row["collectors"]))
        events.append(
            detector.build_event(
                context=context,
                prefix=row["prefix"],
                asns=[origin] if origin else [],
                first_seen=row["first_seen"],
                last_seen=row["last_seen"],
                score=0.5,
                confidence=confidence_from_peers(int(row["peers"]), len(collectors)),
                collectors=collectors,
                evidence={"reasons": reasons, "peers": int(row["peers"])},
                explanation=(
                    f"{row['prefix']} apparaît dans la table de routage publique alors que "
                    f"{' et '.join(reasons)}. Signale généralement une erreur de filtrage "
                    f"chez un opérateur."
                ),
            )
        )
    return events


def test_bogon_recupere_les_memes_collecteurs_sans_liste_globale():
    rows = [
        {
            "collector": collector,
            "elem_type": "A",
            "ts": BASE,
            "prefix": "10.0.0.0/8",
            "origin_asn": 64512,
            "peer_asn": peer,
        }
        for collector, peer in [("c1", 65001), ("c2", 65002), ("c2", 65003)]
    ]
    rows.append(
        {
            "collector": "c3",
            "elem_type": "A",
            "ts": BASE,
            "prefix": "8.8.8.0/24",
            "origin_asn": 64500,
            "peer_asn": 65004,
        }
    )
    context = DetectionContext(
        start=date(2026, 11, 20),
        end=date(2026, 11, 20),
        elements=pl.DataFrame(rows).lazy(),
        run_id="run-lot25",
        config={},
    )
    detector = BogonDetector({})

    reference = _bogon_reference(detector, context)
    detectes = detector.detect(context)

    assert [e.model_dump() for e in reference] == [e.model_dump() for e in detectes]
    assert len(detectes) == 1
    assert detectes[0].collectors == ["c1", "c2"]
    assert detectes[0].event_id == Event.make_id("bogon", "10.0.0.0/8", [64512], BASE)


def _reference_correlate(events: Sequence[Event], config: dict[str, Any]) -> list[Incident]:
    if not events:
        return []
    minutes = int((config.get("correlation", {}) or {}).get("incident_window_minutes", 60))
    span = timedelta(minutes=minutes)
    buckets: dict[str, list[Event]] = {}
    for event in sorted(events, key=lambda e: (e.prefix or "", e.first_seen)):
        placed = False
        for key, group in buckets.items():
            if not key.startswith(f"{event.prefix or '-'}|"):
                continue
            if abs(group[0].first_seen - event.first_seen) <= span:
                group.append(event)
                placed = True
                break
        if not placed:
            buckets[f"{event.prefix or '-'}|{event.first_seen.isoformat()}"] = [event]

    incidents: list[Incident] = []
    for key, group in buckets.items():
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


def _event(prefix: str, offset: int, detector: str, score: float) -> Event:
    first = BASE + timedelta(minutes=offset)
    return Event(
        event_id=Event.make_id(detector, prefix, [64500], first),
        detector=detector,
        severity=severity_from_score(score),
        score=score,
        confidence=Confidence.HIGH,
        first_seen=first,
        last_seen=first + timedelta(minutes=5),
        prefix=prefix,
        asns_involved=[64500],
    )


def test_correlation_equivalente_a_la_reference_multi_prefixes():
    events = [
        _event("192.0.2.0/24", 0, "moas", 0.4),
        _event("192.0.2.0/24", 30, "rpki_invalid", 0.7),
        _event("192.0.2.0/24", 120, "moas", 0.5),
        _event("198.51.100.0/24", 5, "bogon", 0.6),
        _event("198.51.100.0/24", 200, "bogon", 0.6),
    ]
    config = {"correlation": {"incident_window_minutes": 60}}

    reference = _reference_correlate(events, config)
    nouveau = engine.correlate(events, config)

    assert [i.model_dump() for i in reference] == [i.model_dump() for i in nouveau]


def test_ecriture_par_lots_identique_a_events_to_frame(tmp_path):
    events = [
        _event("192.0.2.0/24", 0, "moas", 0.4),
        _event("198.51.100.0/24", 10, "bogon", 0.6),
    ]

    engine.write_event_frames(tmp_path / "frames", events, chunk_rows=1)
    ecrit = pl.read_parquet(sorted((tmp_path / "frames").glob("*.parquet")))
    attendu = engine.events_to_frame(events)

    assert ecrit.schema == attendu.schema
    assert ecrit.sort("event_id").equals(attendu.sort("event_id"))


def test_persistance_priorite_overlay_et_deduplication(tmp_path):
    settings = get_settings().model_copy(update={"data_dir": tmp_path})
    catalog = Catalog(tmp_path / "catalog.duckdb")
    existing = _event("192.0.2.0/24", 0, "moas", 0.5)
    touched = _event("198.51.100.0/24", 10, "bogon", 0.6)
    base_dir = tmp_path / "base"
    engine.write_event_frames(base_dir, [existing, touched])
    assert engine.persist_event_frames(settings, catalog, [base_dir], "run-1") == 2

    updated = existing.model_copy(update={"score": 0.9, "explanation": "mis à jour"})
    added = _event("203.0.113.0/24", 20, "visibility_drop", 0.4)
    overlay = touched.model_copy(update={"dataplane_verdict": DataplaneVerdict.CONTRADICTED})
    new_dir = tmp_path / "new"
    overlay_dir = tmp_path / "overlay"
    engine.write_event_frames(new_dir, [updated, added])
    engine.write_event_frames(overlay_dir, [overlay])

    rows = engine.persist_event_frames(
        settings, catalog, [new_dir], "run-2", overlay_frames=[overlay_dir]
    )

    frame = pl.read_parquet(settings.analytics_dir / "events" / "part-00000.parquet")
    assert rows == frame.height == 3
    by_id = {row["event_id"]: row for row in frame.to_dicts()}
    assert by_id[existing.event_id]["score"] == 0.9
    assert by_id[touched.event_id]["dataplane_verdict"] == overlay.dataplane_verdict.value
    assert added.event_id in by_id
    assert frame["first_seen"].to_list() == sorted(frame["first_seen"].to_list(), reverse=True)


def test_persistance_incidents_par_lots_remplace_l_ancien(tmp_path):
    settings = get_settings().model_copy(update={"data_dir": tmp_path})
    catalog = Catalog(tmp_path / "catalog.duckdb")
    incidents = [
        Incident(
            incident_id=f"inc-{index}",
            prefix="192.0.2.0/24",
            severity=Severity.WATCH,
            score=0.5,
            first_seen=BASE,
            last_seen=BASE,
            event_ids=[f"e-{index}"],
            detectors=["moas"],
            summary="test",
        )
        for index in range(2)
    ]

    assert engine.persist_incidents(settings, catalog, iter(incidents), "run-1") == 2
    assert engine.persist_incidents(settings, catalog, iter(incidents[:1]), "run-2") == 1

    frame = pl.read_parquet(sorted((settings.analytics_dir / "incidents").glob("*.parquet")))
    assert frame.height == 1
    assert frame["incident_id"].to_list() == ["inc-0"]
    row = frame.to_dicts()[0]
    assert row["event_ids"] == ["e-0"]
    assert row["detectors"] == ["moas"]
    assert row["summary"] == "test"


@pytest.mark.parametrize("max_events", [0, 1, 2, 100])
def test_selecteur_enrichissement_reproduit_la_selection(max_events):
    events = [
        _event("192.0.2.0/24", 0, "info", 0.1),
        _event("192.0.2.0/24", 1, "watch-a", 0.4),
        _event("192.0.2.0/24", 2, "critical-a", 0.7),
        _event("192.0.2.0/24", 3, "watch-b", 0.5),
        _event("192.0.2.0/24", 4, "critical-b", 0.8),
    ]
    selector = engine._EnrichmentSelector("watch", max_events)
    selector.add(events)
    selected, ignored = selector.selected()

    order = {Severity.INFO: 0, Severity.WATCH: 1, Severity.CRITICAL: 2}
    eligible = [index for index, event in enumerate(events) if order[event.severity] >= 1]
    expected = eligible
    if max_events > 0 and len(eligible) > max_events:
        prioritized = sorted(eligible, key=lambda i: order[events[i].severity], reverse=True)
        expected = sorted(prioritized[:max_events])

    assert [events.index(event) for event in selected] == expected
    assert ignored == len(eligible) - len(expected)
