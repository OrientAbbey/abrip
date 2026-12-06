"""Passage de la couche brute à la couche curée.

Contrat d'idempotence : une partition ``(date, collector)`` retraitée est
**remplacée** atomiquement. Rejouer une plage ne crée jamais de doublon, ce qui
autorise à relancer le pipeline sans réfléchir après un incident.
"""

from __future__ import annotations

import gc
import os
import shutil
import time
from collections import defaultdict
from collections.abc import Iterable, Iterator
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import polars as pl

from abrip.config import Settings
from abrip.etl.mrt_parser import MRTParser, get_parser
from abrip.etl.pch_parser import PchTextDumpParser
from abrip.ingestion.ris_live import ris_live_to_elements
from abrip.logging_conf import get_logger
from abrip.models import BGP_ELEMENTS_SCHEMA, RIB_SNAPSHOT_SCHEMA
from abrip.storage.catalog import Catalog, RunContext
from abrip.storage.parquet import ParquetBatchWriter, partition_path, sort_partition, write_frame

log = get_logger(__name__)


def _parser_for(settings: Settings, collector: str) -> MRTParser:
    """Le format PCH (texte Cisco) diffère du MRT : pas de repli configurable,
    c'est le seul parseur qui sait le lire — voir ``etl.pch_parser`` (L2)."""
    entry = next((c for c in settings.collectors if c.name == collector), None)
    if entry is not None and entry.project == "pch":
        return PchTextDumpParser()
    return get_parser(settings.etl.parser)


def _raw_files(
    settings: Settings, day: date, collectors: list[str] | None
) -> list[tuple[Path, str, str]]:
    """Retourne les triplets (chemin, collecteur, type) de la couche brute pour un jour."""
    found: list[tuple[Path, str, str]] = []
    if not settings.raw_dir.exists():
        return found
    for collector_dir in sorted(settings.raw_dir.iterdir()):
        if not collector_dir.is_dir():
            continue
        if collectors and collector_dir.name not in collectors:
            continue
        for type_dir in sorted(collector_dir.iterdir()):
            partition = type_dir / f"date={day.isoformat()}"
            if not partition.exists():
                continue
            for file in sorted(partition.iterdir()):
                if file.name.endswith(".part"):
                    continue
                found.append((file, collector_dir.name, type_dir.name))
    return found


def curate_file(
    path: Path, collector: str, settings: Settings, parser: MRTParser | None = None
) -> Iterator[dict]:
    """Parse un fichier et applique les filtres de configuration."""
    engine = parser or get_parser(settings.etl.parser)
    drop_v6 = settings.etl.drop_ipv6
    keep_communities = settings.etl.keep_communities
    for record in engine.parse(path, collector):
        if drop_v6 and record["prefix_ip_version"] == 6:
            continue
        if not keep_communities:
            record["communities"] = None
        yield record


# Au-delà de deux fichiers, le parsing est parallélisé : un fichier d'updates
# de 5 min contient ~90 000 éléments et prend ~1 s, mais une journée en contient
# des dizaines de millions. Quatre processus suffisent sur un runner GitHub.
_PARALLELE_MAX = 4
_SEUIL_PARALLELE = 2
_BATCH_WORKER = 200_000


class _Chrono:
    """Itérateur qui accumule le temps passé à produire ses éléments (lecture/parse).

    L'écriture est alors ``durée totale - temps de production`` : ParquetBatchWriter
    consomme l'itérateur et encode des lots, sans étape intermédiaire.
    """

    def __init__(self, source: Iterator[dict]) -> None:
        self._source = source
        self.seconds = 0.0

    def __iter__(self) -> _Chrono:
        return self

    def __next__(self) -> dict:
        depart = time.perf_counter()
        try:
            return next(self._source)
        finally:
            self.seconds += time.perf_counter() - depart


@dataclass
class _EcritureMesure:
    """Lignes écrites et temps séparés entre production et écriture."""

    rows: int
    parse_seconds: float
    write_seconds: float


