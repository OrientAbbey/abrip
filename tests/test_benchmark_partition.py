"""Téléchargement ciblé d'une partition privée pour le benchmark."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

RACINE = Path(__file__).resolve().parents[1]
SCRIPT = RACINE / "scripts" / "bench" / "telecharger_partition_hf.py"
PREFIXE = "curated/bgp_elements/date=2026-11-21/collector=rrc19/"


def _module():
    spec = importlib.util.spec_from_file_location("telecharger_partition_hf", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_filtre_les_parquet_de_la_partition_et_refuse_les_traversées():
    module = _module()
    fichiers = [
        (f"{PREFIXE}part-00001.parquet", 10),
        ("curated/bgp_elements/date=2026-11-21/collector=rrc19/part-00000.parquet", 20),
        (f"{PREFIXE}notes.txt", 5),
        (f"{PREFIXE}.gitattributes", 1),
        (f"{PREFIXE}.cache/part-00002.parquet", 2),
        ("curated/bgp_elements/date=2026-11-20/collector=rrc19/part-00000.parquet", 30),
        ("curated/bgp_elements/date=2026-11-21/collector=rrc19/../secret.parquet", 40),
        ("/etc/passwd", 50),
    ]

    retenus = module._fichiers_partition(fichiers, PREFIXE)

    assert retenus == [
        (f"{PREFIXE}part-00000.parquet", 20),
        (f"{PREFIXE}part-00001.parquet", 10),
    ]


@pytest.mark.parametrize("valeur", ["2026-11-21", "2024-02-29"])
def test_dates_valides(valeur):
    assert _module()._valider_date(valeur) == valeur


@pytest.mark.parametrize("valeur", ["21-11-2026", "2026-13-01", "2026-02-30", "../../etc"])
def test_dates_invalides(valeur):
    with pytest.raises(SystemExit):
        _module()._valider_date(valeur)


@pytest.mark.parametrize("valeur", ["rrc19", "route-views.napafrica", "route_views2"])
def test_collecteurs_valides(valeur):
    assert _module()._valider_collecteur(valeur) == valeur


@pytest.mark.parametrize("valeur", ["", "..", "../rrc19", "rrc19/../../secret", "a b"])
def test_collecteurs_invalides(valeur):
    with pytest.raises(SystemExit):
        _module()._valider_collecteur(valeur)
