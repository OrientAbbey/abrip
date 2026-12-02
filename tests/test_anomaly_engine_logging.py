"""Les marqueurs de détection permettent d'attribuer temps et arrêts mémoire."""

from __future__ import annotations

import logging
from datetime import date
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
    monkeypatch.setattr(engine, "correlate", lambda events, config: [])
    monkeypatch.setattr(engine, "persist_events", lambda *args: 0)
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