def _worker_elements(
    tache: tuple[Path, str, MRTParser, Path, int, bool, bool, int, str],
) -> _EcritureMesure:
    """Cure un fichier dans un fragment Parquet distinct (processus isolé)."""
    (
        chemin,
        collecteur,
        parser,
        dossier,
        index,
        drop_v6,
        keep_communities,
        batch_rows,
        compression,
    ) = tache
    settings = cast(
        Any,
        SimpleNamespace(etl=SimpleNamespace(drop_ipv6=drop_v6, keep_communities=keep_communities)),
    )
    chrono = _Chrono(curate_file(chemin, collecteur, settings, parser))
    with ParquetBatchWriter(
        dossier,
        BGP_ELEMENTS_SCHEMA,
        batch_rows=batch_rows,
        compression=compression,
        prefix=f"part-{index:05d}",
    ) as writer:
        depart = time.perf_counter()
        writer.extend(chrono)
        total = time.perf_counter() - depart
    return _EcritureMesure(writer.rows_written, chrono.seconds, total - chrono.seconds)


def _worker_rib(
    tache: tuple[Path, str, MRTParser, Path, int, int, str, datetime],
) -> int:
    """Cure un fichier RIB dans un fragment Parquet distinct."""
    chemin, collecteur, parser, dossier, index, batch_rows, compression, snapshot = tache
    with ParquetBatchWriter(
        dossier,
        RIB_SNAPSHOT_SCHEMA,
        batch_rows=batch_rows,
        compression=compression,
        prefix=f"part-{index:05d}",
    ) as writer:
        for record in parser.parse(chemin, collecteur):
            if record["elem_type"] not in ("A", "R"):
                continue
            writer.add(
                {
                    "snapshot_ts": record["ts"] or snapshot,
                    "collector": collecteur,
                    "peer_asn": record["peer_asn"],
                    "prefix": record["prefix"],
                    "prefix_ip_version": record["prefix_ip_version"],
                    "prefix_len": record["prefix_len"],
                    "origin_asn": record["origin_asn"],
                    "as_path_dedup": record["as_path_dedup"],
                    "as_path_len": record["as_path_len"],
                }
            )
    return writer.rows_written


def _parallele(taches: list) -> list[_EcritureMesure]:
    with ProcessPoolExecutor(max_workers=min(_PARALLELE_MAX, len(taches))) as pool:
        return list(pool.map(_worker_elements, taches))


@dataclass(frozen=True)
class _PartitionWrite:
    """Partition écrite, à enregistrer dans le catalogue par le processus père."""

    table: str
    path: Path
    rows: int
    size_bytes: int


@dataclass
class _CollectorOutcome:
    """Résultat d'un collecteur curé, transportable entre processus."""

    collector: str
    elements: int
    rib_rows: int
    writes: list[_PartitionWrite]
    sort_seconds: float = 0.0
    rib_seconds: float = 0.0


def _register_outcome(catalog: Catalog, outcome: _CollectorOutcome, run_id: str) -> None:
    """Enregistre les partitions d'un collecteur dans le catalogue.

    Réservé au processus père : le catalogue DuckDB n'accepte qu'un écrivain à la
    fois, les workers ne font que produire des fichiers.
    """
    for write in outcome.writes:
        catalog.register_partition(
            write.table, str(write.path), write.rows, write.size_bytes, run_id
        )


def _write_elements_parallele(
    settings: Settings, day: date, grouped: dict[str, list[tuple[Path, str]]]
) -> dict[str, int]:
    """Parse tous les fichiers de tous les collecteurs dans un pool unique.

    Un seul pool de ``_PARALLELE_MAX`` processus traite les fichiers de tous les
    collecteurs : le débit de parsing reste celui du runner, mais les collecteurs
    ne s'attendent plus les uns les autres. Le tri et le RIB, eux, sont lancés
    ensuite par collecteur (voir ``_finalize_collectors``).
    """
    counts = {collector: 0 for collector in grouped}
    taches: list[tuple] = []
    for collector, entries in grouped.items():
        target = partition_path(
            settings.curated_dir, "bgp_elements", date=day.isoformat(), collector=collector
        )
        for stale in target.glob("*.parquet"):  # idempotence
            stale.unlink()
        parser = _parser_for(settings, collector)
        for index, (path, _file_type) in enumerate(entries):
            taches.append(
                (
                    path,
                    collector,
                    parser,
                    target,
                    index,
                    settings.etl.drop_ipv6,
                    settings.etl.keep_communities,
                    min(settings.etl.batch_rows, _BATCH_WORKER),
                    settings.etl.compression,
                )
            )
    if not taches:
        return counts
    parse_seconds = 0.0
    write_seconds = 0.0
    with ProcessPoolExecutor(max_workers=min(_PARALLELE_MAX, len(taches))) as pool:
        for tache, mesure in zip(taches, pool.map(_worker_elements, taches), strict=True):
            counts[tache[1]] += mesure.rows
            parse_seconds += mesure.parse_seconds
            write_seconds += mesure.write_seconds
    log.info(
        "curation: détail du temps fichiers=%d parse_s=%.3f écriture_s=%.3f",
        len(taches),
        parse_seconds,
        write_seconds,
        extra={
            "event": "curation_parse_write_split",
            "fichiers": len(taches),
            "parse_seconds": round(parse_seconds, 3),
            "write_seconds": round(write_seconds, 3),
        },
    )
    return counts


