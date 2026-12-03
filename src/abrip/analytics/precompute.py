"""Précalcul de la table des préfixes par AS.

La fiche d'un AS demande aujourd'hui un parcours de `bgp_elements` regroupé par
préfixe (1,1 s à 50 M de lignes). Une seule passe produit une table
`(asn, prefix)` réutilisable par toutes les fiches ; l'API retombe sur le calcul
direct si la table est absente ou périmée.

La table est partitionnée par date : chaque job journalier du workflow cloud ne
voit qu'une journée et peut ainsi publier sa partition sans écraser celle des
autres jours. L'API agrège ensuite les partitions.
"""

from __future__ import annotations

import shutil
from datetime import date
from pathlib import Path
from typing import Any

from abrip.config import Settings
from abrip.logging_conf import get_logger
from abrip.storage.catalog import Catalog, RunContext

log = get_logger(__name__)

ASN_PREFIX_STATS = "asn_prefix_stats"

_SQL = """
COPY (
    SELECT origin_asn AS asn, prefix, peer_asn,
           count(*) AS updates,
           min(ts) AS first_seen,
           max(ts) AS last_seen
    FROM read_parquet([{source}], union_by_name = true)
    WHERE elem_type = 'A' AND origin_asn IS NOT NULL
    GROUP BY 1, 2, 3
) TO '{target}' (FORMAT PARQUET, COMPRESSION ZSTD)
"""

_PROJECT_COLUMNS = "elem_type, origin_asn, prefix, peer_asn, ts"
_PREFIX_BUCKETS = 128


def _sql_path(path: Path) -> str:
    return path.as_posix().replace("'", "''")


def _source_sql(paths: list[Path]) -> str:
    return "[" + ", ".join(f"'{_sql_path(path)}'" for path in paths) + "]"


def _write_projected_buckets(con: Any, sources: list[Path], destination: Path) -> list[Path]:
    """Projette les sources et les répartit par préfixe sans agrégation."""
    source = _source_sql(sources)
    con.execute(
        f"""
        COPY (
            SELECT {_PROJECT_COLUMNS},
                   hash(prefix) % {_PREFIX_BUCKETS} AS prefix_bucket
            FROM read_parquet({source}, union_by_name = true)
        ) TO '{_sql_path(destination)}'
        (FORMAT PARQUET, PARTITION_BY (prefix_bucket), COMPRESSION ZSTD)
        """
    )
    return sorted(destination.glob("prefix_bucket=*/*.parquet"))


def _dates_curees(settings: Settings) -> list[date]:
    """Dates présentes dans `curated/bgp_elements`, de la plus ancienne à la plus récente."""
    root = settings.curated_dir / "bgp_elements"
    dates: list[date] = []
    for directory in root.glob("date=*"):
        if not directory.is_dir():
            continue
        try:
            dates.append(date.fromisoformat(directory.name.split("=", 1)[1]))
        except ValueError:
            continue
    return sorted(dates)


def _newest_source(settings: Settings, day: date) -> float:
    root = settings.curated_dir / "bgp_elements" / f"date={day.isoformat()}"
    return max(
        (path.stat().st_mtime for path in root.rglob("*.parquet") if path.is_file()),
        default=0.0,
    )


def stats_is_current(settings: Settings, day: date | None = None) -> bool:
    """Vrai si les journées curées possèdent leur partition de précalcul.

    Avec ``day``, seule cette journée est vérifiée. Sans ``day``, toutes les
    journées curées doivent avoir leur partition ; la plus récente doit aussi
    être plus récente que ses fichiers sources. Vérifier toutes les journées
    évite qu'un calcul partiel — ``--day`` sur un poste de développement —
    fasse passer une table incomplète pour à jour et sous-compte
    silencieusement les fiches AS.
    """
    dates = _dates_curees(settings)
    if not dates:
        return False
    cibles = [day] if day is not None else dates
    directory = settings.analytics_dir / ASN_PREFIX_STATS
    for current in cibles:
        target = directory / f"date={current.isoformat()}" / "part-00000.parquet"
        if not target.exists() or target.stat().st_mtime < _newest_source(settings, current):
            return False
    return True


def build_asn_prefix_stats(
    settings: Settings, catalog: Catalog, day: date | None = None
) -> dict[str, int]:
    """Écrit une partition par journée curée, atomiquement ; idempotent.

    Sans ``day``, toutes les journées disponibles sont traitées. Avec ``day``,
    seul ce jour est (re)calculé : c'est le mode utilisé par le job journalier.
    """
    import duckdb

    dates = [day] if day is not None else _dates_curees(settings)
    if not dates:
        return {"rows": 0}

    directory = settings.analytics_dir / ASN_PREFIX_STATS
    directory.mkdir(parents=True, exist_ok=True)
    # Ancienne table globale : la conserver doublerait les compteurs lus par l'API.
    for obsolete in directory.glob("*.parquet"):
        obsolete.unlink()
    total = 0

    with RunContext(catalog, "analytics.asn_prefix_stats", day=str(day or "all")):
        for current in dates:
            source_root = settings.curated_dir / "bgp_elements" / f"date={current.isoformat()}"
            sources = sorted(source_root.rglob("*.parquet"))
            if not sources:
                continue
            target_dir = directory / f"date={current.isoformat()}"
            target_dir.mkdir(parents=True, exist_ok=True)
            workdir = directory / f".tmp-{current.isoformat()}"
            shutil.rmtree(workdir, ignore_errors=True)
            workdir.mkdir(parents=True)
            projected_dir = workdir / "projected"
            projected_dir.mkdir()
            aggregate_dir = workdir / "aggregates"
            aggregate_dir.mkdir()
            target_tmp = target_dir / ".part-00000.tmp.parquet"
            con = duckdb.connect()
            try:
                con.execute("SET memory_limit = ?", [settings.etl.sort_memory_limit])
                con.execute("SET temp_directory = ?", [str(workdir / "spill")])
                con.execute("SET threads = 1")
                con.execute("SET preserve_insertion_order = false")
                buckets = _write_projected_buckets(con, sources, projected_dir)
                aggregate_parts: list[Path] = []
                for index, bucket in enumerate(buckets):
                    aggregate = aggregate_dir / f"part-{index:05d}.parquet"
                    source = f"'{_sql_path(bucket)}'"
                    con.execute(_SQL.format(source=source, target=_sql_path(aggregate)))
                    aggregate_parts.append(aggregate)

                if not aggregate_parts:
                    continue
                con.execute(
                    f"""
                    COPY (SELECT * FROM read_parquet({_source_sql(aggregate_parts)}))
                    TO '{_sql_path(target_tmp)}'
                    (FORMAT PARQUET, COMPRESSION ZSTD)
                    """
                )
                row = con.execute(
                    f"SELECT count(*) FROM read_parquet('{_sql_path(target_tmp)}')"
                ).fetchone()
                total += int(row[0]) if row else 0
            except Exception:
                target_tmp.unlink(missing_ok=True)
                raise
            finally:
                con.close()
                shutil.rmtree(workdir, ignore_errors=True)
            target_tmp.replace(target_dir / "part-00000.parquet")

    log.info("précalcul des préfixes par AS terminé", extra={"rows": total})
    return {"rows": total}
