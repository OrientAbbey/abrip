"""Inventaire du dataset HF : agrégats par couche, table, jour et run d'incidents."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).parents[1] / "scripts" / "deploy" / "inventorier_dataset.py"


def _module():
    spec = importlib.util.spec_from_file_location("inventorier_dataset", _SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FICHIERS = [
    ("curated/bgp_elements/date=2026-11-20/collector=rrc19/part-00000.parquet", 1000),
    ("curated/bgp_elements/date=2026-11-21/collector=rrc19/part-00000.parquet", 2000),
    ("analytics/events/part-00000.parquet", 500),
    ("analytics/incidents/incidents-aaa-00000.parquet", 300),
    ("analytics/incidents/incidents-aaa-00001.parquet", 300),
    ("analytics/incidents/incidents-bbb-00000.parquet", 100),
    ("analytics/incidents/part-00000.parquet", 50),
    ("reference/ref_asn/part.parquet", 10),
    ("manifest.json", 5),
]


def test_resume_par_couche_table_et_jour():
    rapport = _module().resumer(FICHIERS)

    assert rapport["total_octets"] == sum(taille for _, taille in FICHIERS)
    couches = {e["cle"]: e for e in rapport["par_couche"]}
    assert couches["curated"] == {"cle": "curated", "fichiers": 2, "octets": 3000}
    assert couches["analytics"] == {"cle": "analytics", "fichiers": 5, "octets": 1250}
    assert couches["reference"]["octets"] == 10
    assert couches["autre"]["fichiers"] == 1

    jours = {e["cle"]: e["octets"] for e in rapport["par_jour"]}
    assert jours == {"2026-11-20": 1000, "2026-11-21": 2000}


def test_regroupe_les_fragments_d_incidents_par_run():
    rapport = _module().resumer(FICHIERS)

    runs = {e["cle"]: e for e in rapport["incidents_par_run"]}
    assert runs["aaa"] == {"cle": "aaa", "fichiers": 2, "octets": 600}
    assert runs["bbb"]["octets"] == 100
    assert runs["sans-jeton"]["fichiers"] == 1
    assert rapport["runs_incidents"] == 3


def test_repo_invalide_refuse():
    with pytest.raises(ValueError):
        _module()._validate_repo("pas-un-repo")
