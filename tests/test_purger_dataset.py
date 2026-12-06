"""Purge ciblée du dataset HF : sélection par couche, date et run d'incidents."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).parents[1] / "scripts" / "deploy" / "purger_dataset.py"


def _module():
    spec = importlib.util.spec_from_file_location("purger_dataset", _SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FICHIERS = [
    ("raw/rrc19/updates/date=2026-11-20/updates.0000.gz", 100),
    ("raw/rrc19/rib/date=2026-11-20/bview.0800.gz", 200),
    ("curated/bgp_elements/date=2026-11-20/collector=rrc19/part-00000.parquet", 1000),
    ("curated/bgp_elements/date=2026-12-05/collector=rrc19/part-00000.parquet", 2000),
    ("analytics/metric_visibility/date=2026-11-20/part.parquet", 300),
    ("analytics/events/part-00000.parquet", 50),
    ("analytics/incidents/incidents-aaa-00000.parquet", 10),
    ("analytics/incidents/incidents-bbb-00000.parquet", 20),
    ("manifest.json", 5),
]


def test_couche_raw_supprime_aussi_les_fichiers_non_parquet():
    cibles = _module().selectionner(FICHIERS, couche="raw")

    assert [chemin for chemin, _ in cibles] == [
        "raw/rrc19/updates/date=2026-11-20/updates.0000.gz",
        "raw/rrc19/rib/date=2026-11-20/bview.0800.gz",
    ]


def test_avant_supprime_les_partitions_anciennes_de_toutes_les_couches():
    cibles = _module().selectionner(FICHIERS, avant="2026-11-25")

    chemins = {chemin for chemin, _ in cibles}
    assert "curated/bgp_elements/date=2026-11-20/collector=rrc19/part-00000.parquet" in chemins
    assert "analytics/metric_visibility/date=2026-11-20/part.parquet" in chemins
    assert "curated/bgp_elements/date=2026-12-05/collector=rrc19/part-00000.parquet" not in chemins
    # Les tables à plat sans date (= la référence courante) sont conservées.
    assert "analytics/events/part-00000.parquet" not in chemins
    assert "manifest.json" not in chemins


def test_incidents_ne_garde_qu_un_run():
    cibles = _module().selectionner(FICHIERS, incidents_jeton="bbb")

    assert [chemin for chemin, _ in cibles] == ["analytics/incidents/incidents-aaa-00000.parquet"]


def test_les_criteres_se_cumulent():
    cibles = _module().selectionner(FICHIERS, couche="raw", incidents_jeton="aaa")

    chemins = {chemin for chemin, _ in cibles}
    assert "raw/rrc19/updates/date=2026-11-20/updates.0000.gz" in chemins
    assert "analytics/incidents/incidents-bbb-00000.parquet" in chemins
    assert "analytics/incidents/incidents-aaa-00000.parquet" not in chemins


def test_date_invalide_refusee():
    with pytest.raises(ValueError):
        _module().selectionner(FICHIERS, avant="20-11-2026")