def _worker_collector_finalize(
    tache: tuple[Settings, date, str, int, bool],
) -> _CollectorOutcome:
    """Trie les éléments d'un collecteur et écrit ses instantanés RIB.

    Worker de processus : aucun accès au catalogue, seulement au disque.
    """
    settings, day, collector, elements, synthetic = tache
    writes: list[_PartitionWrite] = []
    sort_seconds = 0.0
    if elements:
        target = partition_path(
            settings.curated_dir, "bgp_elements", date=day.isoformat(), collector=collector
        )
        if settings.etl.sort_partitions:
            sort_started = time.perf_counter()
            sort_partition(
                target,
                row_group_size=settings.etl.row_group_size,
                memory_limit=settings.etl.sort_memory_limit,
                compression=settings.etl.compression,
                threads=settings.etl.sort_threads,
                max_temp_size=settings.etl.sort_max_temp_size,
                engine=settings.etl.sort_engine,
            )
            sort_seconds = time.perf_counter() - sort_started
        writes.append(
            _PartitionWrite(
                "bgp_elements",
                target,
                elements,
                sum(f.stat().st_size for f in target.glob("*.parquet")),
            )
        )
    rib_started = time.perf_counter()
    rib = _write_rib(settings, day, collector, synthetic)
    rib_seconds = time.perf_counter() - rib_started
    if rib is not None:
        writes.append(rib)
    return _CollectorOutcome(
        collector=collector,
        elements=elements,
        rib_rows=rib.rows if rib is not None else 0,
        writes=writes,
        sort_seconds=sort_seconds,
        rib_seconds=rib_seconds,
    )


def _finalize_collectors(
    settings: Settings,
    day: date,
    grouped: dict[str, list[tuple[Path, str]]],
    counts: dict[str, int],
    workers: int,
) -> list[_CollectorOutcome]:
    """Trie et clôt chaque collecteur, en parallèle borné si demandé."""
    taches = [(settings, day, collector, counts.get(collector, 0), False) for collector in grouped]
    if workers <= 1 or len(taches) <= 1:
        return [_worker_collector_finalize(tache) for tache in taches]
    with ProcessPoolExecutor(max_workers=min(workers, len(taches))) as pool:
        return list(pool.map(_worker_collector_finalize, taches))


