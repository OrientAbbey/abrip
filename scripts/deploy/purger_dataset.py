"""Purge ciblée du dataset Hugging Face (stockage privé plein).

Outil destructif mais prudent : **simulation par défaut**, suppression seulement
avec ``--apply``. Il cible trois catégories :

- ``--couche raw`` : les MRT bruts publiés (volumineux, re-téléchargeables depuis
  les miroirs ; aucun consommateur ne les lit depuis HF) ;
- ``--avant AAAA-MM-JJ`` : les partitions ``date=…`` antérieures à la date, dans
  toutes les couches (rétention) ;
- ``--incidents-jeton JETON`` : tous les fragments d'incidents sauf ceux du run
  indiqué (les incidents s'accumulent par run et ne sont jamais remplacés).

Usage :
    python scripts/deploy/purger_dataset.py --repo owner/dataset --couche raw
    python scripts/deploy/purger_dataset.py --repo owner/dataset --couche raw --apply

Les fichiers sont supprimés par commits bornés ; le jeton n'est jamais affiché.
"""

from __future__ import annotations

import argparse
import os
import re
import sys

_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_DATE = re.compile(r"date=(\d{4}-\d{2}-\d{2})")
_JETON = re.compile(r"incidents-([^-]+)-")

_LOT = 500


def _validate_repo(value: str) -> str:
    if not _REPO.fullmatch(value):
        raise ValueError("--repo doit être un identifiant owner/dataset")
    return value


def _validate_date(value: str | None) -> str | None:
    if value is None:
        return None
    from datetime import date

    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError(f"date invalide : {value!r} (attendu AAAA-MM-JJ)")
    date.fromisoformat(value)
    return value


def selectionner(
    fichiers: list[tuple[str, int]],
    *,
    couche: str | None = None,
    avant: str | None = None,
    incidents_jeton: str | None = None,
) -> list[tuple[str, int]]:
    """Fichiers à supprimer, selon les critères demandés (union des règles)."""
    avant = _validate_date(avant)
    choisis: list[tuple[str, int]] = []
    for chemin, taille in fichiers:
        if not chemin.endswith(".parquet") and couche != "raw":
            continue
        if couche and chemin.split("/")[0] == couche:
            choisis.append((chemin, taille))
            continue
        if avant:
            jour = _DATE.search(chemin)
            if jour and jour.group(1) < avant:
                choisis.append((chemin, taille))
                continue
        if incidents_jeton and chemin.startswith("analytics/incidents/"):
            jeton = _JETON.match(chemin.rsplit("/", 1)[-1])
            if jeton is None or jeton.group(1) != incidents_jeton:
                choisis.append((chemin, taille))
    return choisis


def _fichiers(repo: str, token: str) -> list[tuple[str, int]]:
    from huggingface_hub import HfApi

    info = HfApi(token=token).dataset_info(repo, files_metadata=True)
    return [(frere.rfilename, int(frere.size or 0)) for frere in info.siblings]


def _mo(octets: int) -> str:
    return f"{octets / 1024 / 1024:.1f} Mo"


def purger(repo: str, token: str, fichiers: list[tuple[str, int]]) -> int:
    """Supprime par commits bornés ; renvoie le nombre de fichiers supprimés."""
    from huggingface_hub import CommitOperationDelete, HfApi

    api = HfApi(token=token)
    chemins = [chemin for chemin, _ in fichiers]
    for debut in range(0, len(chemins), _LOT):
        lot = chemins[debut : debut + _LOT]
        api.create_commit(
            repo_id=repo,
            repo_type="dataset",
            operations=[CommitOperationDelete(path_in_repo=chemin) for chemin in lot],
            commit_message=f"Purge dataset : {len(lot)} fichiers",
        )
        print(f"supprimés : {min(debut + _LOT, len(chemins))}/{len(chemins)}", flush=True)
    return len(chemins)


def rendre_public(repo: str, token: str) -> None:
    """Bascule le dépôt en public : le stockage public n'a plus de quota strict.

    Les données sont des observations BGP publiques dérivées (carte du dataset
    en `license: other` avec attributions) ; les MRT bruts ne sont jamais
    publiés.
    """
    from huggingface_hub import HfApi

    api = HfApi(token=token)
    api.update_repo_settings(repo_id=repo, repo_type="dataset", private=False)
    print(f"dépôt désormais public : {repo}")


def recreer(repo: str, token: str, *, prive: bool = True) -> None:
    """Supprime puis recrée le dépôt vide.

    Le quota de stockage privé compte aussi l'historique des blobs : purger des
    fichiers ne le libère pas, seule la suppression du dépôt le fait. Opération
    irréversible, donc réservée à ``--apply`` et à une décision explicite.
    """
    from huggingface_hub import HfApi

    api = HfApi(token=token)
    api.delete_repo(repo_id=repo, repo_type="dataset", missing_ok=True)
    api.create_repo(repo_id=repo, repo_type="dataset", private=prive, exist_ok=True)
    print(f"dépôt recréé vide : {repo} (privé={prive})")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument(
        "--couche", choices=("raw",), help="supprimer tous les fichiers de cette couche"
    )
    parser.add_argument("--avant", help="supprimer les partitions date=… antérieures (AAAA-MM-JJ)")
    parser.add_argument("--incidents-jeton", help="ne garder que les incidents de ce run")
    parser.add_argument(
        "--recreer",
        action="store_true",
        help="supprimer puis recréer le dépôt vide (réinitialise l'historique et le quota)",
    )
    parser.add_argument("--public", action="store_true", help="recréer en dépôt public")
    parser.add_argument(
        "--rendre-public",
        action="store_true",
        help="basculer le dépôt existant en public (stockage sans quota strict)",
    )
    parser.add_argument(
        "--apply", action="store_true", help="supprimer réellement (défaut : simulation)"
    )
    args = parser.parse_args()
    token = os.environ.get("HF_TOKEN")
    if not token:
        parser.error("HF_TOKEN doit être défini")

    if args.rendre_public:
        if not args.apply:
            print(f"Simulation : {args.repo} deviendrait public.")
            return 0
        rendre_public(_validate_repo(args.repo), token)
        return 0

    if args.recreer:
        if not args.apply:
            print(f"Simulation : --recreer supprimerait puis recréerait {args.repo} vide.")
            print("Attention : tout l'historique et les fichiers actuels seraient perdus.")
            return 0
        recreer(_validate_repo(args.repo), token, prive=not args.public)
        return 0

    try:
        repo = _validate_repo(args.repo)
        fichiers = _fichiers(repo, token)
        cibles = selectionner(
            fichiers,
            couche=args.couche,
            avant=args.avant,
            incidents_jeton=args.incidents_jeton,
        )
    except Exception as exc:  # le jeton n'est jamais affiché
        print(f"Purge impossible : {type(exc).__name__}", file=sys.stderr)
        return 1

    octets = sum(taille for _, taille in cibles)
    print(f"Dataset : {len(fichiers)} fichiers, {_mo(sum(t for _, t in fichiers))}")
    print(f"À supprimer : {len(cibles)} fichiers, {_mo(octets)}")
    for prefixe in sorted({chemin.rsplit("/", 1)[0] for chemin, _ in cibles})[:20]:
        lot = [(c, t) for c, t in cibles if c.rsplit("/", 1)[0] == prefixe]
        print(f"  {prefixe}: {len(lot)} fichiers, {_mo(sum(t for _, t in lot))}")

    if not args.apply:
        print("Simulation : relancer avec --apply pour supprimer.")
        return 0
    purger(repo, token, cibles)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
