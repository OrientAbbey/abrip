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
import json
import os
import re
import shutil
import time
from datetime import date
from pathlib import Path


def motifs(jour: str) -> list[str]:
    """Motifs ``allow_patterns`` limités à une journée et aux référentiels."""
    return [
        f"curated/bgp_elements/date={jour}/collector=*/**",
        f"curated/rib_snapshots/date={jour}/collector=*/**",
        "reference/**",
        # La détection seule (``stages=detect``) doit conserver le plafond de
        # confiance L2 sans relancer toute l'étape analytics.
        "analytics/metric_coverage/**",
        # La synthèse de l'accueil (précalculée après la détection) affiche la
        # médiane de visibilité : sans cette table, la carte reste vide.
        "analytics/metric_visibility/**",
        "analytics/events/*.parquet",
        "analytics/incidents/*.parquet",
    ]


def _octets_fichiers(racine: Path) -> int:
    """Somme les tailles visibles sous ``racine`` en ignorant le cache HF local."""
    total = 0
    for chemin in racine.rglob("*"):
        if ".cache" in chemin.parts:
            continue
        try:
            if chemin.is_file():
                total += chemin.stat().st_size
        except OSError:
            continue
    return total


def telecharger(
    repo_id: str,
    jour: str,
    destination: Path,
    token: str,
    *,
    max_workers: int = 16,
    revision: str | None = None,
) -> dict[str, int | float]:
    """Télécharge les données d'agrégation puis nettoie les métadonnées HF.

    Le transfert des blobs est assuré par ``hf_xet`` (installé avec
    ``huggingface_hub``) ; ``max_workers`` règle la concurrence des fichiers,
    en complément de la concurrence adaptative interne à Xet. ``revision`` fige
    la révision du dataset (utile pour rejouer exactement une référence).
    """
    if not 1 <= max_workers <= 64:
        raise ValueError("max_workers doit être compris entre 1 et 64")
    if revision is not None and not re.fullmatch(r"[A-Za-z0-9._-]+", revision):
        raise ValueError("revision invalide")

    from huggingface_hub import snapshot_download

    curated = destination / "curated"
    total_avant = _octets_fichiers(destination)
    curated_avant = _octets_fichiers(curated)
    debut = time.perf_counter()
    snapshot_download(
        repo_id=repo_id,
        repo_type="dataset",
        local_dir=str(destination),
        allow_patterns=motifs(jour),
        token=token,
        max_workers=max_workers,
        revision=revision,
    )
    duree_s = time.perf_counter() - debut
    shutil.rmtree(destination / ".cache", ignore_errors=True)
    total_apres = _octets_fichiers(destination)
    curated_apres = _octets_fichiers(curated)
    mesures: dict[str, int | float] = {
        "duration_seconds": round(duree_s, 3),
        "downloaded_bytes": max(0, total_apres - total_avant),
        "curated_bytes": curated_apres,
        "downloaded_curated_bytes": max(0, curated_apres - curated_avant),
        "max_workers": max_workers,
    }
    print(json.dumps({"event": "hf_download_finished", **mesures}), flush=True)
    return mesures


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="identifiant du dataset Hugging Face")
    parser.add_argument("--day", required=True, help="journée AAAA-MM-JJ à agréger")
    parser.add_argument("--destination", required=True, help="répertoire ABRIP_DATA_DIR")
    parser.add_argument(
        "--max-workers",
        type=int,
        default=int(os.environ.get("ABRIP_HF_DOWNLOAD_WORKERS", "16")),
        help="nombre de téléchargements de fichiers concurrents (défaut : 16)",
    )
    parser.add_argument(
        "--revision",
        default="",
        help="révision du dataset à figer (vide = tête du dépôt)",
    )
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

    if not 1 <= args.max_workers <= 64:
        parser.error("--max-workers doit être compris entre 1 et 64")

    destination = Path(args.destination).resolve()
    destination.mkdir(parents=True, exist_ok=True)
    telecharger(
        args.repo,
        args.day,
        destination,
        token,
        max_workers=args.max_workers,
        revision=args.revision or None,
    )
    print(f"Données d'agrégation téléchargées dans {destination}", flush=True)


if __name__ == "__main__":
    main()
