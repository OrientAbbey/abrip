"""Benchmark de tri de partitions BGP : DuckDB (référence, réglé) contre Polars.

Le tri des partitions est désactivé dans le pipeline cloud : il a dépassé le
stockage temporaire du runner sur de vraies données. Ce script compare trois
variantes sur une partition locale :

- DuckDB de référence : 1 thread et 1 Go de mémoire ;
- DuckDB réglé : paramètres définis par les options du script ;
- Polars avec son moteur streaming (`sink_parquet`).

Chaque variante est lancée dans un processus isolé. Le rapport donne la durée,
le pic mémoire, le pic de fichiers temporaires, et vérifie que le contenu de
sortie est identique à l'entrée (nombre de lignes et empreinte de toutes les
colonnes, indépendamment de l'ordre).

Exemple :

    uv run --locked python scripts/bench/benchmark_sort.py \
        --input .data/curated/bgp_elements/date=2026-11-21/collector=rrc19

Les sorties vont dans `--out-dir` (ou un répertoire temporaire supprimé ensuite).
L'entrée n'est jamais modifiée. Le tri ne doit pas être réactivé avant d'avoir
comparé les résultats sur une vraie partition représentative.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

RAPPORT_PREFIX = "ABRIP_BENCH_REPORT="


@dataclass
class Resultat:
    variante: str
    duree_s: float
    lignes: int
    empreinte: int
    octets_sortie: int
    pic_memoire_mo: float | None
    deverse_mo: float
    conforme: bool


def _sql_chaine(valeur: str) -> str:
    """Protège une chaîne utilisée comme valeur littérale DuckDB."""
    return "'" + valeur.replace("'", "''") + "'"


def _fichiers_parquet(entree: str) -> list[Path]:
    """Fichier unique ou tous les Parquet d'un dossier (collecteurs inclus)."""
    chemin = Path(entree)
    if not chemin.exists():
        raise SystemExit(f"Entrée Parquet introuvable : {chemin}")
    if chemin.is_file():
        return [chemin]
    fragments = sorted(chemin.rglob("*.parquet"))
    if not fragments:
        raise SystemExit(f"Aucun Parquet dans {chemin}")
    return fragments


def _source_sql(entree: str) -> str:
    liste = ", ".join(_sql_chaine(f.as_posix()) for f in _fichiers_parquet(entree))
    return f"read_parquet([{liste}], union_by_name = true)"


def _empreinte(con: Any, source: str) -> tuple[int, int]:
    """Nombre de lignes et empreinte de toutes les colonnes, ordre-indépendants."""
    lignes, somme = con.execute(
        "SELECT count(*), coalesce(sum(hash(to_json(row_data))::HUGEINT), 0) "
        f"FROM (SELECT * FROM {source}) AS row_data"
    ).fetchone()
    return int(lignes), int(somme)