def curate_day(
    settings: Settings,
    catalog: Catalog,
    day: date,
    collectors: list[str] | None = None,
    run_id: str = "",
    synthetic: bool = False,
) -> dict[str, int]:
    """Cure une journée : écrit ``bgp_elements`` et ``rib_snapshots``."""
    day_started = time.perf_counter()
    discovery_started = time.perf_counter()
    files = _raw_files(settings, day, collectors)
    discovery_seconds = time.perf_counter() - discovery_started

    if synthetic and not files:
        names = collectors or [c.name for c in settings.enabled_collectors()]
        files = [(Path(f"synthetic-{day:%Y%m%d}-{name}.mrt"), name, "updates") for name in names]

    if not files:
        log.warning(
            "aucun fichier brut",
            extra={
                "event": "curation_day_finished",
                "date": day.isoformat(),
                "elements": 0,
                "rib_rows": 0,
                "input_files": 0,
                "discovery_duration_s": round(discovery_seconds, 3),
                "duration_s": round(time.perf_counter() - day_started, 3),
            },
        )
        return {"elements": 0, "rib_rows": 0}

    input_bytes = sum(path.stat().st_size for path, _, _ in files if path.is_file())
    log.info(
        "curation: entrées inventoriées date=%s discovery_s=%.3f fichiers=%d octets=%d",
        day.isoformat(),
        discovery_seconds,
        len(files),
        input_bytes,
        extra={
            "event": "curation_inputs_ready",
            "date": day.isoformat(),
            "discovery_duration_s": round(discovery_seconds, 3),
            "input_files": len(files),
            "input_bytes": input_bytes,
        },
    )
    grouped: dict[str, list[tuple[Path, str]]] = defaultdict(list)
    for path, collector, file_type in files:
        grouped[collector].append((path, file_type))

    totals = {"elements": 0, "rib_rows": 0}
    workers = max(1, int(getattr(settings.etl, "collector_workers", 1) or 1))

    if not synthetic and workers > 1 and len(grouped) > 1:
        # Parsing de tous les collecteurs dans un pool unique, puis tri et RIB
        # de chaque collecteur dans un pool borné : les collecteurs ne
        # s'attendent plus et les tris se recouvrent. Le catalogue reste écrit
        # par le processus père, seul écrivain DuckDB.
        parse_started = time.perf_counter()
        counts = _write_elements_parallele(settings, day, grouped)
        parse_seconds = time.perf_counter() - parse_started
        log.info(
            "curation: parsing, normalisation et écriture terminés "
            "duration_s=%.3f fichiers=%d éléments=%d",
            parse_seconds,
            len(files),
            sum(counts.values()),
            extra={
                "event": "curation_parse_write_finished",
                "duration_s": round(parse_seconds, 3),
                "input_files": len(files),
                "elements": sum(counts.values()),
            },
        )
        for outcome in _finalize_collectors(settings, day, grouped, counts, workers):
            register_started = time.perf_counter()
            _register_outcome(catalog, outcome, run_id)
            register_seconds = time.perf_counter() - register_started
            totals["elements"] += outcome.elements
            totals["rib_rows"] += outcome.rib_rows
            log.info(
                "collecteur curé: collecteur=%s éléments=%d lignes_rib=%d "
                "tri_s=%.3f rib_s=%.3f catalogue_s=%.3f",
                outcome.collector,
                outcome.elements,
                outcome.rib_rows,
                outcome.sort_seconds,
                outcome.rib_seconds,
                register_seconds,
                extra={
                    "collecteur": outcome.collector,
                    "elements": outcome.elements,
                    "rib_rows": outcome.rib_rows,
                    "sort_duration_s": round(outcome.sort_seconds, 3),
                    "rib_duration_s": round(outcome.rib_seconds, 3),
                    "catalog_duration_s": round(register_seconds, 3),
                },
            )
    else:
        for collector, entries in grouped.items():
            parse_started = time.perf_counter()
            parser = get_parser("synthetic") if synthetic else _parser_for(settings, collector)
            target = partition_path(
                settings.curated_dir, "bgp_elements", date=day.isoformat(), collector=collector
            )
            for stale in target.glob("*.parquet"):  # idempotence
                stale.unlink()

            if not synthetic and len(entries) > _SEUIL_PARALLELE:
                taches = [
                    (
                        path,
                        collector,
                        parser,
                        target,
                        index,
                        settings.etl.drop_ipv6,
                        settings.etl.keep_communities,
                        min(settings.etl.batch_rows, _BATCH_WORKER),
                        settings.etl.compression,
                    )
                    for index, (path, _file_type) in enumerate(entries)
                ]
                mesures = _parallele(taches)
                rows_written = sum(mesure.rows for mesure in mesures)
                detail_parse = sum(mesure.parse_seconds for mesure in mesures)
                detail_write = sum(mesure.write_seconds for mesure in mesures)
            else:
                with ParquetBatchWriter(
                    target,
                    BGP_ELEMENTS_SCHEMA,
                    batch_rows=settings.etl.batch_rows,
                    compression=settings.etl.compression,
                ) as writer:
                    detail_parse = 0.0
                    detail_write = 0.0
                    for path, _file_type in entries:
                        if synthetic:
                            from abrip.demo.generator import generate_day

                            writer.extend(
                                generate_day(collector, datetime.combine(day, datetime.min.time()))
                            )
                            continue
                        chrono = _Chrono(curate_file(path, collector, settings, parser))
                        depart = time.perf_counter()
                        writer.extend(chrono)
                        total = time.perf_counter() - depart
                        detail_parse += chrono.seconds
                        detail_write += total - chrono.seconds
                        gc.collect()  # liberation explicite entre fichiers
                rows_written = writer.rows_written
            parse_seconds = time.perf_counter() - parse_started
            totals["elements"] += rows_written
            log.info(
                "curation: parsing, normalisation et écriture terminés "
                "collecteur=%s duration_s=%.3f fichiers=%d éléments=%d "
                "parse_s=%.3f écriture_s=%.3f",
                collector,
                parse_seconds,
                len(entries),
                rows_written,
                detail_parse,
                detail_write,
                extra={
                    "event": "curation_parse_write_finished",
                    "collector": collector,
                    "duration_s": round(parse_seconds, 3),
                    "input_files": len(entries),
                    "elements": rows_written,
                    "parse_seconds": round(detail_parse, 3),
                    "write_seconds": round(detail_write, 3),
                },
            )

            if rows_written:
                sort_seconds = 0.0
                if settings.etl.sort_partitions:
                    sort_started = time.perf_counter()
                    sort_partition(
                        target,
                        row_group_size=settings.etl.row_group_size,
                        memory_limit=settings.etl.sort_memory_limit,
                        compression=settings.etl.compression,
                        threads=settings.etl.sort_threads,
                        max_temp_size=settings.etl.sort_max_temp_size,
                        engine=settings.etl.sort_engine,
                    )
                    sort_seconds = time.perf_counter() - sort_started
                size = sum(f.stat().st_size for f in target.glob("*.parquet"))
                catalog_started = time.perf_counter()
                catalog.register_partition("bgp_elements", str(target), rows_written, size, run_id)
                catalog_seconds = time.perf_counter() - catalog_started
            else:
                sort_seconds = 0.0
                catalog_seconds = 0.0

            rib_started = time.perf_counter()
            rib_rows = _curate_rib(settings, catalog, day, collector, run_id, synthetic)
            rib_seconds = time.perf_counter() - rib_started
            totals["rib_rows"] += rib_rows
            log.info(
                "curation: sous-phases collecteur terminées collecteur=%s "
                "tri_s=%.3f rib_s=%.3f catalogue_s=%.3f éléments=%d lignes_rib=%d",
                collector,
                sort_seconds,
                rib_seconds,
                catalog_seconds,
                rows_written,
                rib_rows,
                extra={
                    "event": "curation_collector_phases_finished",
                    "collector": collector,
                    "sort_duration_s": round(sort_seconds, 3),
                    "rib_duration_s": round(rib_seconds, 3),
                    "catalog_duration_s": round(catalog_seconds, 3),
                    "elements": rows_written,
                    "rib_rows": rib_rows,
                },
            )

    # Le cache de stabilité MOAS est dérivé de ``bgp_elements`` : re-curer une
    # journée (rétro-remplissage, correction de données) invalide sa mémoïsation,
    # sinon la détection utiliserait jusqu'à 14 jours de couples stables calculés
    # sur une version antérieure de la couche curée.
    cleanup_started = time.perf_counter()
    analytics_dir = getattr(settings, "analytics_dir", None)
    if analytics_dir is not None:
        shutil.rmtree(
            analytics_dir / "stable_pairs" / f"date={day.isoformat()}", ignore_errors=True
        )
    cleanup_seconds = time.perf_counter() - cleanup_started

    log.info(
        "journée curée: date=%s éléments=%d lignes_rib=%d duration_s=%.3f nettoyage_s=%.3f",
        day.isoformat(),
        totals["elements"],
        totals["rib_rows"],
        time.perf_counter() - day_started,
        cleanup_seconds,
        extra={
            "event": "curation_day_finished",
            "date": day.isoformat(),
            "elements": totals["elements"],
            "rib_rows": totals["rib_rows"],
            "duration_s": round(time.perf_counter() - day_started, 3),
            "cleanup_duration_s": round(cleanup_seconds, 3),
        },
    )
    return totals


