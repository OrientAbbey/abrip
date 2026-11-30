"""Téléchargement des données nécessaires au job d'agrégation journalier."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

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

    module.telecharger("compte/abrip-data", "2026-11-20", tmp_path, "jeton")

    assert len(appels) == 1
    assert appels[0]["allow_patterns"] == module.motifs("2026-11-20")
    assert appels[0]["repo_id"] == "compte/abrip-data"
    assert appels[0]["repo_type"] == "dataset"
    assert not (tmp_path / ".cache").exists()
