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
colonnes, indépendamment de l'ordre). Il compare aussi les lectures « fiche
préfixe » sur un échantillon déterministe de préfixes réels, baseline non triée
puis variantes triées.

Exemple :

    uv run --locked python scripts/bench/benchmark_sort.py \
        --input .data/curated/bgp_elements/date=2026-11-21/collector=rrc19

Les sorties vont dans `--out-dir` (ou un répertoire temporaire supprimé ensuite).
L'entrée n'est jamais modifiée. Le tri ne doit pas être réactivé avant d'avoir
comparé les résultats sur une vraie partition représentative.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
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
    lecture_prefix_ms: float
    lecture_prefix_p95_ms: float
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
    """Nombre de lignes et empreinte de toutes les colonnes, ordre-indépendants.

    Les colonnes Hive (`date`, `collector`) ne sont pas placées au même endroit
    par DuckDB et Polars : on projette explicitement dans l'ordre alphabétique
    avant de sérialiser chaque ligne, sinon l'empreinte change sans perte de
    données.
    """
    colonnes = [ligne[0] for ligne in con.execute(f"DESCRIBE SELECT * FROM {source}").fetchall()]
    projection = ", ".join(f'"{colonne}"' for colonne in sorted(colonnes))
    lignes, somme = con.execute(
        "SELECT count(*), coalesce(sum(hash(to_json(row_data))::HUGEINT), 0) "
        f"FROM (SELECT {projection} FROM {source}) AS row_data"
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
    return sum(_taille_fichier(f) for f in chemin.rglob("*") if f.is_file())


def _taille_fichier(fichier: Path) -> int:
    """Un fichier de spill peut disparaître entre l'énumération et le stat."""
    try:
        return fichier.stat().st_size
    except OSError:
        return 0


def _taille_dossier_sans_sorties(chemin: Path) -> int:
    """Exclut les fichiers Parquet finaux du volume temporaire."""
    return sum(
        _taille_fichier(fichier)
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


def _worker_polars(
    entree: str,
    destination: Path,
    ordre: str,
    threads: int,
    spill: Path,
    chunk_size: int = 0,
    ooc_budget_mb: int = 0,
) -> None:
    os.environ["POLARS_MAX_THREADS"] = str(threads)
    os.environ["POLARS_OOC_SPILL_DIR"] = str(spill)
    if ooc_budget_mb:
        os.environ["POLARS_OOC_MEMORY_BUDGET_MB"] = str(ooc_budget_mb)
    import polars as pl

    if chunk_size:
        pl.Config.set_streaming_chunk_size(chunk_size)
    fichiers = [str(fichier) for fichier in _fichiers_parquet(entree)]
    colonnes = [c.strip().strip('"') for c in ordre.split(",")]
    debut = time.perf_counter()
    pl.scan_parquet(fichiers, hive_partitioning=True).sort(colonnes).sink_parquet(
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


def _empreintes_colonnes(con: Any, source: str) -> dict[str, int]:
    """Empreinte ordre-indépendante de chaque colonne, pour localiser un écart."""
    colonnes = [ligne[0] for ligne in con.execute(f"DESCRIBE SELECT * FROM {source}").fetchall()]
    return {
        colonne: int(
            con.execute(
                f'SELECT coalesce(sum(hash(to_json("{colonne}"))::HUGEINT), 0) FROM {source}'
            ).fetchone()[0]
        )
        for colonne in colonnes
    }


def _diagnostiquer_divergence(source_reference: str, source_sortie: str, nom: str) -> None:
    """Affiche les colonnes en désaccord, sans jamais exposer les données brutes."""
    import duckdb

    con = duckdb.connect()
    try:
        avant = _empreintes_colonnes(con, source_reference)
        apres = _empreintes_colonnes(con, source_sortie)
        differentes = [colonne for colonne in avant if avant[colonne] != apres.get(colonne)]
        print(
            f"Divergence {nom} : {', '.join(differentes) if differentes else 'empreinte globale'}",
            flush=True,
        )
        types_avant = {
            ligne[0]: ligne[1]
            for ligne in con.execute(f"DESCRIBE SELECT * FROM {source_reference}").fetchall()
        }
        types_apres = {
            ligne[0]: ligne[1]
            for ligne in con.execute(f"DESCRIBE SELECT * FROM {source_sortie}").fetchall()
        }
        for colonne in differentes[:5]:
            print(
                f"  {colonne}: {types_avant.get(colonne)} -> {types_apres.get(colonne)}",
                flush=True,
            )
    finally:
        con.close()


def _echantillon_prefixes(source: str, taille: int) -> list[str]:
    """Échantillon reproductible de préfixes réels, pour mesurer les fiches."""
    import duckdb

    con = duckdb.connect()
    try:
        lignes = con.execute(
            f"""
            SELECT prefix
            FROM (SELECT DISTINCT prefix FROM {source})
            USING SAMPLE reservoir({taille} ROWS) REPEATABLE(42)
            """
        ).fetchall()
    finally:
        con.close()
    prefixes = [str(ligne[0]) for ligne in lignes if ligne[0] is not None]
    if not prefixes:
        raise SystemExit("La partition ne contient aucun préfixe exploitable.")
    return prefixes[:taille]


def _lire_prefixe(con: Any, source: str, prefixe: str) -> tuple[list[tuple], list[tuple]]:
    """Requêtes de la fiche préfixe, limitées aux colonnes de `bgp_elements`."""
    origines = con.execute(
        f"""SELECT origin_asn, count(*) AS announcements, min(ts) AS first_seen,
                   max(ts) AS last_seen, count(DISTINCT peer_asn) AS peers
            FROM {source}
            WHERE prefix = ? AND elem_type = 'A' AND origin_asn IS NOT NULL
            GROUP BY 1 ORDER BY announcements DESC, origin_asn""",
        [prefixe],
    ).fetchall()
    chemins = con.execute(
        f"""SELECT list_aggregate(as_path_dedup, 'string_agg', ' ') AS as_path,
                   count(*) AS observations, count(DISTINCT peer_asn) AS peers
            FROM {source} WHERE prefix = ? AND elem_type = 'A'
            GROUP BY 1 ORDER BY observations DESC, as_path LIMIT 15""",
        [prefixe],
    ).fetchall()
    return origines, chemins


def _lectures_prefixes(
    source: str,
    prefixes: list[str],
    repetitions: int,
    attendu: int | None = None,
) -> tuple[float, float, int]:
    """Médiane, p95 et empreinte des résultats des requêtes « fiche préfixe ».

    Chaque préfixe est lu une fois à chaud avant la mesure, puis toutes les
    mesures sont faites dans la même connexion. Les valeurs ne prétendent pas
    reproduire la latence distante d'un fichier Hugging Face : elles comparent
    les dispositions locales à chaud, ce qui isole l'effet du tri.
    """
    import duckdb

    con = duckdb.connect()
    con.execute("SET threads = 1")
    try:
        for prefixe in prefixes:
            _lire_prefixe(con, source, prefixe)
        mesures: list[float] = []
        empreinteurs = [hashlib.sha256() for _ in range(repetitions)]
        for empreinteur in empreinteurs:
            for prefixe in prefixes:
                debut = time.perf_counter()
                resultat = _lire_prefixe(con, source, prefixe)
                mesures.append((time.perf_counter() - debut) * 1000)
                empreinteur.update(repr((prefixe, resultat)).encode("utf-8"))
                empreinteur.update(b"\0")
        empreinte = int.from_bytes(empreinteurs[0].digest()[:8], "big")
        if any(
            empreinteur.digest() != empreinteurs[0].digest() for empreinteur in empreinteurs[1:]
        ):
            raise SystemExit("Les résultats des lectures varient d'une répétition à l'autre.")
    finally:
        con.close()
    if attendu is not None and empreinte != attendu:
        raise SystemExit("Les requêtes de lecture ne renvoient pas les mêmes résultats.")
    mediane = statistics.median(mesures)
    p95 = (
        statistics.quantiles(mesures, n=20, method="inclusive")[18]
        if len(mesures) >= 2
        else max(mesures)
    )
    return round(mediane, 2), round(p95, 2), empreinte


def _variante_duckdb(
    entree: str,
    destination: Path,
    ordre: str,
    spill: Path,
    reglages: dict[str, str],
    nom: str,
    reference: tuple[int, int],
    prefixes: list[str],
    repetitions: int,
    empreinte_lecture: int,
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
    conforme = (lignes, empreinte) == reference
    if not conforme:
        _diagnostiquer_divergence(_source_sql(entree), _source_sql(str(destination)), nom)
    lecture_mediane, lecture_p95, _ = _lectures_prefixes(
        _source_sql(str(destination)), prefixes, repetitions, empreinte_lecture
    )
    return Resultat(
        variante=nom,
        duree_s=round(duree, 2),
        lignes=lignes,
        empreinte=empreinte,
        octets_sortie=destination.stat().st_size,
        pic_memoire_mo=pic_memoire,
        deverse_mo=round(pic_disque / (1024 * 1024), 1),
        lecture_prefix_ms=lecture_mediane,
        lecture_prefix_p95_ms=lecture_p95,
        conforme=conforme,
    )


def _variante_polars(
    entree: str,
    destination: Path,
    ordre: str,
    spill: Path,
    threads: int,
    nom: str,
    reference: tuple[int, int],
    prefixes: list[str],
    repetitions: int,
    empreinte_lecture: int,
    chunk_size: int = 0,
    ooc_budget_mb: int = 0,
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
        str(chunk_size),
        str(ooc_budget_mb),
    ]
    duree, pic_memoire, pic_disque = _mesurer_processus(commande, spill)
    lignes, empreinte = _empreinte_duckdb(_source_sql(str(destination)))
    conforme = (lignes, empreinte) == reference
    if not conforme:
        _diagnostiquer_divergence(_source_sql(entree), _source_sql(str(destination)), nom)
    lecture_mediane, lecture_p95, _ = _lectures_prefixes(
        _source_sql(str(destination)), prefixes, repetitions, empreinte_lecture
    )
    return Resultat(
        variante=nom,
        duree_s=round(duree, 2),
        lignes=lignes,
        empreinte=empreinte,
        octets_sortie=destination.stat().st_size,
        pic_memoire_mo=pic_memoire,
        deverse_mo=round(pic_disque / (1024 * 1024), 1),
        lecture_prefix_ms=lecture_mediane,
        lecture_prefix_p95_ms=lecture_p95,
        conforme=conforme,
    )


def _valider_reglages(args: argparse.Namespace) -> None:
    if not 1 <= args.threads <= 8:
        raise SystemExit("--threads doit être compris entre 1 et 8")
    if not 1 <= args.query_samples <= 100:
        raise SystemExit("--query-samples doit être compris entre 1 et 100")
    if not 1 <= args.query_repeats <= 10:
        raise SystemExit("--query-repeats doit être compris entre 1 et 10")
    motif = r"\d+(?:\.\d+)?(?:B|KB|MB|GB|TB|KiB|MiB|GiB|TiB)"
    for option, valeur in (
        ("--memory-limit", args.memory_limit),
        ("--max-temp-size", args.max_temp_size),
    ):
        if not re.fullmatch(motif, valeur, re.IGNORECASE):
            raise SystemExit(f"Valeur invalide pour {option} : {valeur!r}")


def _imprimer_resultats(
    resultats: list[Resultat], baseline_ms: float, baseline_p95_ms: float
) -> None:
    print(
        "| variante | durée tri (s) | lignes | sortie (Mo) | pic RAM (Mo) "
        "| pic temporaire (Mo) | lecture préfixe médiane (ms) | p95 (ms) | conforme |"
    )
    print("|---|---:|---:|---:|---:|---:|---:|---:|:---:|")
    print(
        f"| Entrée non triée | — | — | — | n/d | — | {baseline_ms} "
        f"| {baseline_p95_ms} | référence |"
    )
    for resultat in resultats:
        ram = f"{resultat.pic_memoire_mo:.0f}" if resultat.pic_memoire_mo is not None else "n/d"
        print(
            f"| {resultat.variante} | {resultat.duree_s} | {resultat.lignes} "
            f"| {resultat.octets_sortie / (1024 * 1024):.1f} | {ram} "
            f"| {resultat.deverse_mo} | {resultat.lecture_prefix_ms} "
            f"| {resultat.lecture_prefix_p95_ms} "
            f"| {'oui' if resultat.conforme else 'NON'} |"
        )


def _nettoyer_sortie(destination: Path, spill: Path) -> None:
    destination.unlink(missing_ok=True)
    shutil.rmtree(spill, ignore_errors=True)


def _ecrire_rapport(
    chemin: Path,
    entree: Path,
    resultats: list[Resultat],
    baseline: tuple[float, float],
    prefixes: list[str],
    repetitions: int,
    ordre: str,
) -> None:
    import duckdb
    import polars as pl

    rapport = {
        "genere_le": datetime.now(UTC).isoformat(timespec="seconds"),
        "entree": str(entree),
        "octets_entree": sum(f.stat().st_size for f in _fichiers_parquet(str(entree))),
        "ordre": ordre,
        "environnement": {
            "python": platform.python_version(),
            "plateforme": platform.platform(),
            "duckdb": duckdb.__version__,
            "polars": pl.__version__,
        },
        "lecture_prefixe": {
            "mode": "fichiers locaux, cache chaud, une connexion, 1 thread",
            "prefixes": len(prefixes),
            "repetitions": repetitions,
            "entree_non_triee_mediane_ms": baseline[0],
            "entree_non_triee_p95_ms": baseline[1],
        },
        "variantes": [asdict(resultat) for resultat in resultats],
    }
    chemin.parent.mkdir(parents=True, exist_ok=True)
    chemin.write_text(json.dumps(rapport, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Rapport JSON : {chemin}")


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "--_worker-duckdb":
        _, _, entree, destination, ordre, spill, reglages = sys.argv
        _worker_duckdb(entree, Path(destination), ordre, Path(spill), json.loads(reglages))
        return
    if len(sys.argv) > 1 and sys.argv[1] == "--_worker-polars":
        _, _, entree, destination, ordre, threads, spill, chunk, budget = sys.argv
        _worker_polars(
            entree,
            Path(destination),
            ordre,
            int(threads),
            Path(spill),
            int(chunk),
            int(budget),
        )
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
    parser.add_argument(
        "--query-samples",
        type=int,
        default=20,
        help="nombre de préfixes réels utilisés pour mesurer les fiches",
    )
    parser.add_argument(
        "--query-repeats",
        type=int,
        default=3,
        help="nombre de passages sur l'échantillon de préfixes",
    )
    parser.add_argument(
        "--report-json",
        default=None,
        help="écrit aussi les mesures dans un fichier JSON (artefact CI)",
    )
    parser.add_argument(
        "--variantes",
        default="duckdb-reference,duckdb-regle,polars",
        help="variantes à mesurer, séparées par des virgules",
    )
    parser.add_argument(
        "--streaming-chunk-size",
        type=int,
        default=0,
        help="lignes par lot du moteur streaming Polars (0 = réglage automatique)",
    )
    parser.add_argument(
        "--ooc-memory-budget-mb",
        type=int,
        default=0,
        help="budget mémoire out-of-core Polars en Mio (0 = réglage automatique)",
    )
    parser.add_argument(
        "--delete-outputs",
        action="store_true",
        help="supprime chaque Parquet trié après mesure (disque du runner limité)",
    )
    args = parser.parse_args()
    _valider_reglages(args)
    variantes = {nom.strip() for nom in args.variantes.split(",")}
    connues = {"duckdb-reference", "duckdb-regle", "polars"}
    if not variantes or not variantes <= connues:
        parser.error(
            f"--variantes doit contenir une ou plusieurs de : {', '.join(sorted(connues))}"
        )
    if not 0 <= args.streaming_chunk_size <= 1_000_000:
        parser.error("--streaming-chunk-size doit être compris entre 0 et 1 000 000")
    if not 0 <= args.ooc_memory_budget_mb <= 16_384:
        parser.error("--ooc-memory-budget-mb doit être compris entre 0 et 16 384")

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
    sorties = [
        (dossier_sortie / "duckdb-reference.parquet", dossier_sortie / "spill-duckdb-reference"),
        (dossier_sortie / "duckdb-regle.parquet", dossier_sortie / "spill-duckdb-regle"),
        (dossier_sortie / "polars-streaming.parquet", dossier_sortie / "spill-polars"),
    ]
    try:
        print(f"Partition de référence : {entree}")
        source = _source_sql(str(entree))
        reference = _empreinte_duckdb(source)
        prefixes = _echantillon_prefixes(source, args.query_samples)
        print(
            f"Lecture « fiche préfixe » : {len(prefixes)} préfixes, "
            f"{args.query_repeats} passages, cache local chaud"
        )
        baseline_ms, baseline_p95_ms, empreinte_lecture = _lectures_prefixes(
            source, prefixes, args.query_repeats
        )

        if "duckdb-reference" in variantes:
            resultats.append(
                _variante_duckdb(
                    str(entree),
                    sorties[0][0],
                    ordre,
                    sorties[0][1],
                    {"threads": "1", "memory_limit": "1GB"},
                    "DuckDB référence (1 thread, 1 Go)",
                    reference,
                    prefixes,
                    args.query_repeats,
                    empreinte_lecture,
                )
            )
            if args.delete_outputs:
                _nettoyer_sortie(*sorties[0])
        if "duckdb-regle" in variantes:
            resultats.append(
                _variante_duckdb(
                    str(entree),
                    sorties[1][0],
                    ordre,
                    sorties[1][1],
                    {
                        "threads": str(args.threads),
                        "memory_limit": args.memory_limit,
                        "max_temp_directory_size": args.max_temp_size,
                    },
                    f"DuckDB réglé ({args.threads} threads, {args.memory_limit})",
                    reference,
                    prefixes,
                    args.query_repeats,
                    empreinte_lecture,
                )
            )
            if args.delete_outputs:
                _nettoyer_sortie(*sorties[1])
        if "polars" in variantes:
            resultats.append(
                _variante_polars(
                    str(entree),
                    sorties[2][0],
                    ordre,
                    sorties[2][1],
                    args.threads,
                    "Polars streaming (sink_parquet)",
                    reference,
                    prefixes,
                    args.query_repeats,
                    empreinte_lecture,
                    args.streaming_chunk_size,
                    args.ooc_memory_budget_mb,
                )
            )
            if args.delete_outputs:
                _nettoyer_sortie(*sorties[2])
        _imprimer_resultats(resultats, baseline_ms, baseline_p95_ms)
        if not all(resultat.conforme for resultat in resultats):
            raise SystemExit("Une sortie ne contient pas le même contenu que l'entrée.")
        if args.report_json:
            _ecrire_rapport(
                Path(args.report_json).resolve(),
                entree,
                resultats,
                (baseline_ms, baseline_p95_ms),
                prefixes,
                args.query_repeats,
                ordre,
            )
    finally:
        if not args.out_dir:
            shutil.rmtree(dossier_temporaire, ignore_errors=True)


if __name__ == "__main__":
    main()