def _publier_partition(tmp: Path, target: Path) -> None:
    """Remplace ``target`` par ``tmp`` avec retour arrière si le renommage échoue.

    L'ancienne partition est d'abord mise de côté : un échec du remplacement la
    restaure au lieu de laisser un trou entre deux exécutions.
    """
    sauvegarde = target.parent / f".{target.name}.old"
    shutil.rmtree(sauvegarde, ignore_errors=True)
    if target.exists():
        target.replace(sauvegarde)
    try:
        tmp.replace(target)
    except Exception:
        if sauvegarde.exists():
            sauvegarde.replace(target)
        raise
    shutil.rmtree(sauvegarde, ignore_errors=True)


def _write_rib_depuis_elements(
    settings: Settings,
    elements_target: Path,
    tmp: Path,
    day: date,
    collector: str,
    rib_names: list[str],
) -> int:
    """Dérive ``rib_snapshots`` du curé déjà écrit : un seul parsing MRT (O4).

    Les enregistrements RIB archivés dans ``bgp_elements`` sont exactement ceux
    que le second parcours réécrivait, aux colonnes près. La seule perte
    possible serait un v6 écarté par ``drop_ipv6`` : l'appelant se replie alors
    sur le parsing historique.
    """
    import duckdb

    snapshot = datetime.combine(day, datetime.min.time())
    noms = ", ".join("'" + nom.replace("'", "''") + "'" for nom in sorted(set(rib_names)))
    tmp.mkdir(parents=True, exist_ok=True)
    destination = tmp / "part-00000.parquet"
    requete = f"""
        COPY (
            SELECT
                coalesce(ts, TIMESTAMP '{snapshot:%Y-%m-%d %H:%M:%S}') AS snapshot_ts,
                collector,
                CAST(peer_asn AS UINTEGER) AS peer_asn,
                prefix,
                CAST(prefix_ip_version AS UTINYINT) AS prefix_ip_version,
                CAST(prefix_len AS UTINYINT) AS prefix_len,
                CAST(origin_asn AS UINTEGER) AS origin_asn,
                CAST(as_path_dedup AS UINTEGER[]) AS as_path_dedup,
                CAST(as_path_len AS USMALLINT) AS as_path_len
            FROM read_parquet(
                '{elements_target / "*.parquet"!s}', union_by_name = true
            )
            WHERE elem_type IN ('A', 'R')
              AND source_file IN ({noms})
        ) TO '{destination!s}' (
            FORMAT PARQUET,
            COMPRESSION {settings.etl.compression.upper()}
        )
    """
    with duckdb.connect() as connection:
        connection.execute(requete)
        rows = connection.execute(
            f"SELECT count(*) FROM read_parquet('{destination!s}')"
        ).fetchone()
    return int(rows[0]) if rows is not None else 0


