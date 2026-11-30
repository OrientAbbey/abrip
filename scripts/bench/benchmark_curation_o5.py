"""Mesure le coût agrégé de plusieurs tris Polars concurrents (chantier O5).

La partie risquée de la concurrence entre collecteurs n'est pas le parsing mais
le recouvrement de tris ``out-of-core`` : chaque worker a son propre budget
mémoire et son propre répertoire de débordement. Ce benchmark prend une vraie
partition Parquet du dataset, la partage (liens physiques) entre ``--copies``
répertoires, puis lance autant de tris Polars **en parallèle sur le même runner**
avecExactement les réglages de la curation (`sort_partition`, moteur polars).

Il échoue explicitement — avant tout run de curation de plusieurs heures — si :

* un worker échoue ;
* la durée dépasse ``--timeout-s`` ;
* la mémoire cumulée dépasse ``--max-ram-gib`` ;
* le disque temporaire cumulé dépasse ``--max-temp-gib``.

La partition d'entrée n'est jamais modifiée : les workers travaillent dans des
répertoires distincts dont les Parquet sont des liens physiques vers l'entrée.

    uv run --locked python scripts/bench/benchmark_curation_o5.py \\
        --input "$RUNNER_TEMP/partition/curated/bgp_elements/date=.../collector=rrc19" \\
        --copies 2 --reference-s 96.3 --report-json "$RUNNER_TEMP/o5.json"
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

RAPPORT_PREFIX = "ABRIP_O5_REPORT="
PAGE_OCTETS = 4096


def _worker(chemin: Path, fils: int, budget_mio: int) -> dict[str, float | int]:
    """Un tri Polars isolé, avec les variables d'environnement de la curation."""
    os.environ["POLARS_MAX_THREADS"] = str(fils)
    os.environ["POLARS_OOC_MEMORY_BUDGET_MB"] = str(budget_mio)
    from abrip.storage.parquet import sort_partition

    debut = time.perf_counter()
    lignes = sort_partition(chemin, engine="polars", threads=fils)
    return {"duree_s": round(time.perf_counter() - debut, 2), "lignes": lignes}