def _pic_memoire_mo() -> float | None:
    """Pic RSS dans le worker isolé, par les API natives disponibles."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class CompteursMemoire(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        compteurs = CompteursMemoire()
        compteurs.cb = ctypes.sizeof(compteurs)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(CompteursMemoire),
            wintypes.DWORD,
        ]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        ok = psapi.GetProcessMemoryInfo(
            kernel32.GetCurrentProcess(), ctypes.byref(compteurs), compteurs.cb
        )
        return compteurs.PeakWorkingSetSize / (1024 * 1024) if ok else None

    try:
        import resource
    except ImportError:
        return None
    valeur = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # Linux renvoie des kibioctets, macOS des octets.
    return valeur / 1024 if sys.platform != "darwin" else valeur / (1024 * 1024)


def _taille_dossier(chemin: Path) -> int:
    if not chemin.exists():
        return 0
    return sum(f.stat().st_size for f in chemin.rglob("*") if f.is_file())


def _taille_dossier_sans_sorties(chemin: Path) -> int:
    """Exclut les fichiers Parquet finaux du volume temporaire."""
    return sum(
        fichier.stat().st_size
        for fichier in chemin.rglob("*")
        if fichier.is_file() and fichier.suffix != ".parquet"
    )


def _mesurer_processus(commande: list[str], spill: Path) -> tuple[float, float | None, int]:
    """Exécute un worker et relève sa durée, sa mémoire et le pic disque temporaire."""
    with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as sortie:
        processus = subprocess.Popen(commande, stdout=sortie, stderr=sortie)
        pic_disque = 0
        while processus.poll() is None:
            pic_disque = max(pic_disque, _taille_dossier_sans_sorties(spill))
            time.sleep(0.1)
        code = processus.wait()
        pic_disque = max(pic_disque, _taille_dossier_sans_sorties(spill))
        sortie.seek(0)
        lignes_sortie = sortie.read().splitlines()
    if code:
        sys.stderr.write("\n".join(lignes_sortie) + "\n")
        raise RuntimeError(f"Échec du worker {commande[1]} (code {code})")
    rapport = next(
        (
            ligne[len(RAPPORT_PREFIX) :]
            for ligne in lignes_sortie
            if ligne.startswith(RAPPORT_PREFIX)
        ),
        None,
    )
    if rapport is None:
        raise RuntimeError("Le worker n'a pas fourni son rapport de mesure")
    mesures = json.loads(rapport)
    return float(mesures["duree_s"]), mesures["pic_memoire_mo"], pic_disque


def _rapport_worker(debut: float) -> None:
    print(
        RAPPORT_PREFIX
        + json.dumps({"duree_s": time.perf_counter() - debut, "pic_memoire_mo": _pic_memoire_mo()}),
        flush=True,
    )


def _worker_duckdb(
    entree: str, destination: Path, ordre: str, spill: Path, reglages: dict[str, str]
) -> None:
    import duckdb

    debut = time.perf_counter()
    con = duckdb.connect()
    try:
        con.execute(f"SET temp_directory = {_sql_chaine(spill.as_posix())}")
        con.execute("SET preserve_insertion_order = false")
        for nom, valeur in reglages.items():
            if nom not in {"threads", "memory_limit", "max_temp_directory_size"}:
                raise ValueError(f"Réglage DuckDB non autorisé : {nom}")
            con.execute(f"SET {nom} = {_sql_chaine(valeur)}")
        con.execute(
            f"COPY (SELECT * FROM {_source_sql(entree)} ORDER BY {ordre}) "
            f"TO {_sql_chaine(destination.as_posix())} "
            "(FORMAT PARQUET, COMPRESSION ZSTD, ROW_GROUP_SIZE 100000)"
        )
    finally:
        con.close()
    _rapport_worker(debut)


def _worker_polars(entree: str, destination: Path, ordre: str, threads: int, spill: Path) -> None:
    os.environ["POLARS_MAX_THREADS"] = str(threads)
    os.environ["POLARS_OOC_SPILL_DIR"] = str(spill)
    import polars as pl

    fichiers = [str(fichier) for fichier in _fichiers_parquet(entree)]
    colonnes = [c.strip().strip('"') for c in ordre.split(",")]
    debut = time.perf_counter()
    pl.scan_parquet(fichiers).sort(colonnes).sink_parquet(
        destination, compression="zstd", engine="streaming"
    )
    _rapport_worker(debut)


def _empreinte_duckdb(source: str) -> tuple[int, int]:
    import duckdb

    con = duckdb.connect()
    try:
        return _empreinte(con, source)
    finally:
        con.close()


def _variante_duckdb(
    entree: str, destination: Path, ordre: str, spill: Path, reglages: dict[str, str], nom: str
) -> Resultat:
    destination.unlink(missing_ok=True)
    spill.mkdir(parents=True, exist_ok=True)
    commande = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--_worker-duckdb",
        entree,
        str(destination),
        ordre,
        str(spill),
        json.dumps(reglages),
    ]
    duree, pic_memoire, pic_disque = _mesurer_processus(commande, spill)
    lignes, empreinte = _empreinte_duckdb(_source_sql(str(destination)))
    lignes_source, empreinte_source = _empreinte_duckdb(_source_sql(entree))
    return Resultat(
        variante=nom,
        duree_s=round(duree, 2),
        lignes=lignes,
        empreinte=empreinte,
        octets_sortie=destination.stat().st_size,
        pic_memoire_mo=pic_memoire,
        deverse_mo=round(pic_disque / (1024 * 1024), 1),
        conforme=(lignes, empreinte) == (lignes_source, empreinte_source),
    )


def _variante_polars(
    entree: str, destination: Path, ordre: str, spill: Path, threads: int, nom: str
) -> Resultat:
    destination.unlink(missing_ok=True)
    spill.mkdir(parents=True, exist_ok=True)
    commande = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--_worker-polars",
        entree,
        str(destination),
        ordre,
        str(threads),
        str(spill),
    ]
    duree, pic_memoire, pic_disque = _mesurer_processus(commande, spill)
    lignes, empreinte = _empreinte_duckdb(_source_sql(str(destination)))
    lignes_source, empreinte_source = _empreinte_duckdb(_source_sql(entree))
    return Resultat(
        variante=nom,
        duree_s=round(duree, 2),
        lignes=lignes,
        empreinte=empreinte,
        octets_sortie=destination.stat().st_size,
        pic_memoire_mo=pic_memoire,
        deverse_mo=round(pic_disque / (1024 * 1024), 1),
        conforme=(lignes, empreinte) == (lignes_source, empreinte_source),
    )


def _valider_reglages(args: argparse.Namespace) -> None:
    if args.threads < 1:
        raise SystemExit("--threads doit être supérieur ou égal à 1")
    motif = r"\d+(?:\.\d+)?(?:B|KB|MB|GB|TB|KiB|MiB|GiB|TiB)"
    for option, valeur in (
        ("--memory-limit", args.memory_limit),
        ("--max-temp-size", args.max_temp_size),
    ):
        if not re.fullmatch(motif, valeur, re.IGNORECASE):
            raise SystemExit(f"Valeur invalide pour {option} : {valeur!r}")


def _imprimer_resultats(resultats: list[Resultat]) -> None:
    print(
        "| variante | durée (s) | lignes | sortie (Mo) | pic RAM (Mo) "
        "| pic temporaire (Mo) | conforme |"
    )
    print("|---|---:|---:|---:|---:|---:|:---:|")
    for resultat in resultats:
        ram = f"{resultat.pic_memoire_mo:.0f}" if resultat.pic_memoire_mo is not None else "n/d"
        print(
            f"| {resultat.variante} | {resultat.duree_s} | {resultat.lignes} "
            f"| {resultat.octets_sortie / (1024 * 1024):.1f} | {ram} "
            f"| {resultat.deverse_mo} | {'oui' if resultat.conforme else 'NON'} |"
        )


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "--_worker-duckdb":
        _, _, entree, destination, ordre, spill, reglages = sys.argv
        _worker_duckdb(entree, Path(destination), ordre, Path(spill), json.loads(reglages))
        return
    if len(sys.argv) > 1 and sys.argv[1] == "--_worker-polars":
        _, _, entree, destination, ordre, threads, spill = sys.argv
        _worker_polars(entree, Path(destination), ordre, int(threads), Path(spill))
        return

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, help="dossier ou fichier Parquet local")
    parser.add_argument(
        "--key", default="prefix,ts", help="colonnes de tri, séparées par des virgules"
    )
    parser.add_argument("--out-dir", default=None)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--memory-limit", default="4GB")
    parser.add_argument("--max-temp-size", default="10GiB")
    args = parser.parse_args()
    _valider_reglages(args)

    colonnes = [colonne.strip() for colonne in args.key.split(",")]
    if not colonnes or any(
        not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", colonne) for colonne in colonnes
    ):
        parser.error("--key doit contenir des noms de colonnes valides séparés par des virgules")
    ordre = ", ".join(f'"{colonne}"' for colonne in colonnes)

    entree = Path(args.input).resolve()
    if not entree.exists():
        parser.error(f"Entrée Parquet introuvable : {entree}")
    dossier_temporaire = Path(tempfile.mkdtemp(prefix="abrip-bench-"))
    dossier_sortie = Path(args.out_dir).resolve() if args.out_dir else dossier_temporaire
    if dossier_sortie == entree or entree in dossier_sortie.parents:
        parser.error("--out-dir ne doit pas être le dossier d'entrée ni un sous-dossier")
    dossier_sortie.mkdir(parents=True, exist_ok=True)

    resultats: list[Resultat] = []
    try:
        print(f"Partition de référence : {entree}")
        resultats.append(
            _variante_duckdb(
                str(entree),
                dossier_sortie / "duckdb-reference.parquet",
                ordre,
                dossier_sortie / "spill-duckdb-reference",
                {"threads": "1", "memory_limit": "1GB"},
                "DuckDB référence (1 thread, 1 Go)",
            )
        )
        resultats.append(
            _variante_duckdb(
                str(entree),
                dossier_sortie / "duckdb-regle.parquet",
                ordre,
                dossier_sortie / "spill-duckdb-regle",
                {
                    "threads": str(args.threads),
                    "memory_limit": args.memory_limit,
                    "max_temp_directory_size": args.max_temp_size,
                },
                f"DuckDB réglé ({args.threads} threads, {args.memory_limit})",
            )
        )
        resultats.append(
            _variante_polars(
                str(entree),
                dossier_sortie / "polars-streaming.parquet",
                ordre,
                dossier_sortie / "spill-polars",
                args.threads,
                "Polars streaming (sink_parquet)",
            )
        )
        _imprimer_resultats(resultats)
        if not all(resultat.conforme for resultat in resultats):
            raise SystemExit("Une sortie ne contient pas le même contenu que l'entrée.")
    finally:
        if not args.out_dir:
            shutil.rmtree(dossier_temporaire, ignore_errors=True)


if __name__ == "__main__":
    main()
