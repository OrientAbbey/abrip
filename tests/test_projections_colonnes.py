"""O9 — projections explicites de colonnes.

Chaque consommateur ne doit lire que les colonnes qu'il utilise. Le plan Polars
prouve la projection poussée jusqu'au scan Parquet, et la projection explicite
au début du scan fige le contrat.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any

import polars as pl
import pytest

from abrip.analytics.metrics import (
    _churn_par_collecteur,
    compute_coverage,
    compute_rpki_coverage,
    compute_upstream,
    compute_visibility,
)
from abrip.anomaly.engine import DETECTION_ELEMENT_COLUMNS, build_context
from abrip.models import BGP_ELEMENTS_SCHEMA, RIB_SNAPSHOT_SCHEMA

JOUR = date(2026, 8, 24)


def _elements_row() -> dict[str, Any]:
    return {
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


def _settings(tmp_path: Any) -> SimpleNamespace:
    curated = tmp_path / "curated"
    element_dir = curated / "bgp_elements" / "date=2026-08-24" / "collector=rrc19"
    element_dir.mkdir(parents=True)
    pl.DataFrame([_elements_row()], schema=BGP_ELEMENTS_SCHEMA).write_parquet(
        element_dir / "part-00000.parquet"
    )
    snapshot_dir = curated / "rib_snapshots" / "date=2026-08-24" / "collector=rrc19"
    snapshot_dir.mkdir(parents=True)
    pl.DataFrame(
        [
            {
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
        ],
        schema=RIB_SNAPSHOT_SCHEMA,
    ).write_parquet(snapshot_dir / "part-00000.parquet")
    return SimpleNamespace(
        curated_dir=curated,
        analytics_dir=tmp_path / "analytics",
        reference_dir=tmp_path / "reference",
        collectors=[SimpleNamespace(name="rrc19", role="local")],
        analytics=SimpleNamespace(default_window="1h"),
        etl=SimpleNamespace(sort_memory_limit="256MB", collection_workers=1),
        detection={"detectors": {"moas": {"ignore_stable_origins": False}}},
    )


def _projection(plan: str) -> tuple[int, int]:
    match = re.search(r"PROJECT (\d+)/(\d+) COLUMNS", plan)
    assert match, plan[-800:]
    return int(match.group(1)), int(match.group(2))


REF_ASN = pl.DataFrame(
    {
        "asn": pl.Series([37100], dtype=pl.UInt32),
        "country_iso2": ["ZA"],
        "is_african": [True],
    }
)


def test_detection_ne_lit_que_les_colonnes_utilisees(tmp_path):
    settings = _settings(tmp_path)
    context = build_context(settings, JOUR, JOUR)

    assert context.elements.collect_schema().names() == list(DETECTION_ELEMENT_COLUMNS)
    lu, total = _projection(context.elements.explain())
    assert (lu, total) == (8, 18)


def test_aspath_ne_lit_que_les_colonnes_utilisees(tmp_path):
    from abrip.analytics.metrics import compute_aspath_lazy

    plan = compute_aspath_lazy(_settings(tmp_path), JOUR, JOUR).explain()
    assert _projection(plan) == (8, 18)


def test_churn_ne_lit_que_les_colonnes_utilisees(tmp_path):
    _, _, lazy = next(iter(_churn_par_collecteur(_settings(tmp_path), JOUR, JOUR, "1h", None)))
    assert _projection(lazy.explain()) == (6, 18)


@pytest.mark.parametrize(
    ("nom", "appel", "attendu"),
    [
        ("upstream", lambda s: compute_upstream(s, JOUR, JOUR), (6, 18)),
        (
            "rpki_coverage",
            lambda s: compute_rpki_coverage(s, JOUR, JOUR, pl.DataFrame(), REF_ASN),
            (3, 18),
        ),
        ("coverage", lambda s: compute_coverage(s, JOUR, JOUR, REF_ASN), (1, 18)),
        ("visibility", lambda s: compute_visibility(s, JOUR, JOUR), (6, 9)),
    ],
)
def test_consommateurs_projettent_au_scan(tmp_path, monkeypatch, nom, appel, attendu):
    plans: list[str] = []
    original = pl.LazyFrame.collect

    def capture(self: pl.LazyFrame, *args: Any, **kwargs: Any) -> Any:
        plans.append(self.explain())
        return original(self, *args, **kwargs)

    monkeypatch.setattr(pl.LazyFrame, "collect", capture)
    appel(_settings(tmp_path))

    projections = [_projection(plan) for plan in plans if "Parquet SCAN" in plan]
    assert attendu in projections, (nom, projections)
