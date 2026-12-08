"""Téléchargement des données nécessaires au job d'agrégation journalier."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

RACINE = Path(__file__).resolve().parents[1]
SCRIPT = RACINE / "scripts" / "deploy" / "telecharger_agregation.py"


def _module():
    if str(RACINE) not in sys.path:
        sys.path.insert(0, str(RACINE))
    spec = importlib.util.spec_from_file_location("telecharger_agregation", SCRIPT)
    assert spec and spec.loader
    charge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(charge)
    return charge


def test_motifs_couvrent_le_jour_les_references_et_l_historique():
    module = _module()

    motifs = module.motifs("2026-11-20")

    assert motifs == [
        "curated/bgp_elements/date=2026-11-20/collector=*/**",
        "curated/rib_snapshots/date=2026-11-20/collector=*/**",
        "reference/**",
        "analytics/metric_coverage/**",
        "analytics/metric_visibility/**",
        "analytics/events/*.parquet",
        "analytics/incidents/*.parquet",
    ]
    assert not any("stable_pairs" in motif for motif in motifs)  # géré par etape_detect


def test_telechargement_nettoie_les_metadonnées_hf(tmp_path, monkeypatch):
    module = _module()
    appels: list[dict] = []

    def faux_snapshot(**kwargs):
        appels.append(kwargs)
        cache = tmp_path / ".cache" / "huggingface"
        cache.mkdir(parents=True)
        (cache / "metadata").write_text("x", encoding="utf-8")

    faux_module = types.ModuleType("huggingface_hub")
    faux_module.snapshot_download = faux_snapshot  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "huggingface_hub", faux_module)

    mesures = module.telecharger(
        "compte/abrip-data", "2026-11-20", tmp_path, "jeton", max_workers=12
    )

    assert len(appels) == 1
    assert appels[0]["allow_patterns"] == module.motifs("2026-11-20")
    assert appels[0]["repo_id"] == "compte/abrip-data"
    assert appels[0]["repo_type"] == "dataset"
    assert appels[0]["max_workers"] == 12
    assert mesures["max_workers"] == 12
    assert mesures["downloaded_bytes"] == 0
    assert mesures["downloaded_curated_bytes"] == 0
    assert not (tmp_path / ".cache").exists()


def test_telechargement_peut_figer_une_revision(tmp_path, monkeypatch):
    module = _module()
    appels: list[dict] = []

    def faux_snapshot(**kwargs):
        appels.append(kwargs)

    faux_module = types.ModuleType("huggingface_hub")
    faux_module.snapshot_download = faux_snapshot  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "huggingface_hub", faux_module)

    module.telecharger("compte/abrip-data", "2026-11-20", tmp_path, "jeton", revision="a" * 40)

    assert appels[0]["revision"] == "a" * 40


def test_revision_invalide_est_refusee(tmp_path):
    module = _module()

    with pytest.raises(ValueError, match="revision"):
        module.telecharger("compte/abrip-data", "2026-11-20", tmp_path, "jeton", revision="../bad")


def test_telechargement_mesure_les_octets_et_duree(tmp_path, monkeypatch):
    module = _module()

    def faux_snapshot(**_kwargs):
        fichier = tmp_path / "curated" / "part.parquet"
        fichier.parent.mkdir(parents=True)
        fichier.write_bytes(b"parquet-demo")
        reference = tmp_path / "reference" / "asn.parquet"
        reference.parent.mkdir(parents=True)
        reference.write_bytes(b"ref")

    faux_module = types.ModuleType("huggingface_hub")
    faux_module.snapshot_download = faux_snapshot  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "huggingface_hub", faux_module)

    mesures = module.telecharger("compte/abrip-data", "2026-11-20", tmp_path, "jeton")

    assert mesures["downloaded_bytes"] == len(b"parquet-demo") + len(b"ref")
    assert mesures["downloaded_curated_bytes"] == len(b"parquet-demo")
    assert mesures["curated_bytes"] == len(b"parquet-demo")
    assert mesures["duration_seconds"] >= 0


def test_octets_ignores_le_cache_hf(tmp_path):
    module = _module()
    fichier = tmp_path / "curated" / "part.parquet"
    fichier.parent.mkdir(parents=True)
    fichier.write_bytes(b"data")
    cache = tmp_path / ".cache" / "huggingface" / "metadata"
    cache.parent.mkdir(parents=True)
    cache.write_bytes(b"cache")

    assert module._octets_fichiers(tmp_path) == len(b"data")


def test_max_workers_est_borne():
    module = _module()

    for max_workers in (0, 65):
        with pytest.raises(ValueError, match="max_workers"):
            module.telecharger(
                "compte/abrip-data",
                "2026-11-20",
                Path("."),
                "jeton",
                max_workers=max_workers,
            )
