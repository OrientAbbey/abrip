"""Amorce le run candidat avec les événements de référence, journée exclue.

Les événements sont stockés à plat dans un fichier **cumulatif** fusionné par
``event_id`` : si l'on recopiait tels quels les événements de référence, la
détection candidate ré-émettrait les mêmes identifiants et la fusion les
remplacerait, sans jamais révéler un événement que le code courant **omettrait**.
La comparaison serait alors aveugle aux suppressions, c'est-à-dire précisément à
l'écart que l'on cherche à mesurer.

Ce script retire donc de l'amorce les événements dont ``first_seen`` tombe le
jour comparé. Après détection, le fichier candidat vaut :

    (référence sans les événements du jour) union (événements recalculés du jour)

et la comparaison exacte avec la référence complète détecte aussi bien les
événements ajoutés, modifiés que **manquants**.

Les incidents, eux, sont réécrits intégralement à chaque exécution : leur
répertoire est simplement vidé pour éviter qu'un run sans incident ne laisse
les incidents de référence en place.

Usage :
    python scripts/deploy/amorcer_reference_detection.py \
        --reference-root "$RUNNER_TEMP/detection-reference" \
        --destination-root "$ABRIP_DATA_DIR" --date 2026-11-20
"""

from __future__ import annotations

import argparse
import re
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import duckdb

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _validate_date(value: str) -> str:
    if not _DATE.fullmatch(value):
        raise ValueError(f"date invalide : {value!r} (attendu AAAA-MM-JJ)")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"date invalide : {value!r}") from exc
    return value


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _fichiers_events(reference_root: Path) -> list[Path]:
    directory = reference_root / "analytics" / "events"
    fichiers = sorted(directory.glob("*.parquet"))
    if not fichiers:
        raise FileNotFoundError(
            f"aucun événement de référence dans {directory} : comparaison impossible"
        )
    return fichiers


def _colonnes(connection: duckdb.DuckDBPyConnection, fichiers: list[Path]) -> list[str]:
    rows = connection.execute(
        "DESCRIBE SELECT * FROM read_parquet(?)",
        [[str(path) for path in fichiers]],
    ).fetchall()
    return [str(row[0]) for row in rows]


def _compter(connection: duckdb.DuckDBPyConnection, requete: str) -> int:
    resultat = connection.execute(requete).fetchone()
    if resultat is None:
        raise RuntimeError("DuckDB n'a renvoyé aucun compte")
    return int(resultat[0])


def amorcer(reference_root: Path, destination_root: Path, day: str) -> dict[str, Any]:
    """Écrit l'amorce d'événements et vide les incidents du run candidat."""
    _validate_date(day)
    reference_root = reference_root.resolve()
    destination_root = destination_root.resolve()
    fichiers = _fichiers_events(reference_root)

    debut = date.fromisoformat(day)
    fin = debut + timedelta(days=1)
    borne_basse = f"TIMESTAMP '{debut.isoformat()} 00:00:00'"
    borne_haute = f"TIMESTAMP '{fin.isoformat()} 00:00:00'"

    events_dir = destination_root / "analytics" / "events"
    incidents_dir = destination_root / "analytics" / "incidents"
    events_dir.mkdir(parents=True, exist_ok=True)
    incidents_dir.mkdir(parents=True, exist_ok=True)

    destination = events_dir / "part-00000.parquet"
    temporaire = events_dir / ".part-00000.seed.tmp"
    connection = duckdb.connect()
    try:
        colonnes = _colonnes(connection, fichiers)
        if "first_seen" not in colonnes:
            raise ValueError("la table d'événements de référence n'a pas de colonne first_seen")

        sources = ", ".join(_sql_literal(str(path)) for path in fichiers)
        filtre = f"first_seen IS NULL OR first_seen < {borne_basse} OR first_seen >= {borne_haute}"
        total = _compter(connection, f"SELECT count(*) FROM read_parquet([{sources}])")
        exclus = _compter(
            connection,
            f"SELECT count(*) FROM read_parquet([{sources}]) WHERE NOT ({filtre})",
        )
        connection.execute(
            f"COPY (SELECT * FROM read_parquet([{sources}]) WHERE {filtre}) "
            f"TO {_sql_literal(str(temporaire))} (FORMAT PARQUET, COMPRESSION ZSTD)"
        )
    finally:
        connection.close()

    temporaire.replace(destination)
    for stale in events_dir.glob("*.parquet"):
        if stale != destination:
            stale.unlink()
    for stale in incidents_dir.glob("*.parquet"):
        stale.unlink()

    return {
        "reference_files": len(fichiers),
        "reference_rows": total,
        "excluded_day_rows": exclus,
        "seeded_rows": total - exclus,
        "date": day,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference-root", required=True, type=Path)
    parser.add_argument("--destination-root", required=True, type=Path)
    parser.add_argument("--date", required=True)
    args = parser.parse_args()

    try:
        mesures = amorcer(args.reference_root, args.destination_root, args.date)
    except Exception as exc:
        print(f"Amorçage impossible : {type(exc).__name__}", file=sys.stderr)
        return 1

    print(
        "Amorçage détection {date} : {seeded_rows} événements conservés "
        "sur {reference_rows} ({excluded_day_rows} du jour retirés), incidents vidés".format(
            **mesures
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
