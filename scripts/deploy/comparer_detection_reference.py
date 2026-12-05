"""Compare exactement les sorties de détection (événements et incidents) à une référence.

Même approche que ``comparer_curation_reference.py`` : les fichiers identiques sont
validés par SHA-256 ; sinon les lignes sont dispatchées sur disque par hash de ligne
puis comparées exactement par ``EXCEPT ALL`` dans chaque lot. Le hash ne décide
jamais de l'égalité : doublons et nulls restent comparés par DuckDB.

Les tables comparées sont ``analytics/events`` et ``analytics/incidents``. Elles sont
stockées à plat (``analytics/events/*.parquet``) et non partitionnées par date :
``events`` est un fichier cumulatif fusionné par ``event_id``, ``incidents`` est
réécrit à chaque exécution. La comparaison porte donc sur l'ensemble des fichiers de
chaque table ; la date sert uniquement de libellé et de contrôle du manifeste.

``run_id`` est une métadonnée d'exécution, pas un champ métier : deux runs corrects
produisent des identifiants de run différents pour des événements identiques. La
colonne est donc exclue de la comparaison des événements (les incidents n'en ont pas).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import shutil
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TABLES = ("analytics/events", "analytics/incidents")
# Colonnes d'exécution : elles changent à chaque run sans changer l'événement.
_COLONNES_IGNOREES = {"analytics/events": frozenset({"run_id"})}
_MEMORY_LIMIT = "4GB"
_TEMP_LIMIT = "4GB"
_TEMP_LIMIT_BYTES = 4 * 1024**3
_DISK_RESERVE_BYTES = 2 * 1024**3
_BUCKET_TARGET_ROWS = 500_000
_BATCH_ROWS = 65_536
_MAX_BUCKETS = 512
_MAX_FILES = 10_000


def _validate_day(day: str) -> None:
    if not _DATE.fullmatch(day):
        raise ValueError("date invalide (attendu AAAA-MM-JJ)")
    date.fromisoformat(day)


def _parquet_files(root: Path, table: str) -> list[Path]:
    partition = root / table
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


def _quote_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _connection(temp_directory: Path) -> duckdb.DuckDBPyConnection:
    temp_directory.mkdir(parents=True, exist_ok=True)
    return duckdb.connect(
        ":memory:",
        config={
            "memory_limit": _MEMORY_LIMIT,
            "threads": "1",
            "preserve_insertion_order": "false",
            "temp_directory": str(temp_directory.resolve()),
            "max_temp_directory_size": _TEMP_LIMIT,
        },
    )


def _same_files(
    base: list[Path], candidate: list[Path], base_root: Path, candidate_root: Path
) -> bool:
    if len(base) != len(candidate):
        return False
    for left, right in zip(base, candidate, strict=True):
        if left.relative_to(base_root) != right.relative_to(candidate_root):
            return False
        if left.stat().st_size != right.stat().st_size or _sha256(left) != _sha256(right):
            return False
    return True


def _differences(
    connection: duckdb.DuckDBPyConnection,
    left: list[Path],
    right: list[Path],
    columns: list[str],
) -> int:
    if not left:
        return _row_count(right)
    if not right:
        return _row_count(left)
    selected = ", ".join(_quote_identifier(column) for column in columns)
    query = f"""
        SELECT count(*) FROM (
            SELECT {selected} FROM read_parquet(?) EXCEPT ALL
            SELECT {selected} FROM read_parquet(?)
        )
    """
    result = connection.execute(
        query, [[str(path) for path in left], [str(path) for path in right]]
    ).fetchone()
    if result is None:
        raise RuntimeError("DuckDB returned no comparison result")
    return int(result[0])


def _bucket_count(rows: int, target_rows: int) -> int:
    if target_rows < 1:
        raise ValueError("la taille cible d'un lot doit être positive")
    return max(1, min(_MAX_BUCKETS, math.ceil(rows / target_rows)))


def _write_buckets(
    connection: duckdb.DuckDBPyConnection,
    files: list[Path],
    columns: list[str],
    bucket_count: int,
    destination: Path,
) -> tuple[dict[int, Path], dict[int, int]]:
    fields = ", ".join(
        f"c{index} := {_quote_identifier(column)}" for index, column in enumerate(columns)
    )
    selected = ", ".join(_quote_identifier(column) for column in columns)
    query = f"""
        SELECT {selected},
               (hash(struct_pack({fields})) % {bucket_count}) AS _compare_bucket
        FROM read_parquet(?, union_by_name = false)
    """
    relation = connection.sql(query, params=[[str(path) for path in files]])
    reader = relation.to_arrow_reader(batch_size=_BATCH_ROWS)
    output_schema = pa.schema([reader.schema.field(column) for column in columns])
    writers: dict[int, pq.ParquetWriter] = {}
    paths: dict[int, Path] = {}
    row_counts: dict[int, int] = {}
    try:
        for batch in reader:
            table = pa.Table.from_batches([batch])
            bucket_values = table.column("_compare_bucket")
            bucket_numbers = bucket_values.to_numpy(zero_copy_only=False)
            order = np.argsort(bucket_numbers)
            sorted_buckets = bucket_numbers[order]
            boundaries = np.flatnonzero(sorted_buckets[1:] != sorted_buckets[:-1]) + 1
            starts = np.concatenate(([0], boundaries))
            ends = np.concatenate((boundaries, [len(order)]))
            data = table.select(columns)
            for start, end in zip(starts, ends, strict=True):
                bucket = int(sorted_buckets[start])
                if not 0 <= bucket < bucket_count:
                    raise ValueError(f"hash DuckDB hors plage pour le lot : {bucket}")
                path = paths.setdefault(bucket, destination / f"bucket-{bucket}.parquet")
                writer = writers.get(bucket)
                if writer is None:
                    writer = pq.ParquetWriter(path, output_schema, compression="zstd")
                    writers[bucket] = writer
                indices = pa.array(order[start:end], type=pa.int64())
                rows = pc.take(data, indices)
                writer.write_table(rows)
                row_counts[bucket] = row_counts.get(bucket, 0) + rows.num_rows
    finally:
        reader.close()
        for writer in writers.values():
            writer.close()
    return paths, row_counts


def _bucketed_differences(
    base_files: list[Path],
    candidate_files: list[Path],
    columns: list[str],
    *,
    table: str,
    workspace: Path,
    target_rows: int,
) -> tuple[int, int, dict[str, int]]:
    base_rows = _row_count(base_files)
    candidate_rows = _row_count(candidate_files)
    if not base_files:
        return 0, candidate_rows, {"bucket_count": 0, "largest_bucket_rows": 0}
    if not candidate_files:
        return base_rows, 0, {"bucket_count": 0, "largest_bucket_rows": 0}

    bucket_count = _bucket_count(max(base_rows, candidate_rows), target_rows)
    stage_root = Path(tempfile.mkdtemp(prefix=f"{table.replace('/', '-')}-", dir=workspace))
    base_stage = stage_root / "baseline"
    candidate_stage = stage_root / "candidate"
    base_stage.mkdir()
    candidate_stage.mkdir()
    try:
        connection = _connection(stage_root / "duckdb-temp")
        try:
            base_buckets, base_bucket_rows = _write_buckets(
                connection, base_files, columns, bucket_count, base_stage
            )
            candidate_buckets, candidate_bucket_rows = _write_buckets(
                connection, candidate_files, columns, bucket_count, candidate_stage
            )
            baseline_only = 0
            candidate_only = 0
            largest_bucket_rows = 0
            for bucket in range(bucket_count):
                left_path = base_buckets.get(bucket)
                right_path = candidate_buckets.get(bucket)
                left = [left_path] if left_path else []
                right = [right_path] if right_path else []
                left_rows = base_bucket_rows.get(bucket, 0)
                right_rows = candidate_bucket_rows.get(bucket, 0)
                largest_bucket_rows = max(largest_bucket_rows, left_rows, right_rows)
                baseline_only += _differences(connection, left, right, columns)
                candidate_only += _differences(connection, right, left, columns)
                if left_path:
                    left_path.unlink()
                if right_path:
                    right_path.unlink()
        finally:
            connection.close()

        return (
            baseline_only,
            candidate_only,
            {
                "bucket_count": bucket_count,
                "largest_bucket_rows": largest_bucket_rows,
            },
        )
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)


def compare(
    baseline_root: Path,
    candidate_root: Path,
    *,
    day: str,
    temp_directory: Path,
    manifest_path: Path | None = None,
    bucket_target_rows: int = _BUCKET_TARGET_ROWS,
) -> dict[str, Any]:
    """Compare les deux tables et renvoie un rapport sans recopier les données."""
    _validate_day(day)
    if bucket_target_rows < 1:
        raise ValueError("bucket_target_rows doit être positif")

    manifest: dict[str, Any] = {}
    if manifest_path is not None:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("date") != day:
            raise ValueError("le manifeste de référence ne correspond pas à la journée demandée")

    baseline_root = baseline_root.resolve()
    candidate_root = candidate_root.resolve()
    temp_directory.mkdir(parents=True, exist_ok=True)
    tables: dict[str, Any] = {}
    partitions = {
        table: (
            _parquet_files(baseline_root, table),
            _parquet_files(candidate_root, table),
        )
        for table in _TABLES
    }
    largest_staging_bytes = max(
        (_size(base) + _size(candidate) for base, candidate in partitions.values()),
        default=0,
    )
    free_bytes = shutil.disk_usage(temp_directory).free
    required_bytes = 2 * largest_staging_bytes + _TEMP_LIMIT_BYTES + _DISK_RESERVE_BYTES
    if free_bytes < required_bytes:
        raise OSError(
            f"espace temporaire insuffisant avant comparaison : "
            f"{free_bytes} octets libres, {required_bytes} requis"
        )

    for table, (base_files, candidate_files) in partitions.items():
        base_schema = _schema(base_files)
        candidate_schema = _schema(candidate_files)
        base_rows = _row_count(base_files)
        candidate_rows = _row_count(candidate_files)
        details = {"bucket_count": 0, "largest_bucket_rows": 0}
        ignored = _COLONNES_IGNOREES.get(table, frozenset())

        if base_schema != candidate_schema:
            base_only = base_rows
            candidate_only = candidate_rows
            method = "schema_mismatch"
        elif _same_files(base_files, candidate_files, baseline_root, candidate_root):
            base_only = candidate_only = 0
            method = "sha256_identical"
        elif not base_files:
            base_only, candidate_only = 0, candidate_rows
            method = "bucketed_except_all"
        elif not candidate_files:
            base_only, candidate_only = base_rows, 0
            method = "bucketed_except_all"
        else:
            columns = [
                name
                for name in pq.ParquetFile(base_files[0]).schema_arrow.names
                if name not in ignored
            ]
            base_only, candidate_only, details = _bucketed_differences(
                base_files,
                candidate_files,
                columns,
                table=table,
                workspace=temp_directory,
                target_rows=bucket_target_rows,
            )
            method = "bucketed_except_all"

        tables[table] = {
            "matches": base_schema == candidate_schema and base_only == candidate_only == 0,
            "method": method,
            "ignored_columns": sorted(ignored),
            "baseline_files": len(base_files),
            "candidate_files": len(candidate_files),
            "baseline_bytes": _size(base_files),
            "candidate_bytes": _size(candidate_files),
            "baseline_rows": base_rows,
            "candidate_rows": candidate_rows,
            "baseline_only_rows": base_only,
            "candidate_only_rows": candidate_only,
            "schema_matches": base_schema == candidate_schema,
            **details,
        }

    result = all(table["matches"] for table in tables.values())
    return {
        "result": "identical" if result else "different",
        "date": day,
        "baseline_repo": manifest.get("repo_id"),
        "baseline_revision": manifest.get("revision"),
        "memory_limit": _MEMORY_LIMIT,
        "temp_limit_per_bucket": _TEMP_LIMIT,
        "bucket_target_rows": bucket_target_rows,
        "disk_reserve_bytes": _DISK_RESERVE_BYTES,
        "tables": tables,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-root", required=True, type=Path)
    parser.add_argument("--candidate-root", required=True, type=Path)
    parser.add_argument("--date", required=True)
    parser.add_argument("--manifest", type=Path, default=None)
    parser.add_argument("--temp-directory", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    args = parser.parse_args()

    try:
        report = compare(
            args.baseline_root,
            args.candidate_root,
            day=args.date,
            temp_directory=args.temp_directory,
            manifest_path=args.manifest,
        )
    except Exception as exc:
        # Ne pas imprimer de valeurs Parquet ni de détails de requête non bornés.
        report = {
            "result": "comparison_error",
            "date": args.date,
            "error_type": type(exc).__name__,
            "error": str(exc)[:500],
        }
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"Comparaison interrompue : {type(exc).__name__}", file=sys.stderr)
        return 1

    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        f"Comparaison détection {args.date} : {report['result']} "
        f"(baseline {report['baseline_revision']})",
        flush=True,
    )
    return 0 if report["result"] == "identical" else 1


if __name__ == "__main__":
    raise SystemExit(main())