def _rss_mo(pid: int) -> float | None:
    """RSS d'un processus Linux, en Mio (None hors Linux)."""
    if sys.platform != "linux":
        return None
    try:
        resident = int(Path(f"/proc/{pid}/statm").read_text(encoding="utf-8").split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return resident * PAGE_OCTETS / (1024 * 1024)


def _taille_temporaire(chemin: Path) -> int:
    """Volume de spill et de fichiers temporaires, hors Parquet d'entrée/sortie."""
    if not chemin.exists():
        return 0
    total = 0
    for fichier in chemin.rglob("*"):
        if fichier.is_file() and fichier.suffix != ".parquet":
            # Un fichier de spill peut disparaître pendant la lecture.
            with contextlib.suppress(OSError):
                total += fichier.stat().st_size
    return total


def _preparer_copies(entree: Path, destination: Path, copies: int) -> list[Path]:
    fragments = sorted(entree.glob("*.parquet"))
    if not fragments:
        raise SystemExit(f"Aucun Parquet dans {entree}")
    resultats: list[Path] = []
    for index in range(copies):
        dossier = destination / f"collecteur-{index:02d}"
        dossier.mkdir(parents=True)
        for fragment in fragments:
            cible = dossier / fragment.name
            try:
                os.link(fragment, cible)
            except OSError:  # système de fichiers sans liens physiques
                shutil.copy2(fragment, cible)
        resultats.append(dossier)
    return resultats


def _resultat_worker(chemin: Path) -> dict[str, float | int] | None:
    """Relève le rapport d'un worker terminé, s'il en a écrit un."""
    for ligne in chemin.read_text(encoding="utf-8").splitlines()[::-1]:
        if ligne.startswith(RAPPORT_PREFIX):
            mesures = json.loads(ligne[len(RAPPORT_PREFIX) :])
            return {"duree_s": float(mesures["duree_s"]), "lignes": int(mesures["lignes"])}
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, help="dossier de la partition Parquet à trier")
    parser.add_argument("--copies", type=int, default=2)
    parser.add_argument("--threads", type=int, default=1)
    parser.add_argument("--budget-mb", type=int, default=1024)
    parser.add_argument("--timeout-s", type=int, default=900)
    parser.add_argument("--max-ram-gib", type=float, default=12)
    parser.add_argument("--max-temp-gib", type=float, default=8)
    parser.add_argument("--reference-s", type=float, default=0)
    parser.add_argument("--report-json", default=None)
    args = parser.parse_args()

    if not 2 <= args.copies <= 4:
        parser.error("--copies doit être compris entre 2 et 4")
    if not 1 <= args.threads <= 8:
        parser.error("--threads doit être compris entre 1 et 8")
    if not 128 <= args.budget_mb <= 8192:
        parser.error("--budget-mb doit être compris entre 128 et 8192")
    if args.timeout_s < 30 or args.max_ram_gib <= 0 or args.max_temp_gib <= 0:
        parser.error("limites de temps, RAM et disque invalides")

    entree = Path(args.input).resolve()
    if not entree.is_dir():
        parser.error(f"Partition introuvable : {entree}")
    espace = shutil.disk_usage(entree)
    print(
        f"Partition : {entree} ; {sum(f.stat().st_size for f in entree.glob('*.parquet')) / 1024**2:.0f} Mio ; "
        f"{espace.free / 1024**3:.1f} Gio libres",
        flush=True,
    )

    dossier_travail = Path(tempfile.mkdtemp(prefix="abrip-o5-"))
    journaux = [dossier_travail / f"worker-{index:02d}.log" for index in range(args.copies)]
    try:
        copies = _preparer_copies(entree, dossier_travail, args.copies)
        commandes = [
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "--_worker",
                str(chemin),
                str(args.threads),
                str(args.budget_mb),
            ]
            for chemin in copies
        ]
        processus: list[subprocess.Popen] = []
        debut = time.perf_counter()
        pic_ram = 0.0
        pic_disque = 0
        try:
            for commande, journal in zip(commandes, journaux, strict=True):
                with journal.open("w", encoding="utf-8") as sortie:
                    processus.append(subprocess.Popen(commande, stdout=sortie, stderr=sortie))

            while any(proc.poll() is None for proc in processus):
                ram = sum(rss for rss in (_rss_mo(p.pid) for p in processus) if rss is not None)
                pic_ram = max(pic_ram, ram)
                pic_disque = max(pic_disque, sum(_taille_temporaire(c) for c in copies))
                duree = time.perf_counter() - debut
                if duree > args.timeout_s:
                    raise RuntimeError(
                        f"Timeout après {duree:.0f}s (limite {args.timeout_s}s) — "
                        "concurrence interrompue avant tout run de curation"
                    )
                if pic_ram > args.max_ram_gib * 1024:
                    raise RuntimeError(
                        f"RAM cumulée {pic_ram:.0f} Mio > {args.max_ram_gib:.1f} Gio — "
                        "réduire collector_workers ou le budget Polars"
                    )
                if pic_disque > args.max_temp_gib * 1024**3:
                    raise RuntimeError(
                        f"Disque temporaire {pic_disque / 1024**3:.1f} Gio > "
                        f"{args.max_temp_gib:.1f} Gio — réduire collector_workers"
                    )
                time.sleep(0.2)

            duree_totale = round(time.perf_counter() - debut, 2)
            for proc in processus:
                if proc.returncode:
                    raise RuntimeError(
                        f"Worker en échec (code {proc.returncode}) : "
                        + journaux[processus.index(proc)].read_text(encoding="utf-8")[-2000:]
                    )
        finally:
            for proc in processus:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

        resultats = [_resultat_worker(journal) for journal in journaux]
        if any(resultat is None for resultat in resultats):
            raise RuntimeError("Un worker n'a pas fourni son rapport de mesure")
        lignes = {resultat["lignes"] for resultat in resultats if resultat}
        if len(lignes) != 1:
            raise RuntimeError(f"Les workers ne renvoient pas le même nombre de lignes : {lignes}")
        speedup = (
            round(args.copies * args.reference_s / duree_totale, 2) if args.reference_s else None
        )
        rapport = {
            "genere_le": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "plateforme": platform.platform(),
            "politique": {
                "copies": args.copies,
                "threads_par_worker": args.threads,
                "budget_polars_mio": args.budget_mb,
                "limite_ram_gio": args.max_ram_gib,
                "limite_disque_gio": args.max_temp_gib,
                "timeout_s": args.timeout_s,
            },
            "mesures": {
                "duree_totale_s": duree_totale,
                "pic_ram_mio": round(pic_ram, 1),
                "pic_disque_mio": round(pic_disque / (1024 * 1024), 1),
                "lignes_par_worker": next(iter(lignes)),
                "reference_s": args.reference_s or None,
                "acceleration": speedup,
                "par_worker": resultats,
            },
        }
        print(
            "| workers | durée (s) | pic RAM (Mio) | pic disque (Mio) | accélération |",
            flush=True,
        )
        print(
            f"|---:|---:|---:|---:|---:|\n"
            f"| {args.copies} | {duree_totale} | {pic_ram:.0f} "
            f"| {pic_disque / (1024 * 1024):.0f} | {speedup or 'n/d'} |",
            flush=True,
        )
        if args.report_json:
            cible = Path(args.report_json).resolve()
            cible.parent.mkdir(parents=True, exist_ok=True)
            cible.write_text(json.dumps(rapport, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"Rapport JSON : {cible}", flush=True)
        return 0
    finally:
        shutil.rmtree(dossier_travail, ignore_errors=True)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--_worker":
        _, _, chemin, fils, budget = sys.argv
        mesures = _worker(Path(chemin), int(fils), int(budget))
        print(RAPPORT_PREFIX + json.dumps(mesures), flush=True)
        sys.exit(0)
    sys.exit(main())
