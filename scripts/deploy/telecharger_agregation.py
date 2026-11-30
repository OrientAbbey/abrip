"""Télécharge dans un runner neuf de quoi agréger une journée curée.

La curation est répartie sur un runner par collecteur : chaque job publie ses
partitions dans le dataset Hugging Face. Le job d'agrégation, lui, doit
retrouver **toutes** les partitions du jour avant analytics, détection,
précalcul et publication. Ce script récupère uniquement :

* ``curated/bgp_elements/date=J/collector=*/**`` ;
* ``curated/rib_snapshots/date=J/collector=*/**`` ;
* ``reference/**`` (filtres RPKI, IRR, AS2Org, anycast) ;
* ``analytics/events/*.parquet`` et ``analytics/incidents/*.parquet``, car la
  détection fusionne avec ces fichiers locaux et les réécrit : sans eux, un
  job journalier écraserait l'historique distant.

Le cache ``analytics/stable_pairs`` est téléchargé séparément par
``etape_detect`` (qui sait aussi reconstruire un jour manquant). Les métadonnées
Hugging Face ``.cache`` sont supprimées avant publication.

    ABRIP_DATA_DIR=.data uv run --with huggingface_hub python \\
        scripts/deploy/telecharger_agregation.py \\
        --repo AbbeyOrient/abrip-data --day 2026-11-20 --destination .data
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
from datetime import date
from pathlib import Path


def motifs(jour: str) -> list[str]:
    """Motifs ``allow_patterns`` limités à une journée et aux référentiels."""
    return [
        f"curated/bgp_elements/date={jour}/collector=*/**",
        f"curated/rib_snapshots/date={jour}/collector=*/**",
        "reference/**",
        "analytics/events/*.parquet",
        "analytics/incidents/*.parquet",
    ]


def telecharger(repo_id: str, jour: str, destination: Path, token: str) -> None:
    """Télécharge les données d'agrégation puis nettoie les métadonnées HF."""
    from huggingface_hub import snapshot_download

    snapshot_download(
        repo_id=repo_id,
        repo_type="dataset",
        local_dir=str(destination),
        allow_patterns=motifs(jour),
        token=token,
    )
    shutil.rmtree(destination / ".cache", ignore_errors=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="identifiant du dataset Hugging Face")
    parser.add_argument("--day", required=True, help="journée AAAA-MM-JJ à agréger")
    parser.add_argument("--destination", required=True, help="répertoire ABRIP_DATA_DIR")
    args = parser.parse_args()

    try:
        date.fromisoformat(args.day)
    except ValueError as exc:
        parser.error(f"--day invalide : {args.day!r} ({exc})")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repo):
        parser.error("--repo doit être un identifiant dataset Hugging Face owner/name")
    token = os.environ.get("HF_TOKEN")
    if not token:
        parser.error("HF_TOKEN doit être défini")

    destination = Path(args.destination).resolve()
    destination.mkdir(parents=True, exist_ok=True)
    telecharger(args.repo, args.day, destination, token)
    print(f"Données d'agrégation téléchargées dans {destination}", flush=True)


if __name__ == "__main__":
    main()
