"""Les marqueurs de détection permettent d'attribuer temps et arrêts mémoire."""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any

import polars as pl

from abrip.anomaly import engine
from abrip.anomaly.base import DetectionContext, Detector
from abrip.config import get_settings
from abrip.storage.catalog import Catalog


class _NoopDetector(Detector):
    name = "noop"

    def detect(self, context: DetectionContext) -> list[Any]:
        return []


def test_run_detection_journalise_les_phases_et_le_detecteur(tmp_path, monkeypatch, caplog):
    settings = get_settings().model_copy(deep=True)
    settings.enrichment.dataplane_enabled = False
    context = DetectionContext(
        start=date(2026, 11, 20),
        end=date(2026, 11, 20),
        elements=pl.DataFrame().lazy(),
    )
    monkeypatch.setattr(engine, "build_context", lambda *args, **kwargs: context)
    monkeypatch.setattr(engine, "DETECTORS", {"noop": _NoopDetector})
    monkeypatch.setattr(engine, "correlate_iter", lambda events, config: iter(()))
    monkeypatch.setattr(engine, "persist_events", lambda *args: 0)
    monkeypatch.setattr(engine, "persist_event_frames", lambda *args, **kwargs: 0)
    monkeypatch.setattr(engine, "persist_incidents", lambda *args: None)

    with caplog.at_level(logging.INFO, logger="abrip.anomaly.engine"):
        result = engine.run_detection(
            settings,
            Catalog(tmp_path / "catalog.duckdb"),
            date(2026, 11, 20),
            date(2026, 11, 20),
            detectors=["noop"],
        )

    events = [getattr(record, "event", None) for record in caplog.records]
    assert "detection_context_started" in events
    assert "detection_context_finished" in events
    assert "detector_started" in events
    assert "detector_finished" in events
    assert "detection_correlation_started" in events
    assert "detection_correlation_finished" in events
    assert "detection_persistence_started" in events
    assert "detection_persistence_finished" in events

    detector_finish = next(
        record for record in caplog.records if getattr(record, "event", None) == "detector_finished"
    )
    assert detector_finish.detector == "noop"
    assert detector_finish.status == "ok"
    assert detector_finish.events == 0
    assert detector_finish.duration_seconds >= 0
    detector_start = next(
        record for record in caplog.records if getattr(record, "event", None) == "detector_started"
    )
    assert detector_start.getMessage() == "détecteur démarré: noop"
    assert result["per_detector"] == {"noop": 0}


def test_moas_journalise_les_phases_d_agregation(caplog):
    """Un abandon natif doit laisser la dernière phase MOAS identifiable."""
    from abrip.anomaly.detectors import MoasDetector

    elements = pl.DataFrame(
        {
            "ts": [datetime(2026, 11, 20, 0, 0)] * 4,
            "collector": ["rrc19", "rrc19", "rrc20", "rrc20"],
            "peer_asn": [174, 3356, 174, 6453],
            "elem_type": ["A"] * 4,
            "prefix": ["197.155.64.0/22"] * 4,
            "origin_asn": [37100, 37100, 45090, 45090],
            "as_path_dedup": [[3320, 37100], [3320, 37100], [3356, 45090], [6939, 45090]],
        }
    )
    context = DetectionContext(
        start=date(2026, 11, 20),
        end=date(2026, 11, 20),
        elements=elements.lazy(),
    )

    with caplog.at_level(logging.INFO, logger="abrip.anomaly.detectors"):
        events = MoasDetector({"min_peers_per_origin": 2}).detect(context)

    assert len(events) == 1
    markers = [getattr(record, "event", None) for record in caplog.records]
    assert "moas_multi_prefixes_started" in markers
    assert "moas_multi_prefixes_finished" in markers
    assert "moas_details_started" in markers
    assert "moas_details_finished" in markers
    multi_done = next(
        record
        for record in caplog.records
        if getattr(record, "event", None) == "moas_multi_prefixes_finished"
    )
    details_done = next(
        record
        for record in caplog.records
        if getattr(record, "event", None) == "moas_details_finished"
    )
    assert multi_done.prefixes == 1
    assert details_done.pairs == 2
