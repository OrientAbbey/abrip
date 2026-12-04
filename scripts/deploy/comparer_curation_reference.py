"""Compare exactement les partitions Parquet curées à leur référence HF.

Les fichiers identiques sont validés par SHA-256. Si leur représentation
physique diffère, DuckDB compare les lignes avec ``EXCEPT ALL`` dans les deux
sens, ce qui conserve la multiplicité et les nulls. Mémoire et espace temporaire
sont bornés pour que le comparateur échoue proprement plutôt que de saturer le
runner.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import pyarrow.parquet as pq

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_COLLECTOR = re.compile(r"[A-Za-z0-9._-]+")
_TABLES = ("bgp_elements", "rib_snapshots")
_MEMORY_LIMIT = "4GB"
_TEMP_LIMIT = "16GB"
_MAX_FILES = 10_000


def _validate_partition(day: str, collector: str) -> None:
    if not _DATE.fullmatch(day):
        raise ValueError("date invalide (attendu AAAA-MM-JJ)")
    date.fromisoformat(day)
    if not _COLLECTOR.fullmatch(collector) or collector in {".", ".."}:
        raise ValueError("nom de collecteur invalide")


def _parquet_files(root: Path, table: str, day: str, collector: str) -> list[Path]:
    partition = root / table / f"date={day}" / f"collector={collector}"
    if not partition.exists():
        return []
    files = sorted(partition.rglob("*.parquet"))
    if len(files) > _MAX_FILES:
        raise ValueError(f"trop de fichiers Parquet dans {table} : {len(files)}")
    return files


def _schema(files: list[Path]) -> str | None:
    schemas = {str(pq.ParquetFile(path).schema_arrow.remove_metadata()) for path in files}
    if len(schemas) > 1:
        raise ValueError("schémas incohérents entre fichiers Parquet d'une partition")
    return next(iter(schemas), None)


def _row_count(files: list[Path]) -> int:
    return sum(int(pq.ParquetFile(path).metadata.num_rows) for path in files)


def _size(files: list[Path]) -> int:
    return sum(path.stat().st_size for path in files)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _same_files(base: list[Path], candidate: list[Path], base_root: Path, candidate_root: Path) -> bool:
    if len(base) != len(candidate):
        return False
    for left, right in zip(base, candidate, strict=True):
        if left.relative_to(base_root) != right.relative_to(candidate_root):
            return False
        if left.stat().st_size != right.stat().st_size or _sha256(left) != _sha256(right):
            return False
    return True


def _differences(
    connection: duckdb.DuckDBPyConnection, left: list[Path], right: list[Path]
) -> int:
    if not left:
        return _row_count(right)
    if not right:
        return _row_count(left)
    query = """
        SELECT count(*) FROM (
            SELECT * FROM read_parquet(?) EXCEPT ALL
            SELECT * FROM read_parquet(?)
        )
    """
    result = connection.execute(
        query, [[str(path) for path in left], [str(path) for path in right]]
    ).fetchone()
    if result is None:
        raise RuntimeError("DuckDB returned no comparison result")
    return int(result[0])


def compare(
    baseline_root: Path,
    candidate_root: Path,
    *,
    day: str,
    collector: str,
    manifest_path: Path,
    temp_directory: Path,
) -> dict[str, Any]:
    """Compare les deux tables et renvoie un rapport sans recopier les données."""
    _validate_partition(day, collector)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("date") != day or manifest.get("collector") != collector:
        raise ValueError("le manifeste de référence ne correspond pas à la partition demandée")

    baseline_root = baseline_root.resolve()
    candidate_root = candidate_root.resolve()
    temp_directory.mkdir(parents=True, exist_ok=True)
    connection = duckdb.connect(
        ":memory:",
        config={
            "memory_limit": _MEMORY_LIMIT,
            "threads": "4",
            "temp_directory": str(temp_directory.resolve()),
            "max_temp_directory_size": _TEMP_LIMIT,
        },
    )
    tables: dict[str, Any] = {}
    try:
        for table in _TABLES:
            base_files = _parquet_files(baseline_root, table, day, collector)
            candidate_files = _parquet_files(candidate_root, table, day, collector)
            base_schema = _schema(base_files)
            candidate_schema = _schema(candidate_files)
            base_rows = _row_count(base_files)
            candidate_rows = _row_count(candidate_files)

            if base_schema != candidate_schema:
                base_only = base_rows
                candidate_only = candidate_rows
                method = "schema_mismatch"
            elif _same_files(base_files, candidate_files, baseline_root, candidate_root):
                base_only = candidate_only = 0
                method = "sha256_identical"
            else:
                base_only = _differences(connection, base_files, candidate_files)
                candidate_only = _differences(connection, candidate_files, base_files)
                method = "duckdb_except_all"

            tables[table] = {
                "matches": base_schema == candidate_schema and base_only == candidate_only == 0,
                "method": method,
                "baseline_files": len(base_files),
                "candidate_files": len(candidate_files),
                "baseline_bytes": _size(base_files),
                "candidate_bytes": _size(candidate_files),
                "baseline_rows": base_rows,
                "candidate_rows": candidate_rows,
                "baseline_only_rows": base_only,
                "candidate_only_rows": candidate_only,
                "schema_matches": base_schema == candidate_schema,
            }
    finally:
        connection.close()

    result = all(table["matches"] for table in tables.values())
    return {
        "result": "identical" if result else "different",
        "date": day,
        "collector": collector,
        "baseline_repo": manifest.get("repo_id"),
        "baseline_revision": manifest.get("revision"),
        "memory_limit": _MEMORY_LIMIT,
        "temp_limit": _TEMP_LIMIT,
        "tables": tables,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-root", required=True, type=Path)
    parser.add_argument("--candidate-root", required=True, type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--date", required=True)
    parser.add_argument("--collector", required=True)
    parser.add_argument("--temp-directory", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    args = parser.parse_args()

    try:
        report = compare(
            args.baseline_root,
            args.candidate_root,
            day=args.date,
            collector=args.collector,
            manifest_path=args.manifest,
            temp_directory=args.temp_directory,
        )
    except Exception as exc:
        # Do not print Parquet values, credentials, or unbounded query details.
        report = {
            "result": "comparison_error",
            "date": args.date,
            "collector": args.collector,
            "error_type": type(exc).__name__,
            "error": str(exc)[:500],
        }
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"Comparaison interrompue : {type(exc).__name__}", file=sys.stderr)
        return 1

    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        f"Comparaison {args.date}/{args.collector} : {report['result']} "
        f"(baseline {report['baseline_revision']})",
        flush=True,
    )
    return 0 if report["result"] == "identical" else 1


if __name__ == "__main__":
    raise SystemExit(main())
