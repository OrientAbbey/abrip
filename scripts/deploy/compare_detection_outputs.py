"""Compare exactement les Parquet d'événements et d'incidents de deux runs."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import duckdb

TABLES = ("events", "incidents")


def _files(root: Path, table: str) -> list[Path]:
    files = sorted((root / "analytics" / table).glob("*.parquet"))
    if not files:
        raise SystemExit(f"Sortie absente ou vide : {root / 'analytics' / table}")
    return files


def _literal(paths: list[Path]) -> str:
    return "[" + ", ".join("'" + str(p).replace("'", "''") + "'" for p in paths) + "]"


def compare(reference: Path, candidate: Path) -> dict[str, object]:
    db = duckdb.connect()
    report: dict[str, object] = {}
    failed = False
    for table in TABLES:
        left = _literal(_files(reference, table))
        right = _literal(_files(candidate, table))
        # EXCEPT ALL conserve les doublons. Les deux sens vérifient l'égalité
        # des lignes complètes, y compris les tableaux de preuves/event_ids.
        db.execute(f"CREATE OR REPLACE TEMP VIEW ref AS SELECT * FROM read_parquet({left})")
        db.execute(f"CREATE OR REPLACE TEMP VIEW cand AS SELECT * FROM read_parquet({right})")
        cols_ref = db.execute("DESCRIBE ref").fetchall()
        cols_cand = db.execute("DESCRIBE cand").fetchall()
        if cols_ref != cols_cand:
            report[table] = {"equal": False, "reason": "schema différent"}
            failed = True
            continue
        count_ref = db.execute("SELECT count(*) FROM ref").fetchone()[0]
        count_cand = db.execute("SELECT count(*) FROM cand").fetchone()[0]
        only_ref = db.execute("SELECT * FROM ref EXCEPT ALL SELECT * FROM cand LIMIT 5").fetchall()
        only_cand = db.execute("SELECT * FROM cand EXCEPT ALL SELECT * FROM ref LIMIT 5").fetchall()
        equal = not only_ref and not only_cand
        failed |= not equal
        report[table] = {
            "equal": equal,
            "reference_rows": count_ref,
            "candidate_rows": count_cand,
            "reference_only_examples": [list(row) for row in only_ref],
            "candidate_only_examples": [list(row) for row in only_cand],
        }
    db.close()
    print(json.dumps(report, ensure_ascii=False, default=str, indent=2))
    if failed:
        raise SystemExit(1)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    args = parser.parse_args()
    compare(args.reference, args.candidate)


if __name__ == "__main__":
    main()
