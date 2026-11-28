"""Télécharge une seule partition journalière du dataset Hugging Face privé.

Le benchmark de tri doit tourner sur une vraie partition, sans exposer les
données ni exiger de téléchargement manuel. Ce script liste d'abord les
fichiers de la partition demandée, vérifie leur taille cumulée, puis les
télécharge dans un dossier de travail du runner.

    uv run --with huggingface_hub python scripts/bench/telecharger_partition_hf.py \
        --repo <compte>/abrip-data --date 2026-11-21 --collector rrc19 \
        --destination "$RUNNER_TEMP/partition" --max-gib 2

Le jeton est lu dans `HF_TOKEN` et n'est jamais affiché. Seuls les Parquet de
`curated/bgp_elements/date=<jour>/collector=<collecteur>/` sont acceptés.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Any

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_COLLECTEUR = re.compile(r"[A-Za-z0-9._-]+")


def _valider_date(valeur: str) -> str:
    if not _DATE.fullmatch(valeur):
        raise SystemExit(f"Date invalide : {valeur!r} (attendu AAAA-MM-JJ)")
    try:
        date.fromisoformat(valeur)
    except ValueError as exc:
        raise SystemExit(f"Date invalide : {valeur!r}") from exc
    return valeur


def _valider_collecteur(valeur: str) -> str:
    if not _COLLECTEUR.fullmatch(valeur) or valeur in {".", ".."}:
        raise SystemExit(f"Collecteur invalide : {valeur!r}")
    return valeur


def _fichiers_partition(fichiers: list[tuple[str, int]], prefixe: str) -> list[tuple[str, int]]:
    """Filtre les fichiers de la partition et refuse tout chemin ambigu."""
    retenus: list[tuple[str, int]] = []
    for chemin, taille in fichiers:
        pur = PurePosixPath(chemin)
        if pur.is_absolute() or ".." in pur.parts or not chemin.startswith(prefixe):
            continue
        if pur.suffix != ".parquet":
            continue
        if any(part.startswith(".") for part in pur.parts):
            continue
        retenus.append((chemin, taille))
    return sorted(retenus)


def _entrees_chemin(api: Any, repo: str, chemin: str) -> list[tuple[str, str]]:
    """Entrées immédiates sous `chemin`, sans jamais afficher le jeton."""
    try:
        entrees = list(
            api.list_repo_tree(repo_id=repo, repo_type="dataset", path=chemin, recursive=False)
        )
    except Exception:
        return []
    return [
        (item.path, str(getattr(item, "type", "") or ""))
        for item in entrees
        if getattr(item, "path", None)
    ]


def _lister_chemin(api: Any, repo: str, chemin: str) -> list[str]:
    """Noms immédiats sous `chemin`."""
    return sorted(
        PurePosixPath(chemin_entree).name for chemin_entree, _ in _entrees_chemin(api, repo, chemin)
    )


def _partitions_disponibles(api: Any, repo: str) -> list[str]:
    """Jusqu'à 40 partitions date/collecteur trouvées dans l'arbre du dataset."""
    partitions: set[str] = set()
    a_visiter = [""]
    visites = 0
    while a_visiter and visites < 80 and len(partitions) < 40:
        chemin = a_visiter.pop(0)
        visites += 1
        for sous_chemin, type_entree in _entrees_chemin(api, repo, chemin):
            if sous_chemin.endswith(".parquet"):
                parties = [
                    partie
                    for partie in PurePosixPath(sous_chemin).parts
                    if partie.startswith("date=") or partie.startswith("collector=")
                ]
                if parties:
                    partitions.add("/".join(parties))
            elif type_entree == "directory" and len(a_visiter) < 200:
                a_visiter.append(sous_chemin.rstrip("/") + "/")
    return sorted(partitions)


def _diagnostic(api: Any, repo: str) -> str:
    """Aide au choix d'une partition, sans exposer le jeton ni les données."""
    messages = []
    disponibles = _partitions_disponibles(api, repo)
    if disponibles:
        messages.append(f"Disponibles : {', '.join(disponibles)}.")
    racine = [chemin for chemin, _ in _entrees_chemin(api, repo, "")[:30]]
    if racine:
        messages.append(f"Racine du dataset : {', '.join(racine)}.")
    try:
        compte = api.whoami()["name"]
        visibles = [
            getattr(dataset, "id", str(dataset))
            for dataset in api.list_datasets(author=compte, limit=20)
        ]
        messages.append(
            f"Compte HF du jeton : {compte} ; datasets visibles : "
            f"{', '.join(visibles) if visibles else 'aucun'}."
        )
    except Exception:
        pass
    return " ".join(messages)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="identifiant du dataset Hugging Face")
    parser.add_argument("--date", required=True, help="jour de la partition (AAAA-MM-JJ)")
    parser.add_argument("--collector", required=True, help="nom du collecteur (ex. rrc19)")
    parser.add_argument("--destination", required=True, help="dossier de téléchargement")
    parser.add_argument(
        "--max-gib",
        type=float,
        default=2.0,
        help="taille cumulée maximale des Parquet téléchargés (2 Gio par défaut, 2 Gio au plus)",
    )
    args = parser.parse_args()

    jour = _valider_date(args.date)
    collecteur = _valider_collecteur(args.collector)
    if not 0 < args.max_gib <= 2:
        parser.error("--max-gib doit être supérieur à 0 et inférieur ou égal à 2 Gio")
    token = os.environ.get("HF_TOKEN")
    if not token:
        parser.error("HF_TOKEN doit être défini")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repo):
        parser.error("--repo doit être un identifiant dataset Hugging Face owner/name")

    from huggingface_hub import HfApi, hf_hub_download

    prefixe = f"curated/bgp_elements/date={jour}/collector={collecteur}/"
    api = HfApi(token=token)
    try:
        entrees = list(
            api.list_repo_tree(
                repo_id=args.repo, repo_type="dataset", path_in_repo=prefixe, recursive=True
            )
        )
    except Exception as exc:  # erreur réseau ou chemin absent : message sans jeton
        raise SystemExit(
            f"Partition introuvable dans {args.repo}/{prefixe}. "
            f"{_diagnostic(api, args.repo)} Détail : {exc}"
        ) from exc

    fichiers = _fichiers_partition(
        [(item.path, int(getattr(item, "size", 0) or 0)) for item in entrees], prefixe
    )
    if not fichiers:
        raise SystemExit(f"Aucun Parquet dans {args.repo}/{prefixe}. {_diagnostic(api, args.repo)}")

    total = sum(taille for _, taille in fichiers)
    limite = int(args.max_gib * 1024**3)
    if total > limite:
        raise SystemExit(
            f"Partition trop volumineuse : {total / 1024**3:.2f} Gio "
            f"(limite {args.max_gib:.2f} Gio, {len(fichiers)} fichiers)"
        )

    destination = Path(args.destination).resolve()
    destination.mkdir(parents=True, exist_ok=True)
    print(
        f"{len(fichiers)} Parquet, {total / 1024**2:.1f} Mio, partition {prefixe} → {destination}"
    )
    for chemin, _ in fichiers:
        hf_hub_download(
            repo_id=args.repo,
            filename=chemin,
            repo_type="dataset",
            local_dir=str(destination),
            token=token,
        )
    print(f"Téléchargement terminé : {destination / prefixe}", flush=True)


if __name__ == "__main__":
    sys.exit(main())