def _ecrire_rib_historique(
    settings: Settings,
    rib_files: list[tuple[Path, str]],
    collector: str,
    day: date,
    tmp: Path,
    synthetic: bool,
) -> int:
    """Second parcours MRT historique de ``rib_snapshots`` (référence de mesure)."""
    if not synthetic and len(rib_files) > 1:
        parser = _parser_for(settings, collector)
        snapshot = datetime.combine(day, datetime.min.time())
        taches = [
            (
                path,
                collecteur,
                parser,
                tmp,
                index,
                min(settings.etl.batch_rows, _BATCH_WORKER),
                settings.etl.compression,
                snapshot,
            )
            for index, (path, collecteur) in enumerate(rib_files)
        ]
        with ProcessPoolExecutor(max_workers=min(_PARALLELE_MAX, len(taches))) as pool:
            return sum(pool.map(_worker_rib, taches))

    with ParquetBatchWriter(
        tmp,
        RIB_SNAPSHOT_SCHEMA,
        batch_rows=settings.etl.batch_rows,
        compression=settings.etl.compression,
    ) as writer:
        if synthetic:
            from abrip.demo.generator import generate_rib

            for hour in (0, 8, 16):
                snapshot = datetime.combine(day, datetime.min.time()) + timedelta(hours=hour)
                writer.extend(generate_rib(collector, snapshot))
        else:
            parser = _parser_for(settings, collector)
            for path, _ in rib_files:
                snapshot = datetime.combine(day, datetime.min.time())
                for record in parser.parse(path, collector):
                    if record["elem_type"] not in ("A", "R"):
                        continue
                    writer.add(
                        {
                            "snapshot_ts": record["ts"] or snapshot,
                            "collector": collector,
                            "peer_asn": record["peer_asn"],
                            "prefix": record["prefix"],
                            "prefix_ip_version": record["prefix_ip_version"],
                            "prefix_len": record["prefix_len"],
                            "origin_asn": record["origin_asn"],
                            "as_path_dedup": record["as_path_dedup"],
                            "as_path_len": record["as_path_len"],
                        }
                    )
    return writer.rows_written


def _empreinte_rib(path: Path) -> tuple[int, int]:
    """Empreinte indépendante de l'ordre : nombre de lignes et somme des hash de ligne."""
    import duckdb

    motif = str(path / "*.parquet")
    with duckdb.connect() as connection:
        row = connection.execute(
            f"""
            SELECT count(*),
                   coalesce(sum(hash(
                       snapshot_ts, collector, peer_asn, prefix, prefix_ip_version,
                       prefix_len, origin_asn, as_path_dedup, as_path_len
                   )), 0)
            FROM read_parquet('{motif}')
            """
        ).fetchone()
    assert row is not None
    return int(row[0]), int(row[1])


