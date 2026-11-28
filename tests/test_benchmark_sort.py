"""Le benchmark de tri compare bien le contenu et reste exécutable de bout en bout."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import duckdb

RACINE = Path(__file__).resolve().parents[1]
SCRIPT = RACINE / "scripts" / "bench" / "benchmark_sort.py"


def _module_benchmark():
    spec = importlib.util.spec_from_file_location("benchmark_sort", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _ecrire_partition(path: Path) -> None:
    path.mkdir(parents=True)
    con = duckdb.connect()
    try:
        con.execute(
            """COPY (
                SELECT '197.1.0.0/24' AS prefix,
                       TIMESTAMP '2026-11-20 00:00:00' AS ts,
                       37100 AS peer_asn
                UNION ALL
                SELECT '197.0.0.0/24', TIMESTAMP '2026-11-21 00:00:00', 174
            ) TO ? (FORMAT PARQUET)""",
            [str(path / "part-00000.parquet")],
        )
    finally:
        con.close()


def test_empreinte_independante_de_l_ordre_et_sensible_aux_autres_colonnes(tmp_path):
    module = _module_benchmark()
    entree = tmp_path / "entree"
    _ecrire_partition(entree)
    source = module._source_sql(str(entree))

    con = duckdb.connect()
    try:
        original = module._empreinte(con, source)
        inverse = module._empreinte(
            con,
            f"(SELECT * FROM {source} ORDER BY peer_asn DESC)",
        )
        modifie = module._empreinte(
            con,
            f"(SELECT prefix, ts, peer_asn + 1 AS peer_asn FROM {source})",
        )
    finally:
        con.close()

    assert original == inverse
    assert original != modifie


def test_benchmark_complet_sur_une_partition_locale(tmp_path):
    entree = tmp_path / "entree"
    _ecrire_partition(entree)
    sorties = tmp_path / "sorties"

    resultat = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--input",
            str(entree),
            "--out-dir",
            str(sorties),
            "--threads",
            "2",
            "--memory-limit",
            "1GB",
            "--max-temp-size",
            "1GiB",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert resultat.returncode == 0, resultat.stdout + resultat.stderr
    assert "DuckDB référence" in resultat.stdout
    assert "DuckDB réglé" in resultat.stdout
    assert "Polars streaming" in resultat.stdout
    assert resultat.stdout.count("| oui |") == 3
    assert sorted(p.name for p in sorties.glob("*.parquet")) == [
        "duckdb-reference.parquet",
        "duckdb-regle.parquet",
        "polars-streaming.parquet",
    ]
