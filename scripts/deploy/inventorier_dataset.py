"""Inventorie l'occupation du dataset Hugging Face, par couche, table et jour.

Outil de diagnostic en lecture seule, exécuté en CI (le jeton local n'a pas
accès au dataset privé). Il sert à cibler une purge quand la limite de stockage
privé est atteinte : on voit quelle table et quels jours pèsent, et combien de
fragments d'incidents appartiennent à d'anciens runs.

Usage :
    python scripts/deploy/inventorier_dataset.py --repo owner/dataset \
        --report inventaire-dataset.json

Le rapport n'expose que des agrégats (octets, nombres de fichiers), jamais le
contenu des données.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_DATE = re.compile(r"date=(\d{4}-\d{2}-\d{2})")
_JETON = re.compile(r"incidents-([^-]+)-")

_COUCHES = ("curated", "analytics", "reference")


def _validate_repo(value: str) -> str:
    if not _REPO.fullmatch(value):
        raise ValueError("--repo doit être un identifiant owner/dataset")
    return value


def _mo(octets: int) -> str:
    return f"{octets / 1024 / 1024:.1f} Mo"


def resumer(fichiers: list[tuple[str, int]]) -> dict[str, Any]:
    """Agrège (chemin relatif, octets) en un rapport sans contenu de données."""
    total = sum(taille for _, taille in fichiers)
    par_couche: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    par_table: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    par_jour: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    incidents_par_run: dict[str, list[int]] = defaultdict(lambda: [0, 0])

    for chemin, taille in fichiers:
        parts = chemin.split("/")
        couche = parts[0] if parts[0] in _COUCHES else "autre"
        table = parts[1] if len(parts) > 1 else couche
        par_couche[couche][0] += 1
        par_couche[couche][1] += taille
        par_table[f"{couche}/{table}"][0] += 1
        par_table[f"{couche}/{table}"][1] += taille
        jour = _DATE.search(chemin)
        if jour:
            par_jour[jour.group(1)][0] += 1
            par_jour[jour.group(1)][1] += taille
        if chemin.startswith("analytics/incidents/"):
            nom = parts[-1]
            jeton = _JETON.match(nom)
            cle = jeton.group(1) if jeton else "sans-jeton"
            incidents_par_run[cle][0] += 1
            incidents_par_run[cle][1] += taille

    def trie(source: dict[str, list[int]], seuil: int = 10) -> list[dict[str, Any]]:
        ordonne = sorted(source.items(), key=lambda kv: -kv[1][1])
        return [
            {"cle": cle, "fichiers": valeurs[0], "octets": valeurs[1]}
            for cle, valeurs in ordonne[:seuil]
        ]

    return {
        "total_octets": total,
        "total_fichiers": len(fichiers),
        "par_couche": trie(par_couche, len(_COUCHES) + 1),
        "plus_gros": trie(par_table, 20),
        "par_jour": trie(par_jour, 20),
        "incidents_par_run": trie(incidents_par_run, 20),
        "runs_incidents": len(incidents_par_run),
    }


def imprimer(rapport: dict[str, Any]) -> None:
    print(f"Total : {_mo(rapport['total_octets'])} ({rapport['total_fichiers']} fichiers)")
    print("\nPar couche :")
    for entree in rapport["par_couche"]:
        print(f"  {entree['cle']:<12} {_mo(entree['octets']):>10}  {entree['fichiers']} fichiers")
    print("\nPlus grosses tables :")
    for entree in rapport["plus_gros"]:
        print(f"  {entree['cle']:<40} {_mo(entree['octets']):>10}  {entree['fichiers']} fichiers")
    print("\nPlus gros jours :")
    for entree in rapport["par_jour"]:
        print(f"  {entree['cle']}  {_mo(entree['octets']):>10}  {entree['fichiers']} fichiers")
    print(f"\nRuns d'incidents : {rapport['runs_incidents']}")
    for entree in rapport["incidents_par_run"]:
        print(f"  {entree['cle']:<34} {_mo(entree['octets']):>10}  {entree['fichiers']} fichiers")
    if "par_extension" in rapport:
        print(f"\nTous fichiers : {_mo(rapport['total_tous_fichiers_octets'])} par extension :")
        for entree in rapport["par_extension"]:
            print(
                f"  {entree['extension']:<18} {_mo(entree['octets']):>10}  "
                f"{entree['fichiers']} fichiers"
            )
            for exemple in entree["exemples"]:
                print(f"      ex. {exemple}")


def inventorier(repo: str, token: str) -> dict[str, Any]:
    from huggingface_hub import HfApi

    info = HfApi(token=token).dataset_info(repo, files_metadata=True)
    fichiers = [
        (frere.rfilename, int(frere.size or 0))
        for frere in info.siblings
        if frere.rfilename.endswith(".parquet")
    ]
    rapport = resumer(fichiers)
    # Tous fichiers confondus : d'éventuels blobs non-Parquet peuvent peser
    # autant que les tables, donc l'inventaire doit les nommer par extension.
    extensions: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    exemples: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for frere in info.siblings:
        suffixe = Path(frere.rfilename).suffix or "(sans extension)"
        taille = int(frere.size or 0)
        extensions[suffixe][0] += 1
        extensions[suffixe][1] += taille
        exemples[suffixe].append((taille, frere.rfilename))
    for suffixe, entrees in exemples.items():
        entrees.sort(reverse=True)
        exemples[suffixe] = entrees[:5]
    rapport["total_tous_fichiers_octets"] = sum(valeurs[1] for valeurs in extensions.values())
    rapport["par_extension"] = sorted(
        (
            {
                "extension": ext,
                "fichiers": valeurs[0],
                "octets": valeurs[1],
                "exemples": [chemin for _, chemin in exemples[ext]],
            }
            for ext, valeurs in extensions.items()
        ),
        key=lambda entree: -entree["octets"],
    )
    return rapport


def inventorier_compte(token: str) -> list[dict[str, Any]]:
    """Taille de chaque dépôt du compte : le quota privé est global au compte."""
    from huggingface_hub import HfApi

    api = HfApi(token=token)
    nom = api.whoami()["name"]
    depots: list[dict[str, Any]] = []
    for repo in api.list_datasets(author=nom):
        try:
            info = api.dataset_info(repo.id, files_metadata=True)
            octets = sum(int(frere.size or 0) for frere in info.siblings)
            depots.append({"repo": repo.id, "prive": bool(info.private), "octets": octets})
        except Exception as exc:  # un dépôt inaccessible ne bloque pas l'inventaire
            depots.append({"repo": repo.id, "erreur": type(exc).__name__})
    return sorted(depots, key=lambda depot: -depot.get("octets", 0))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument(
        "--compte", action="store_true", help="inventorier aussi tous les dépôts du compte"
    )
    parser.add_argument("--report", type=Path, default=Path("inventaire-dataset.json"))
    args = parser.parse_args()
    token = os.environ.get("HF_TOKEN")
    if not token:
        parser.error("HF_TOKEN doit être défini")
    try:
        rapport = inventorier(_validate_repo(args.repo), token)
        if args.compte:
            rapport["compte"] = inventorier_compte(token)
    except Exception as exc:  # le jeton n'est jamais affiché
        print(f"Inventaire impossible : {type(exc).__name__}", file=sys.stderr)
        return 1
    imprimer(rapport)
    if rapport.get("compte"):
        print("\nDépôts du compte :")
        for depot in rapport["compte"]:
            if "erreur" in depot:
                print(f"  {depot['repo']:<45} erreur {depot['erreur']}")
            else:
                print(f"  {depot['repo']:<45} {_mo(depot['octets']):>10}  privé={depot['prive']}")
    args.report.write_text(json.dumps(rapport, indent=2, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
