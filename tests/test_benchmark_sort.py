"""Le benchmark de tri compare bien le contenu et reste exécutable de bout en bout."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest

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
    path.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    try:
        con.execute(
            """COPY (
                SELECT '197.1.0.0/24' AS prefix,
                       TIMESTAMP '2026-11-20 00:00:00' AS ts,
                       37100 AS peer_asn,
                       37100 AS origin_asn,
                       'A' AS elem_type,
                       [37100, 174]::INTEGER[] AS as_path_dedup
                UNION ALL
                SELECT '197.0.0.0/24', TIMESTAMP '2026-11-21 00:00:00', 174, 174, 'A', [174, 6453]::INTEGER[]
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
    rapport = tmp_path / "rapport.json"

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
            "--query-samples",
            "2",
            "--query-repeats",
            "2",
            "--report-json",
            str(rapport),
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
    assert "Entrée non triée" in resultat.stdout
    assert "lecture préfixe médiane (ms)" in resultat.stdout
    assert resultat.stdout.count("| oui |") == 3
    assert sorted(p.name for p in sorties.glob("*.parquet")) == [
        "duckdb-reference.parquet",
        "duckdb-regle.parquet",
        "polars-streaming.parquet",
    ]
    mesures = json.loads(rapport.read_text(encoding="utf-8"))
    assert mesures["lecture_prefixe"]["prefixes"] == 2
    assert len(mesures["variantes"]) == 3
    assert all(variante["conforme"] for variante in mesures["variantes"])


def test_suppression_des_sorties_apres_mesure(tmp_path):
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
            "--query-samples",
            "1",
            "--query-repeats",
            "1",
            "--delete-outputs",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert resultat.returncode == 0, resultat.stdout + resultat.stderr
    assert not list(sorties.glob("*.parquet"))
    assert not list(sorties.glob("spill-*"))


def _reglages(**valeurs):
    defauts = {
        "threads": 4,
        "query_samples": 20,
        "query_repeats": 3,
        "memory_limit": "4GB",
        "max_temp_size": "3GiB",
    }
    defauts.update(valeurs)
    return argparse.Namespace(**defauts)


def test_reglages_du_benchmark_bornees():
    module = _module_benchmark()
    module._valider_reglages(_reglages())

    for invalide in (
        _reglages(threads=0),
        _reglages(threads=9),
        _reglages(query_samples=0),
        _reglages(query_samples=101),
        _reglages(query_repeats=0),
        _reglages(query_repeats=11),
        _reglages(memory_limit="4 Go"),
        _reglages(max_temp_size="3G"),
    ):
        with pytest.raises(SystemExit):
            module._valider_reglages(invalide)


def test_taille_fichier_tolere_une_suppression_concurrente(tmp_path):
    module = _module_benchmark()

    assert module._taille_fichier(tmp_path / "disparu.ipc") == 0
    present = tmp_path / "present.ipc"
    present.write_bytes(b"12345")
    assert module._taille_fichier(present) == 5


def test_worker_polars_borne_le_chunk_streaming(monkeypatch, tmp_path):
    module = _module_benchmark()
    entree = tmp_path / "entree"
    _ecrire_partition(entree)
    appels: dict[str, object] = {}

    class LazyFactice:
        def sort(self, colonnes):
            appels["tri"] = colonnes
            return self

        def sink_parquet(self, destination, **reglages):
            appels["sink"] = reglages
            Path(destination).write_bytes(b"x")

    faux_polars = SimpleNamespace(
        Config=SimpleNamespace(
            set_streaming_chunk_size=lambda taille: appels.__setitem__("chunk", taille)
        ),
        scan_parquet=lambda fichiers, **reglages: LazyFactice(),
    )
    monkeypatch.setitem(sys.modules, "polars", faux_polars)
    monkeypatch.setenv("POLARS_OOC_MEMORY_BUDGET_MB", "")

    module._worker_polars(
        str(entree),
        tmp_path / "sortie.parquet",
        '"prefix", "ts"',
        2,
        tmp_path / "spill",
        25_000,
        1024,
    )

    assert appels["chunk"] == 25_000
    assert os.environ["POLARS_OOC_MEMORY_BUDGET_MB"] == "1024"
    assert appels["tri"] == ["prefix", "ts"]
    assert (appels["sink"] or {})["engine"] == "streaming"


def test_empreintes_par_colonne_isolent_la_divergence(tmp_path):
    module = _module_benchmark()
    entree = tmp_path / "entree"
    _ecrire_partition(entree)
    source = module._source_sql(str(entree))
    modifie = (
        "(SELECT prefix, ts, peer_asn + 1 AS peer_asn, origin_asn, elem_type, "
        f"as_path_dedup FROM {source})"
    )

    con = duckdb.connect()
    try:
        avant = module._empreintes_colonnes(con, source)
        apres = module._empreintes_colonnes(con, modifie)
    finally:
        con.close()

    assert set(avant) == {"prefix", "ts", "peer_asn", "origin_asn", "elem_type", "as_path_dedup"}
    assert apres["peer_asn"] != avant["peer_asn"]
    assert apres["prefix"] == avant["prefix"]


def test_polars_preserve_les_colonnes_de_partition(tmp_path):
    racine = tmp_path / "entree"
    partition = racine / "date=2026-11-21" / "collector=rrc19"
    _ecrire_partition(partition)

    resultat = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--input",
            str(racine),
            "--variantes",
            "polars",
            "--query-samples",
            "1",
            "--query-repeats",
            "1",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert resultat.returncode == 0, resultat.stdout + resultat.stderr
    assert "Divergence Polars" not in resultat.stdout
    assert "| oui |" in resultat.stdout


def test_variantes_inconnues_refusees(tmp_path):
    entree = tmp_path / "entree"
    _ecrire_partition(entree)

    resultat = subprocess.run(
        [sys.executable, str(SCRIPT), "--input", str(entree), "--variantes", "inconnu"],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert resultat.returncode != 0
    assert "--variantes" in resultat.stderr


def test_echantillon_de_prefixes_deterministe_et_sans_doublon(tmp_path):
    module = _module_benchmark()
    entree = tmp_path / "entree"
    entree.mkdir()
    con = duckdb.connect()
    try:
        con.execute(
            """COPY (
                SELECT '10.0.' || i || '.0/24' AS prefix,
                       TIMESTAMP '2026-11-20 00:00:00' AS ts,
                       37100 AS peer_asn,
                       37100 AS origin_asn,
                       'A' AS elem_type,
                       [37100, 174]::INTEGER[] AS as_path_dedup
                FROM range(50) r(i)
            ) TO ? (FORMAT PARQUET)""",
            [str(entree / "part-00000.parquet")],
        )
    finally:
        con.close()
    source = module._source_sql(str(entree))

    premier = module._echantillon_prefixes(source, 5)
    second = module._echantillon_prefixes(source, 5)

    assert premier == second
    assert len(premier) == len(set(premier)) == 5
    assert all(prefixe.startswith("10.0.") for prefixe in premier)
