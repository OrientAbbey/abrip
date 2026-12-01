"""Orchestration de ``analytics compute`` : étapes observables et sorties inchangées."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import polars as pl

from abrip.analytics.metrics import compute_all, compute_visibility
from abrip.models import BGP_ELEMENTS_SCHEMA, RIB_SNAPSHOT_SCHEMA

DAY = date(2026, 8, 24)


class _Catalog:
    def __init__(self) -> None:
        self.partitions: list[str] = []
        self.finished: tuple[str, str, int] | None = None

    def start_run(self, stage: str, params: dict[str, object]) -> str:
        return "run-test"

    def finish_run(
        self,
        run_id: str,
        status: str,
        rows_in: int,
        rows_out: int,
        duration: float,
        notes: str | None = None,
    ) -> None:
        self.finished = (run_id, status, rows_out)

    def register_partition(
        self, table_name: str, path: str, rows: int, size_bytes: int, run_id: str
    ) -> None:
        self.partitions.append(table_name)


def _settings(tmp_path) -> SimpleNamespace:
    curated = tmp_path / "curated"
    element = {
        "ts": datetime(2026, 8, 24, 12),
        "collector": "rrc19",
        "peer_asn": 174,
        "peer_ip": "196.60.1.1",
        "elem_type": "A",
        "prefix": "197.155.64.0/22",
        "prefix_ip_version": 4,
        "prefix_len": 22,
        "origin_asn": 37100,
        "as_path": [3320, 37100],
        "as_path_dedup": [3320, 37100],
        "as_path_len": 2,
        "has_as_set": False,
        "next_hop": "196.60.1.1",
        "communities": None,
        "med": None,
        "local_pref": None,
        "source_file": "test.gz",
    }
    element_dir = curated / "bgp_elements" / "date=2026-08-24" / "collector=rrc19"
    element_dir.mkdir(parents=True)
    pl.DataFrame([element], schema=BGP_ELEMENTS_SCHEMA).write_parquet(
        element_dir / "part-00000.parquet"
    )

    snapshot = {
        "snapshot_ts": datetime(2026, 8, 24, 12),
        "collector": "rrc19",
        "peer_asn": 174,
        "prefix": "197.155.64.0/22",
        "prefix_ip_version": 4,
        "prefix_len": 22,
        "origin_asn": 37100,
        "as_path_dedup": [3320, 37100],
        "as_path_len": 2,
    }
    snapshot_dir = curated / "rib_snapshots" / "date=2026-08-24" / "collector=rrc19"
    snapshot_dir.mkdir(parents=True)
    pl.DataFrame([snapshot], schema=RIB_SNAPSHOT_SCHEMA).write_parquet(
        snapshot_dir / "part-00000.parquet"
    )

    return SimpleNamespace(
        curated_dir=curated,
        analytics_dir=tmp_path / "analytics",
        reference_dir=tmp_path / "reference",
        collectors=[SimpleNamespace(name="rrc19", role="local")],
        analytics=SimpleNamespace(default_window="1h"),
        etl=SimpleNamespace(sort_memory_limit="256MB"),
    )


def test_compute_all_journalise_les_sous_etapes_et_produit_les_metriques(tmp_path, caplog):
    settings = _settings(tmp_path)
    catalog = _Catalog()
    caplog.set_level(logging.INFO, logger="abrip.analytics.metrics")

    written = compute_all(settings, catalog, DAY, DAY)

    etapes = [
        record.analytics_step
        for record in caplog.records
        if getattr(record, "event", None) == "analytics_step_finished"
    ]
    assert etapes == [
        "churn",
        "aspath",
        "coverage",
        "visibility",
        "upstream",
        "country",
        "rpki_coverage",
        "daily_summaries",
    ]
    assert written["metric_churn_prefix"] == 1
    assert written["metric_churn_asn"] == 1
    assert written["metric_visibility"] == 1
    assert written["metric_aspath"] == 1
    assert written["metric_upstream"] == 1
    assert catalog.finished == ("run-test", "ok", sum(written.values()))
    assert "metric_churn_prefix" in catalog.partitions
    fragments = list(
        (settings.analytics_dir / "metric_churn_prefix" / "date=2026-08-24").glob("*.parquet")
    )
    assert len(fragments) == 1
    assert pl.read_parquet(fragments).height == 1


def test_visibility_decoupee_par_heure_reste_equivalente(tmp_path):
    settings = _settings(tmp_path)
    full = compute_visibility(settings, DAY, DAY)

    chunks = [
        compute_visibility(
            settings,
            DAY,
            DAY,
            ts_from=datetime(2026, 8, 24) + timedelta(hours=hour),
            ts_to=datetime(2026, 8, 24) + timedelta(hours=hour + 1),
        )
        for hour in range(24)
    ]
    sliced = pl.concat([chunk for chunk in chunks if not chunk.is_empty()])

    assert sliced.sort(["snapshot_ts", "prefix"]).equals(
        full.sort(["snapshot_ts", "prefix"])
    )
