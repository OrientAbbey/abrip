"""Compare exactement les sorties de détection (événements et incidents) à une référence.

Même approche que ``comparer_curation_reference.py`` : les fichiers identiques sont
validés par SHA-256 ; sinon les lignes sont dispatchées sur disque par hash de ligne
puis comparées exactement par ``EXCEPT ALL`` dans chaque lot. Le hash ne décide
jamais de l'égalité : doublons et nulls restent comparés par DuckDB.

Les tables comparées sont ``analytics/events`` et ``analytics/incidents``. Elles sont
stockées à plat (``analytics/events/*.parquet``) et non partitionnées par date.

* ``events`` est un fichier **cumulatif** fusionné par ``event_id`` : le run candidat
  démarre du même instantané, la comparaison porte donc sur l'ensemble des lignes.
* ``incidents`` est réécrit localement à chaque exécution, mais la publication HF
  fusionne les fichiers (``upload_folder`` sans préfixe de remplacement). La table
  distante est donc l'**union des runs déjà publiés** ; chaque run regroupe ses
  fragments sous un jeton commun (``incidents-<jeton>-*.parquet``). Le comparateur
  ne retient que le groupe du run le plus fourni (le run cible de la référence) et
  consigne les runs écartés avec leur nombre de fichiers et de lignes.

``run_id`` est une métadonnée d'exécution, pas un champ métier : deux runs corrects
produisent des identifiants de run différents pour des événements identiques. La
colonne est donc exclue de la comparaison des événements (les incidents n'en ont pas).

Deux colonnes d'événements ne sont pas reproductibles : ``dataplane_verdict`` et
``dataplane_evidence`` proviennent de sources externes vivantes (RIPE Atlas interroge
la connectivité **au moment de l'appel**, sans fenêtre historique ; IODA et Cloudflare
Radar peuvent être indisponibles). Un verdict ``contradicted`` rétrograde par ailleurs
un ``critical`` en ``watch``. Le rapport profile donc chaque écart : il distingue les
paires expliquées par l'enrichissement (colonnes volatiles, ou rétrogradation
documentée) des écarts réels, et liste les lignes non appariées.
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
import warnings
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
_KEYS = {"analytics/events": "event_id", "analytics/incidents": "incident_id"}
# Colonnes d'exécution : elles changent à chaque run sans changer l'événement.
_COLONNES_IGNOREES = {"analytics/events": frozenset({"run_id"})}
# Colonnes alimentées par des sources externes vivantes : non reproductibles.
_COLONNES_VOLATILES = {
    "analytics/events": frozenset({"dataplane_verdict", "dataplane_evidence"}),
}
# Jeton de run dans le nom des fragments d'incidents.
_INCIDENT_NAME = re.compile(r"^incidents-([0-9a-f]{32})-")
_MEMORY_LIMIT = "4GB"
_TEMP_LIMIT = "4GB"
_TEMP_LIMIT_BYTES = 4 * 1024**3
_DISK_RESERVE_BYTES = 2 * 1024**3
_BUCKET_TARGET_ROWS = 500_000
_BATCH_ROWS = 65_536
_MAX_BUCKETS = 512
_MAX_FILES = 10_000
# Au-delà, le profil détaillé n'est plus produit (seuls les comptages restent).
_MAX_DETAIL_ROWS = 50_000
_MAX_SAMPLES = 10
_MAX_SAMPLE_CHARS = 300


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


def _schema(files: list[Path]) -> pa.Schema | None:
    schemas: dict[str, pa.Schema] = {}
    for path in files:
        schema = pq.ParquetFile(path).schema_arrow.remove_metadata()
        schemas.setdefault(str(schema), schema)
    if len(schemas) > 1:
        raise ValueError("schémas incohérents entre fichiers Parquet d'une partition")
    return next(iter(schemas.values()), None)


def _row_count(files: list[Path]) -> int:
    return sum(int(pq.ParquetFile(path).metadata.num_rows) for path in files)


def _incident_token(path: Path) -> str | None:
    match = _INCIDENT_NAME.match(path.name)
    return match.group(1) if match else None


def _incident_runs(files: list[Path]) -> dict[str | None, list[Path]]:
    groups: dict[str | None, list[Path]] = {}
    for path in files:
        groups.setdefault(_incident_token(path), []).append(path)
    return groups


def _select_incident_run(
    baseline_files: list[Path], candidate_files: list[Path]
) -> tuple[list[Path], dict[str, Any]]:
    """Isole le run cible de la référence parmi les runs fusionnés dans HF.

    Chaque exécution écrit ses incidents sous un jeton commun
    (``incidents-<jeton>-*.parquet``) ; la publication HF fusionne les dossiers
    sans supprimer les anciens fragments. La référence peut donc contenir
    plusieurs runs. On retient le groupe au plus grand nombre de lignes — le run
    cible couvre toute la journée, un ancien run peut n'avoir laissé qu'un
    fragment — puis, à volume égal, le groupe le plus proche du candidat. Les
    groupes écartés sont consignés, avec leurs compteurs, pour que l'exclusion
    soit vérifiable.
    """
    if not baseline_files:
        return baseline_files, {}
    groups = _incident_runs(baseline_files)
    candidate_rows = _row_count(candidate_files)
    candidate_files_count = len(candidate_files)

    def rank(item: tuple[str | None, list[Path]]) -> tuple[int, int, int, str]:
        token, files = item
        rows = _row_count(files)
        # Le run cible est le plus fourni (il couvre toute la journée, alors
        # qu'un ancien run peut n'avoir laissé qu'un fragment). À volume égal,
        # on retient le groupe le plus proche du candidat : c'est le run de la
        # même journée que l'on cherche à reproduire.
        proximity = abs(rows - candidate_rows) if candidate_rows else 0
        return (-rows, proximity, abs(len(files) - candidate_files_count), token or "")

    ordered = sorted(groups.items(), key=rank)
    selected_token, selected = ordered[0]
    runs = [
        {
            "token": token,
            "files": len(files),
            "rows": _row_count(files),
            "selected": token == selected_token,
        }
        for token, files in ordered
    ]
    return selected, {
        "baseline_runs": runs,
        "baseline_files_total": len(baseline_files),
        "baseline_rows_total": _row_count(baseline_files),
        "baseline_files_excluded": len(baseline_files) - len(selected),
        "baseline_rows_excluded": _row_count(baseline_files) - _row_count(selected),
    }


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


def _parquet_list_sql(paths: list[Path]) -> str:
    """Liste littérale de chemins, pour un ``CREATE VIEW`` (non préparable)."""
    return "[" + ", ".join("'" + str(path).replace("'", "''") + "'" for path in paths) + "]"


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


def _scalar(
    connection: duckdb.DuckDBPyConnection,
    query: str,
    params: list[Any] | None = None,
) -> Any:
    result = (
        connection.execute(query, params).fetchone()
        if params is not None
        else connection.execute(query).fetchone()
    )
    if result is None:
        raise RuntimeError("DuckDB returned no comparison result")
    return result[0]


def _difference_rows(
    connection: duckdb.DuckDBPyConnection,
    left: list[Path],
    right: list[Path],
    columns: list[str],
    destination: Path,
) -> None:
    """Écrit les lignes exclusives de ``left`` (déjà comptées, taille bornée)."""
    selected = ", ".join(_quote_identifier(column) for column in columns)
    query = f"""
        SELECT {selected} FROM read_parquet(?) EXCEPT ALL
        SELECT {selected} FROM read_parquet(?)
    """
    with warnings.catch_warnings():
        # Le lot est déjà borné : la copie supplémentaire de l'API DB-API est sans
        # conséquence, et `connection.sql` se heurte aux résultats encore ouverts.
        warnings.filterwarnings("ignore", message="Arrow output on a DB-API result")
        table = connection.execute(
            query, [[str(path) for path in left], [str(path) for path in right]]
        ).to_arrow_table()
    pq.write_table(table, destination, compression="zstd")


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


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value if len(value) <= _MAX_SAMPLE_CHARS else value[:_MAX_SAMPLE_CHARS] + "…"
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value][:20]
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in list(value.items())[:20]}
    return str(value)[:_MAX_SAMPLE_CHARS]


def _fetch_samples(
    connection: duckdb.DuckDBPyConnection,
    table: str,
    other: str,
    columns: list[str],
    key: str,
    limit: int,
) -> list[dict[str, Any]]:
    selected = ", ".join(f"b.{_quote_identifier(column)}" for column in columns)
    key_sql = _quote_identifier(key)
    query = f"""
        SELECT {selected} FROM {table} AS b
        WHERE NOT EXISTS (
            SELECT 1 FROM {other} AS c WHERE c.{key_sql} = b.{key_sql}
        )
        LIMIT {limit}
    """
    rows = connection.execute(query).fetchall()
    return [
        {column: _jsonable(value) for column, value in zip(columns, row, strict=True)}
        for row in rows
    ]


def _fetch_paired_difference_samples(
    connection: duckdb.DuckDBPyConnection,
    join: str,
    columns: list[str],
    limit: int,
) -> list[dict[str, Any]]:
    """Échantillon des paires appariées dont au moins une colonne diverge."""
    differing = " OR ".join(
        f"b.{_quote_identifier(column)} IS DISTINCT FROM c.{_quote_identifier(column)}"
        for column in columns
    )
    selected_b = ", ".join(f"b.{_quote_identifier(column)}" for column in columns)
    selected_c = ", ".join(f"c.{_quote_identifier(column)}" for column in columns)
    query = f"SELECT {selected_b}, {selected_c} FROM {join} WHERE {differing} LIMIT {limit}"
    rows = connection.execute(query).fetchall()
    names_b = [f"baseline_{column}" for column in columns]
    names_c = [f"candidate_{column}" for column in columns]
    names = names_b + names_c
    return [
        {name: _jsonable(value) for name, value in zip(names, row, strict=True)} for row in rows
    ]


def _samples_from_paths(paths: list[Path], limit: int) -> list[dict[str, Any]]:
    if not paths:
        return []
    table = pa.concat_tables([pq.read_table(path) for path in paths]).slice(0, limit)
    return [
        {column: _jsonable(value) for column, value in row.items()} for row in table.to_pylist()
    ]


def _near_match_diagnostic(
    connection: duckdb.DuckDBPyConnection,
    key: str,
    *,
    baseline_relation: str,
    candidate_relation: str,
    limit: int = _MAX_SAMPLES,
) -> dict[str, Any]:
    """Rapproche les lignes seules d'une ligne connue au même ``(détecteur, préfixe, ASN)``.

    Deux runs peuvent dater le même signal différemment (départage d'origine,
    fenêtre d'agrégation) : ``event_id`` change alors que le fond est identique.
    On confronte chaque ligne non appariée à **toutes** les lignes de l'autre
    côté (y compris celles déjà appariées), en ignorant l'ordre des ASN, pour
    distinguer un simple décalage de ``first_seen`` d'un vrai signal présent
    d'un seul côté.
    """
    key_sql = _quote_identifier(key)
    # Le côté « non apparié » vient des fichiers de détail (petits) ; l'autre
    # côté est la table complète, pour retrouver une ligne déjà appariée.
    unpaired_candidate = (
        f"SELECT c.* FROM diff_candidate AS c WHERE NOT EXISTS ("
        f"SELECT 1 FROM {baseline_relation} AS b WHERE b.{key_sql} = c.{key_sql})"
    )
    unpaired_baseline = (
        f"SELECT b.* FROM diff_baseline AS b WHERE NOT EXISTS ("
        f"SELECT 1 FROM {candidate_relation} AS c WHERE c.{key_sql} = b.{key_sql})"
    )
    same_signal = "c.detector = b.detector AND c.prefix = b.prefix AND list_sort(c.asns_involved) = list_sort(b.asns_involved)"
    candidate_join = f"({unpaired_candidate}) AS c JOIN {baseline_relation} AS b ON {same_signal}"
    baseline_join = f"({unpaired_baseline}) AS b JOIN {candidate_relation} AS c ON {same_signal}"
    candidate_rows = int(
        _scalar(connection, f"SELECT count(DISTINCT c.{key_sql}) FROM {candidate_join}")
    )
    baseline_rows = int(
        _scalar(connection, f"SELECT count(DISTINCT b.{key_sql}) FROM {baseline_join}")
    )
    reversed_rows = int(
        _scalar(
            connection,
            f"SELECT count(DISTINCT c.{key_sql}) FROM {candidate_join} "
            f"WHERE c.asns_involved IS DISTINCT FROM b.asns_involved",
        )
    )
    rows = connection.execute(
        f"""
        SELECT c.detector, c.prefix, c.asns_involved AS candidate_asns,
               b.asns_involved AS baseline_asns,
               c.first_seen AS candidate_first_seen,
               b.first_seen AS baseline_first_seen
        FROM {candidate_join}
        ORDER BY c.detector, c.prefix, c.first_seen
        LIMIT {limit}
        """
    ).fetchall()
    samples = [
        {
            "detector": row[0],
            "prefix": row[1],
            "candidate_asns": _jsonable(row[2]),
            "baseline_asns": _jsonable(row[3]),
            "candidate_first_seen": _jsonable(row[4]),
            "baseline_first_seen": _jsonable(row[5]),
        }
        for row in rows
    ]
    return {
        "candidate_rows_with_near_match": candidate_rows,
        "baseline_rows_with_near_match": baseline_rows,
        "reversed_asn_rows": reversed_rows,
        "samples": samples,
    }


def _profile_differences(
    connection: duckdb.DuckDBPyConnection,
    baseline_rows: list[Path],
    candidate_rows: list[Path],
    columns: list[str],
    *,
    key: str,
    volatile: frozenset[str],
    baseline_relation: str | None = None,
    candidate_relation: str | None = None,
) -> dict[str, Any]:
    """Décrit les écarts : colonnes divergentes, paires expliquées, lignes seules."""
    near_matches: dict[str, Any] = {}
    if not baseline_rows or not candidate_rows:
        # Un côté n'a aucune ligne exclusive : aucune paire possible, seules les
        # lignes de l'autre côté sont non appariées.
        side_rows = baseline_rows or candidate_rows
        schema = pq.read_table(side_rows[0]).schema
        empty = schema.empty_table()
        # Le côté non vide porte les lignes exclusives ; on le conserve pour le
        # rapprochement par signal, l'autre côté restant vide.
        if baseline_rows:
            connection.register(
                "diff_baseline",
                pa.concat_tables([pq.read_table(path) for path in baseline_rows]),
            )
            connection.register("diff_candidate", empty)
        else:
            connection.register("diff_baseline", empty)
            connection.register(
                "diff_candidate",
                pa.concat_tables([pq.read_table(path) for path in candidate_rows]),
            )
        side = "baseline" if baseline_rows else "candidate"
        if (
            key == "event_id"
            and {"detector", "prefix", "asns_involved", "first_seen"} <= set(columns)
            and baseline_relation
            and candidate_relation
        ):
            near_matches = _near_match_diagnostic(
                connection,
                key,
                baseline_relation=baseline_relation,
                candidate_relation=candidate_relation,
            )
        return {
            "paired": True,
            "paired_rows": 0,
            "unpaired_baseline_rows": _row_count(baseline_rows),
            "unpaired_candidate_rows": _row_count(candidate_rows),
            "column_differences": {},
            "difference_groups": [],
            "severity_changes": 0,
            "severity_rule_violations": 0,
            "explained_by_enrichment": False,
            "near_matches": near_matches,
            "unpaired_baseline_samples": _samples_from_paths(baseline_rows, _MAX_SAMPLES)
            if side == "baseline"
            else [],
            "unpaired_candidate_samples": _samples_from_paths(candidate_rows, _MAX_SAMPLES)
            if side == "candidate"
            else [],
        }
    connection.register(
        "diff_baseline",
        pa.concat_tables([pq.read_table(path) for path in baseline_rows]),
    )
    connection.register(
        "diff_candidate",
        pa.concat_tables([pq.read_table(path) for path in candidate_rows]),
    )
    key_sql = _quote_identifier(key)
    join = f"diff_baseline AS b JOIN diff_candidate AS c ON b.{key_sql} = c.{key_sql}"

    duplicated = int(
        _scalar(
            connection,
            f"SELECT count(*) FROM ("
            f"SELECT {key_sql} FROM diff_baseline GROUP BY 1 HAVING count(*) > 1"
            f")",
        )
    )
    if duplicated:
        return {
            "paired": False,
            "reason": "clés dupliquées dans la référence",
            "unpaired_baseline_rows": _row_count(baseline_rows),
            "unpaired_candidate_rows": _row_count(candidate_rows),
        }

    signature = (
        "concat_ws(',', "
        + ", ".join(
            f"CASE WHEN b.{_quote_identifier(column)} IS DISTINCT FROM "
            f"c.{_quote_identifier(column)} THEN '{column}' END"
            for column in columns
        )
        + ")"
    )
    groups = [
        {
            "columns": sorted(str(row[0]).split(",")),
            "rows": int(row[1]),
            "explained_by_enrichment": set(str(row[0]).split(",")) <= (volatile | {"severity"}),
        }
        for row in connection.execute(
            f"SELECT {signature} AS differing, count(*) FROM {join} GROUP BY 1 ORDER BY 2 DESC"
        ).fetchall()
    ]
    aggregates = ", ".join(
        f"count(*) FILTER (WHERE b.{_quote_identifier(column)} IS DISTINCT FROM "
        f"c.{_quote_identifier(column)})"
        for column in columns
    )
    counts = connection.execute(f"SELECT count(*), {aggregates} FROM {join}").fetchone()
    assert counts is not None
    paired_rows = int(counts[0])
    column_differences = {
        column: int(count) for column, count in zip(columns, counts[1:], strict=True) if count
    }

    severity_changes = 0
    severity_rule_violations: int | None = None
    if "severity" in columns and "dataplane_verdict" in columns:
        severity_changes = int(
            _scalar(
                connection,
                f"SELECT count(*) FROM {join} WHERE b.severity IS DISTINCT FROM c.severity",
            )
        )
        # Seule transition admise : un `critical` rétrogradé en `watch` du côté dont
        # le verdict est `contradicted` (règle documentée de l'enrichissement).
        severity_rule_violations = int(
            _scalar(
                connection,
                f"""
                SELECT count(*) FROM {join}
                WHERE b.severity IS DISTINCT FROM c.severity
                  AND NOT (
                    (b.severity = 'watch' AND c.severity = 'critical'
                     AND b.dataplane_verdict = 'contradicted')
                    OR (c.severity = 'watch' AND b.severity = 'critical'
                        AND c.dataplane_verdict = 'contradicted')
                  )
                """,
            )
        )

    unpaired_baseline = int(
        _scalar(
            connection,
            f"SELECT count(*) FROM diff_baseline AS b WHERE NOT EXISTS ("
            f"SELECT 1 FROM diff_candidate AS c WHERE c.{key_sql} = b.{key_sql})",
        )
    )
    unpaired_candidate = int(
        _scalar(
            connection,
            f"SELECT count(*) FROM diff_candidate AS c WHERE NOT EXISTS ("
            f"SELECT 1 FROM diff_baseline AS b WHERE b.{key_sql} = c.{key_sql})",
        )
    )

    explained = (
        unpaired_baseline == 0
        and unpaired_candidate == 0
        and severity_rule_violations in (None, 0)
        and all(group["explained_by_enrichment"] for group in groups)
    )
    near_matches = {}
    if (
        key == "event_id"
        and {"detector", "prefix", "asns_involved", "first_seen"} <= set(columns)
        and baseline_relation
        and candidate_relation
    ):
        near_matches = _near_match_diagnostic(
            connection,
            key,
            baseline_relation=baseline_relation,
            candidate_relation=candidate_relation,
        )
    return {
        "paired": True,
        "paired_rows": paired_rows,
        "unpaired_baseline_rows": unpaired_baseline,
        "unpaired_candidate_rows": unpaired_candidate,
        "column_differences": column_differences,
        "difference_groups": groups,
        "severity_changes": severity_changes,
        "severity_rule_violations": severity_rule_violations,
        "explained_by_enrichment": explained,
        "difference_samples": _fetch_paired_difference_samples(
            connection, join, columns, _MAX_SAMPLES
        ),
        "near_matches": near_matches,
        "unpaired_baseline_samples": _fetch_samples(
            connection, "diff_baseline", "diff_candidate", columns, key, _MAX_SAMPLES
        )
        if unpaired_baseline
        else [],
        "unpaired_candidate_samples": _fetch_samples(
            connection, "diff_candidate", "diff_baseline", columns, key, _MAX_SAMPLES
        )
        if unpaired_candidate
        else [],
    }


def _bucketed_differences(
    base_files: list[Path],
    candidate_files: list[Path],
    columns: list[str],
    *,
    table: str,
    workspace: Path,
    target_rows: int,
    key: str,
    volatile: frozenset[str],
) -> dict[str, Any]:
    base_rows = _row_count(base_files)
    candidate_rows = _row_count(candidate_files)
    report: dict[str, Any] = {
        "baseline_only_rows": 0,
        "candidate_only_rows": 0,
        "bucket_count": 0,
        "largest_bucket_rows": 0,
    }
    if not base_files:
        report["candidate_only_rows"] = candidate_rows
        return report
    if not candidate_files:
        report["baseline_only_rows"] = base_rows
        return report

    bucket_count = _bucket_count(max(base_rows, candidate_rows), target_rows)
    stage_root = Path(tempfile.mkdtemp(prefix=f"{table.replace('/', '-')}-", dir=workspace))
    base_stage = stage_root / "baseline"
    candidate_stage = stage_root / "candidate"
    details_stage = stage_root / "details"
    for directory in (base_stage, candidate_stage, details_stage):
        directory.mkdir()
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
            baseline_details: list[Path] = []
            candidate_details: list[Path] = []
            details_budget = _MAX_DETAIL_ROWS
            details_truncated = False
            for bucket in range(bucket_count):
                left_path = base_buckets.get(bucket)
                right_path = candidate_buckets.get(bucket)
                left = [left_path] if left_path else []
                right = [right_path] if right_path else []
                left_rows = base_bucket_rows.get(bucket, 0)
                right_rows = candidate_bucket_rows.get(bucket, 0)
                largest_bucket_rows = max(largest_bucket_rows, left_rows, right_rows)
                base_count = _differences(connection, left, right, columns)
                candidate_count = _differences(connection, right, left, columns)
                baseline_only += base_count
                candidate_only += candidate_count
                if not details_truncated:
                    needed = base_count + candidate_count
                    if needed <= details_budget:
                        if base_count:
                            destination = details_stage / f"baseline-{bucket}.parquet"
                            _difference_rows(connection, left, right, columns, destination)
                            baseline_details.append(destination)
                        if candidate_count:
                            destination = details_stage / f"candidate-{bucket}.parquet"
                            _difference_rows(connection, right, left, columns, destination)
                            candidate_details.append(destination)
                        details_budget -= needed
                    elif needed:
                        details_truncated = True
                if left_path:
                    left_path.unlink()
                if right_path:
                    right_path.unlink()

            report["baseline_only_rows"] = baseline_only
            report["candidate_only_rows"] = candidate_only
            report["bucket_count"] = bucket_count
            report["largest_bucket_rows"] = largest_bucket_rows
            if details_truncated:
                report["diagnosis"] = {
                    "paired": False,
                    "reason": "écarts trop nombreux pour un profil détaillé",
                    "detail_limit_rows": _MAX_DETAIL_ROWS,
                }
            elif baseline_only or candidate_only:
                # Vues sur les tables complètes, pour rapprocher une ligne seule
                # d'une ligne déjà appariée (re-détection datée autrement).
                connection.execute(
                    "CREATE VIEW full_baseline AS SELECT * FROM read_parquet("
                    f"{_parquet_list_sql(base_files)})",
                )
                connection.execute(
                    "CREATE VIEW full_candidate AS SELECT * FROM read_parquet("
                    f"{_parquet_list_sql(candidate_files)})",
                )
                report["diagnosis"] = _profile_differences(
                    connection,
                    baseline_details,
                    candidate_details,
                    columns,
                    key=key,
                    volatile=volatile,
                    baseline_relation="full_baseline",
                    candidate_relation="full_candidate",
                )
        finally:
            connection.close()
        return report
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
        selection: dict[str, Any] = {}
        if table == "analytics/incidents":
            base_files, selection = _select_incident_run(base_files, candidate_files)
        base_schema = _schema(base_files)
        candidate_schema = _schema(candidate_files)
        base_rows = _row_count(base_files)
        candidate_rows = _row_count(candidate_files)
        details: dict[str, Any] = {"bucket_count": 0, "largest_bucket_rows": 0}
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
            details = _bucketed_differences(
                base_files,
                candidate_files,
                columns,
                table=table,
                workspace=temp_directory,
                target_rows=bucket_target_rows,
                key=_KEYS[table],
                volatile=_COLONNES_VOLATILES.get(table, frozenset()),
            )
            base_only = int(details.pop("baseline_only_rows"))
            candidate_only = int(details.pop("candidate_only_rows"))
            method = "bucketed_except_all"

        tables[table] = {
            "matches": base_schema == candidate_schema and base_only == candidate_only == 0,
            "method": method,
            "ignored_columns": sorted(ignored),
            "volatile_columns": sorted(_COLONNES_VOLATILES.get(table, frozenset())),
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
            **selection,
        }

    result = all(table["matches"] for table in tables.values())
    mismatched = [table for table in tables.values() if not table["matches"]]
    explained = bool(mismatched) and all(
        isinstance(table.get("diagnosis"), dict)
        and table["diagnosis"].get("explained_by_enrichment") is True
        for table in mismatched
    )
    return {
        "result": "identical" if result else "different",
        "explained_by_enrichment": explained,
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