def _mesurer_rib_historique(
    settings: Settings,
    rib_files: list[tuple[Path, str]],
    collector: str,
    day: date,
    tmp: Path,
    target: Path,
    *,
    projection_seconds: float,
    projection_rows: int,
) -> None:
    """Rejoue le chemin historique et journalise durées, lignes et empreintes."""
    legacy_tmp = target.parent / f".{target.name}.legacy"
    shutil.rmtree(legacy_tmp, ignore_errors=True)
    depart = time.perf_counter()
    legacy_rows = _ecrire_rib_historique(settings, rib_files, collector, day, legacy_tmp, False)
    duree = time.perf_counter() - depart
    projete = _empreinte_rib(tmp)
    historique = _empreinte_rib(legacy_tmp)
    shutil.rmtree(legacy_tmp, ignore_errors=True)
    log.info(
        "rib: mesure projection=%.3f s (%d lignes) historique=%.3f s (%d lignes) identique=%s",
        projection_seconds,
        projection_rows,
        duree,
        legacy_rows,
        projete == historique,
        extra={
            "event": "rib_measurement",
            "projection_seconds": round(projection_seconds, 3),
            "projection_rows": projete[0],
            "legacy_seconds": round(duree, 3),
            "legacy_rows": legacy_rows,
            "identical": projete == historique,
        },
    )


def _write_rib(
    settings: Settings, day: date, collector: str, synthetic: bool
) -> _PartitionWrite | None:
    """Construit ``rib_snapshots`` (photographies de table de routage) par lots.

    Renvoie la partition écrite, sans toucher au catalogue : l'enregistrement est
    fait par le processus père (voir ``_register_outcome``), pour que plusieurs
    collecteurs puissent être curés en parallèle sans conflit DuckDB.
    """
    target = partition_path(
        settings.curated_dir, "rib_snapshots", date=day.isoformat(), collector=collector
    )

    rib_files = (
        []
        if synthetic
        else [(p, c) for p, c, t in _raw_files(settings, day, [collector]) if t in ("rib", "ribs")]
    )
    if not rib_files and not synthetic:
        return None

    # Écriture dans un dossier temporaire puis remplacement : un incident de
    # parsing ne laisse pas une partition à moitié réécrite.
    tmp = target.parent / f".{target.name}.tmp"
    shutil.rmtree(tmp, ignore_errors=True)

    rows_written: int | None = None
    if not synthetic:
        # O4 : les éléments RIB sont déjà dans ``bgp_elements``. On les projette
        # au lieu de reparcourir les MRT. ``drop_ipv6`` écarterait des v6 que le
        # second parcours conservait : dans ce cas seulement, repli historique.
        elements_target = partition_path(
            settings.curated_dir, "bgp_elements", date=day.isoformat(), collector=collector
        )
        if (
            not getattr(settings.etl, "drop_ipv6", False)
            and rib_files
            and any(elements_target.glob("*.parquet"))
        ):
            projection_depart = time.perf_counter()
            rows_written = _write_rib_depuis_elements(
                settings,
                elements_target,
                tmp,
                day,
                collector,
                [path.name for path, _ in rib_files],
            )
            projection_seconds = time.perf_counter() - projection_depart

    projete = rows_written is not None
    if rows_written is None:
        rows_written = _ecrire_rib_historique(settings, rib_files, collector, day, tmp, synthetic)

    # Mesure A/B explicite (comparaison de référence) : rejouer le second
    # parcours MRT sur la même entrée pour comparer durées et contenu.
    if projete and os.environ.get("ABRIP_RIB_MEASURE_LEGACY", "").lower() in {"1", "true", "yes"}:
        _mesurer_rib_historique(
            settings,
            rib_files,
            collector,
            day,
            tmp,
            target,
            projection_seconds=projection_seconds,
            projection_rows=rows_written,
        )

    if not rows_written:
        shutil.rmtree(tmp, ignore_errors=True)
        return None

    _publier_partition(tmp, target)
    return _PartitionWrite(
        "rib_snapshots",
        target,
        rows_written,
        sum(f.stat().st_size for f in target.glob("*.parquet")),
    )


def _curate_rib(
    settings: Settings, catalog: Catalog, day: date, collector: str, run_id: str, synthetic: bool
) -> int:
    """Écrit ``rib_snapshots`` puis l'enregistre (chemin séquentiel historique)."""
    write = _write_rib(settings, day, collector, synthetic)
    if write is None:
        return 0
    catalog.register_partition(write.table, str(write.path), write.rows, write.size_bytes, run_id)
    return write.rows


