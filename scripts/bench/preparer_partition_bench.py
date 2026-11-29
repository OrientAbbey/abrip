"""Prépare une partition réelle **bornée** pour le benchmark de tri.

Le pipeline complet d'une journée dépasse le timeout du runner (la curation
traite des dizaines de millions d'éléments à ~18 000 éléments/s). Ce script
cure uniquement une heure de fichiers `updates` d'un collecteur RIPE public,
puis publie le résultat dans le dataset HF privé sous le chemin attendu par
`telecharger_partition_hf.py`.

    uv run --locked --extra bgpkit --with huggingface_hub \
        python scripts/bench/preparer_partition_bench.py \
        --date 2026-11-21 --collector rrc19 --hour 21 \
        --repo AbbeyOrient/abrip-data --destination "$RUNNER_TEMP/partition"

L'échantillon est réel mais partiel : il ne doit jamais être présenté comme
une journée complète dans un rapport de performance.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import time
import urllib.request
from datetime import date
from pathlib import Path

_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_COLLECTEUR = re.compile(r"rrc\d+")


def _urls(jour: str, collecteur: str, heure: int, maximum: int) -> list[str]:
    """URL des fichiers d'updates RIPE, de 5 en 5 minutes, sur une heure."""
    annee, mois = jour[:4], jour[5:7]
    compact = jour.replace("-", "")
    return [
        f"https://data.ris.ripe.net/{collecteur}/{annee}.{mois}/updates.{compact}."
        f"{heure:02d}{minute:02d}.gz"
        for minute in range(0, 60, 5)
    ][:maximum]


def _telecharger(urls: list[str], dossier: Path):
    dossier.mkdir(parents=True, exist_ok=True)
    for url in urls:
        cible = dossier / url.rsplit("/", 1)[-1]
        urllib.request.urlretrieve(url, cible)
        yield cible


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, help="jour UTC (AAAA-MM-JJ)")
    parser.add_argument("--collector", required=True, help="collecteur RIPE (ex. rrc19)")
    parser.add_argument("--hour", type=int, required=True, help="heure UTC (0-23)")
    parser.add_argument("--max-files", type=int, default=12, help="fichiers de 5 min (1-12)")
    parser.add_argument("--repo", required=True, help="dataset Hugging Face cible")
    parser.add_argument("--destination", required=True, help="dossier de travail local")
    args = parser.parse_args()

    try:
        jour = date.fromisoformat(args.date).isoformat()
    except ValueError as exc:
        raise SystemExit(f"Date invalide : {args.date!r}") from exc
    if not _COLLECTEUR.fullmatch(args.collector):
        parser.error("--collecteur doit être un collecteur RIPE rrcN")
    if not 0 <= args.hour <= 23:
        parser.error("--hour doit être compris entre 0 et 23")
    if not 1 <= args.max_files <= 12:
        parser.error("--max-files doit être compris entre 1 et 12")
    if not _REPO.fullmatch(args.repo):
        parser.error("--repo doit être un identifiant owner/name")
    token = os.environ.get("HF_TOKEN")
    if not token:
        parser.error("HF_TOKEN doit être défini")

    from huggingface_hub import HfApi
    from pybgpkit_parser import Parser

    from abrip.etl.mrt_parser import BgpkitParser
    from abrip.etl.normalize import to_element_dict
    from abrip.models import BGP_ELEMENTS_SCHEMA
    from abrip.storage.parquet import ParquetBatchWriter

    moteur = BgpkitParser()
    destination = Path(args.destination).resolve()
    cible = (
        destination / "curated" / "bgp_elements" / f"date={jour}" / f"collector={args.collector}"
    )
    if cible.exists():
        shutil.rmtree(cible)

    with ParquetBatchWriter(cible, BGP_ELEMENTS_SCHEMA, batch_rows=200_000) as writer:
        for chemin in _telecharger(
            _urls(jour, args.collector, args.hour, args.max_files), destination / "mrt"
        ):
            debut = time.perf_counter()
            elements_fichier = 0
            for lot in Parser(url=str(chemin)).iter_tuple_batches(
                list(moteur.FIELDS), moteur.BATCH_SIZE
            ):
                for valeurs in lot:
                    element = to_element_dict(
                        timestamp=valeurs[0],
                        collector=args.collector,
                        peer_asn=valeurs[3],
                        peer_ip=valeurs[2] or "",
                        elem_type=valeurs[1] or "A",
                        prefix=valeurs[4] or "",
                        as_path=valeurs[5],
                        next_hop=valeurs[6],
                        communities=valeurs[7],
                        med=valeurs[8],
                        local_pref=valeurs[9],
                        source_file=chemin.name,
                    )
                    if element is not None:
                        writer.add(element)
                        elements_fichier += 1
            print(
                f"{chemin.name} : {elements_fichier} éléments "
                f"en {time.perf_counter() - debut:.1f}s",
                flush=True,
            )

    if not writer.rows_written:
        raise SystemExit("Aucun élément curationné : échantillon inexploitable.")

    prefixe = f"curated/bgp_elements/date={jour}/collector={args.collector}/"
    api = HfApi(token=token)
    for fichier in sorted(cible.glob("*.parquet")):
        api.upload_file(
            path_or_fileobj=str(fichier),
            path_in_repo=prefixe + fichier.name,
            repo_id=args.repo,
            repo_type="dataset",
        )
    print(
        f"Publié {writer.rows_written} éléments dans {args.repo}/{prefixe}",
        flush=True,
    )


if __name__ == "__main__":
    sys.exit(main())
