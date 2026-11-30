"""Benchmark de la concurrence O5 : tris Polars simultanés sur le même runner."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import polars as pl

from abrip.storage.parquet import write_frame

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "bench" / "benchmark_curation_o5.py"


def _partition(tmp_path: Path) -> Path:
    cible = tmp_path / "bgp_elements" / "date=2026-11-20" / "collector=rrc19"
    for index in range(2):
        write_frame(
            pl.DataFrame(
                {
                    "prefix": [f"10.0.{index}.0/24", f"10.0.{index}.1/24"],
                    "ts": [1_700_000_000_000_000 + index, 1_700_000_001_000_000 + index],
                },
                schema={"prefix": pl.Utf8, "ts": pl.Int64},
            ),
            cible,
            filename=f"part-{index:05d}.parquet",
            replace=False,
        )
    return cible


def _lancer(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *arguments], capture_output=True, text=True, check=False
    )


def test_benchmark_o5_mesure_deux_tris_sans_modifier_l_entree(tmp_path):
    entree = _partition(tmp_path)
    avant = sorted(f.name for f in entree.glob("*.parquet"))
    rapport = tmp_path / "o5.json"

    resultat = _lancer(
        "--input",
        str(entree),
        "--copies",
        "2",
        "--threads",
        "1",
        "--budget-mb",
        "256",
        "--timeout-s",
        "60",
        "--reference-s",
        "1.0",
        "--report-json",
        str(rapport),
    )

    assert resultat.returncode == 0, resultat.stderr + resultat.stdout
    mesures = json.loads(rapport.read_text(encoding="utf-8"))["mesures"]
    assert mesures["lignes_par_worker"] == 4
    assert len(mesures["par_worker"]) == 2
    # La durée est arrondie à 0,01 s : un petit tri peut légitimement afficher 0.0.
    assert mesures["par_worker"][0]["duree_s"] >= 0
    assert mesures["acceleration"] is not None
    assert sorted(f.name for f in entree.glob("*.parquet")) == avant  # liens physiques préservés


def test_benchmark_o5_refuse_un_nombre_de_copies_hors_borne(tmp_path):
    resultat = _lancer("--input", str(_partition(tmp_path)), "--copies", "5")

    assert resultat.returncode != 0
    assert "--copies" in resultat.stderr
