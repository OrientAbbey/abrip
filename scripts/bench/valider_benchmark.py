"""Valide les entrées du workflow de benchmark avant tout téléchargement.

Le workflow manuel est le seul chemin qui accède au dataset privé : une entrée
invalide (date impossible, collecteur ambigu, taille démesurée) doit être
refusée avant de lister ou télécharger quoi que ce soit.

    uv run --locked python scripts/bench/valider_benchmark.py \
        --day 2026-11-21 --collector rrc19 --threads 4 \
        --memory-limit 4GB --max-temp-size 3GiB --max-input-gib 2 \
        --query-samples 20 --query-repeats 3
"""

from __future__ import annotations

import argparse
import math
import re
from datetime import date

_FACTEURS = {
    "b": 1,
    "kb": 1000,
    "mb": 1000**2,
    "gb": 1000**3,
    "tb": 1000**4,
    "kib": 1024,
    "mib": 1024**2,
    "gib": 1024**3,
    "tib": 1024**4,
}
_TAILLE = re.compile(r"(\d+(?:\.\d+)?)(B|KB|MB|GB|TB|KiB|MiB|GiB|TiB)", re.IGNORECASE)
_JOUR = re.compile(r"\d{4}-\d{2}-\d{2}")
_COLLECTEUR = re.compile(r"[A-Za-z0-9._-]+")

_MAX_ENTREE_GIB = 2
_MAX_MEMOIRE_OCTETS = 8 * 1024**3
_MAX_TEMPORAIRE_OCTETS = 3 * 1024**3


def _valider_jour(valeur: str) -> str:
    if not _JOUR.fullmatch(valeur):
        raise SystemExit(f"Date invalide : {valeur!r} (attendu AAAA-MM-JJ)")
    try:
        jour = date.fromisoformat(valeur)
    except ValueError as exc:
        raise SystemExit(f"Date invalide : {valeur!r}") from exc
    if jour.isoformat() != valeur:
        raise SystemExit(f"Date invalide : {valeur!r} (attendu AAAA-MM-JJ)")
    return valeur


def _valider_collecteur(valeur: str) -> str:
    if not _COLLECTEUR.fullmatch(valeur) or valeur in {".", ".."}:
        raise SystemExit(f"Collecteur invalide : {valeur!r}")
    return valeur


def _valider_entier(nom: str, valeur: str, minimum: int, maximum: int) -> int:
    try:
        resultat = int(valeur)
    except ValueError as exc:
        raise SystemExit(f"{nom} doit être un entier, reçu {valeur!r}") from exc
    if not minimum <= resultat <= maximum:
        raise SystemExit(f"{nom} doit être compris entre {minimum} et {maximum}")
    return resultat


def _valider_gib(nom: str, valeur: str, maximum: float) -> float:
    try:
        resultat = float(valeur)
    except ValueError as exc:
        raise SystemExit(f"{nom} doit être un nombre de Gio, reçu {valeur!r}") from exc
    if not math.isfinite(resultat) or not 0 < resultat <= maximum:
        raise SystemExit(f"{nom} doit être supérieur à 0 et inférieur ou égal à {maximum:g} Gio")
    return resultat


def _valider_taille(nom: str, valeur: str, maximum_octets: int) -> float:
    resultat = _TAILLE.fullmatch(valeur)
    nombre = float(resultat.group(1)) if resultat else math.nan
    if not resultat or not math.isfinite(nombre):
        raise SystemExit(f"{nom} invalide : {valeur!r} (ex. 4GB, 3GiB)")
    octets = nombre * _FACTEURS[resultat.group(2).lower()]
    if not 0 < octets <= maximum_octets:
        maximum = maximum_octets / 1024**3
        raise SystemExit(f"{nom} doit être supérieur à 0 et inférieur ou égal à {maximum:g} Gio")
    return octets


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", required=True, help="jour de la partition (AAAA-MM-JJ)")
    parser.add_argument("--collector", required=True, help="nom du collecteur (ex. rrc19)")
    parser.add_argument("--threads", required=True, help="threads DuckDB réglé et Polars")
    parser.add_argument("--memory-limit", required=True, help="limite mémoire DuckDB (ex. 4GB)")
    parser.add_argument("--max-temp-size", required=True, help="spill DuckDB maximal (ex. 3GiB)")
    parser.add_argument("--max-input-gib", required=True, help="taille maximale à télécharger")
    parser.add_argument("--query-samples", required=True, help="préfixes mesurés")
    parser.add_argument("--query-repeats", required=True, help="passages sur l'échantillon")
    args = parser.parse_args()

    jour = _valider_jour(args.day)
    collecteur = _valider_collecteur(args.collector)
    threads = _valider_entier("threads", args.threads, 1, 8)
    echantillons = _valider_entier("query-samples", args.query_samples, 1, 100)
    repetitions = _valider_entier("query-repeats", args.query_repeats, 1, 10)
    entree = _valider_gib("max-input-gib", args.max_input_gib, _MAX_ENTREE_GIB)
    memoire = _valider_taille("memory-limit", args.memory_limit, _MAX_MEMOIRE_OCTETS)
    if memoire < 512 * 1024**2:
        raise SystemExit("memory-limit doit être d'au moins 512 MiB")
    _valider_taille("max-temp-size", args.max_temp_size, _MAX_TEMPORAIRE_OCTETS)

    print(
        f"Benchmark validé : {jour} / {collecteur}, {entree:g} Gio d'entrée au plus, "
        f"{threads} threads, {echantillons} préfixes, {repetitions} passages."
    )


if __name__ == "__main__":
    main()
