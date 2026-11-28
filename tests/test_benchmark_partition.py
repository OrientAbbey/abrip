"""Téléchargement ciblé d'une partition privée pour le benchmark."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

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


class _ApiSyntaxError404:
    """HfApi minimal : la date demandée est absente, une autre existe."""

    ARBRE: ClassVar[dict[str, list[tuple[str, str]]]] = {
        "": [("README.md", "file"), ("curated", "directory")],
        "curated/": [("curated/bgp_elements", "directory")],
        "curated/bgp_elements/": [("curated/bgp_elements/date=2026-11-20", "directory")],
        "curated/bgp_elements/date=2026-11-20/": [
            ("curated/bgp_elements/date=2026-11-20/collector=rrc19", "directory")
        ],
        "curated/bgp_elements/date=2026-11-20/collector=rrc19/": [
            (
                "curated/bgp_elements/date=2026-11-20/collector=rrc19/part-00000.parquet",
                "file",
            )
        ],
    }

    def __init__(self, token=None):
        self.token = token

    def list_repo_tree(self, **kwargs):
        chemin = kwargs.get("path") or kwargs.get("path_in_repo") or ""
        if "date=2026-11-21" in chemin:

            def absent():
                raise RuntimeError("Entry Not Found")
                yield  # pragma: no cover

            return absent()
        return iter(
            [
                SimpleNamespace(path=chemin_entree, type=type_entree, size=1024)
                for chemin_entree, type_entree in self.ARBRE.get(chemin, [])
            ]
        )

    def whoami(self):
        return {"name": "compte_test"}

    def list_datasets(self, **kwargs):
        return [SimpleNamespace(id="compte_test/abrip-data")]


def test_partition_absente_liste_les_partitions_reelles(monkeypatch):
    module = _module()
    faux_hub = SimpleNamespace(HfApi=_ApiSyntaxError404, hf_hub_download=lambda **kwargs: None)
    monkeypatch.setitem(sys.modules, "huggingface_hub", faux_hub)
    monkeypatch.setenv("HF_TOKEN", "jeton_de_test")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "telecharger_partition_hf.py",
            "--repo",
            "compte/dataset",
            "--date",
            "2026-11-21",
            "--collector",
            "rrc19",
            "--destination",
            "destination",
        ],
    )

    with pytest.raises(SystemExit, match=r"date=2026-11-20/collector=rrc19") as erreur:
        module.main()

    assert "jeton_de_test" not in str(erreur.value)
    assert "datasets visibles : compte_test/abrip-data" in str(erreur.value)