def curate_ris_live_window(
    settings: Settings,
    catalog: Catalog,
    jsonl_path: Path,
    run_id: str = "",
) -> dict[str, int]:
    """Intègre une fenêtre RIS Live capturée dans la couche curée (L7).

    Les archives MRT sont publiées avec 5 à 15 minutes de retard minimum, ce
    qui borne la finesse temporelle d'un incident détectable — voir
    ``docs/limites-et-remediations.md`` (L7). RIS Live pousse les messages en
    direct : une fenêtre capturée peut être curée et soumise à la détection en
    quelques secondes, sans attendre la publication d'archive suivante.

    Fusionne avec la partition existante plutôt que de l'écraser : plusieurs
    fenêtres successives d'un même jour doivent s'accumuler. La déduplication
    sur ``(ts, collector, peer_asn, peer_ip, prefix, elem_type)`` rend
    l'opération idempotente si la même fenêtre est curée deux fois — même
    contrat que ``curate_day`` pour les archives.
    """
    records = ris_live_to_elements(jsonl_path)
    if not records:
        return {"elements": 0}

    frame = pl.DataFrame(records, schema=BGP_ELEMENTS_SCHEMA, strict=False).with_columns(
        pl.col("ts").dt.date().alias("_day")
    )
    dedup_keys = ["ts", "collector", "peer_asn", "peer_ip", "prefix", "elem_type"]
    total = 0

    with RunContext(catalog, "etl.curate_ris_live", source=str(jsonl_path)) as run:
        for (day, collector), group in frame.group_by(["_day", "collector"]):
            group = group.drop("_day")
            target = partition_path(
                settings.curated_dir, "bgp_elements", date=str(day), collector=str(collector)
            )
            if target.exists() and any(target.glob("*.parquet")):
                existing = pl.read_parquet(sorted(target.glob("*.parquet")))
                merged = pl.concat([existing, group], how="diagonal_relaxed").unique(
                    subset=dedup_keys, keep="last"
                )
            else:
                merged = group.unique(subset=dedup_keys, keep="last")
            write_frame(merged, target)
            if settings.etl.sort_partitions:
                sort_partition(
                    target,
                    row_group_size=settings.etl.row_group_size,
                    memory_limit=settings.etl.sort_memory_limit,
                    compression=settings.etl.compression,
                    threads=settings.etl.sort_threads,
                    max_temp_size=settings.etl.sort_max_temp_size,
                    engine=settings.etl.sort_engine,
                )
            size = sum(f.stat().st_size for f in target.glob("*.parquet"))
            catalog.register_partition(
                "bgp_elements", str(target), merged.height, size, run_id or run.run_id
            )
            total += group.height
        run.rows_out = total

    log.info("fenêtre RIS Live curée", extra={"elements": total, "source": jsonl_path.name})
    return {"elements": total}


def curate_range(
    settings: Settings,
    catalog: Catalog,
    start: date,
    end: date,
    collectors: list[str] | None = None,
    synthetic: bool = False,
) -> dict[str, int]:
    totals = {"elements": 0, "rib_rows": 0, "days": 0}
    with RunContext(
        catalog, "etl.curate", start=str(start), end=str(end), collectors=collectors
    ) as run:
        for day in _date_range(start, end):
            day_totals = curate_day(settings, catalog, day, collectors, run.run_id, synthetic)
            totals["elements"] += day_totals["elements"]
            totals["rib_rows"] += day_totals["rib_rows"]
            totals["days"] += 1
        run.rows_out = totals["elements"]
    return totals


def _date_range(start: date, end: date) -> Iterable[date]:
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


def compact_bgp_elements(settings: Settings) -> dict[str, int]:
    """Trie les partitions ``bgp_elements`` déjà écrites (mise à jour d'une installation).

    Idempotent. Les partitions écrites avant le tri portent ``collector`` en
    ``Categorical`` : polars refuse de lire ensemble des fichiers aux deux types,
    la commande les ramène donc toutes au même schéma.
    """
    root = settings.curated_dir / "bgp_elements"
    totals = {"partitions": 0, "rows": 0}
    for directory in sorted(p for p in root.glob("date=*/collector=*") if p.is_dir()):
        rows = sort_partition(
            directory,
            row_group_size=settings.etl.row_group_size,
            memory_limit=settings.etl.sort_memory_limit,
            compression=settings.etl.compression,
            threads=settings.etl.sort_threads,
            max_temp_size=settings.etl.sort_max_temp_size,
            engine=settings.etl.sort_engine,
        )
        if rows:
            totals["partitions"] += 1
            totals["rows"] += rows
    return totals
