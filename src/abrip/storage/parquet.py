"""Écriture et lecture Parquet à mémoire bornée.

Le principe structurant : on n'assemble jamais un DataFrame complet en mémoire.
``ParquetBatchWriter`` accumule des enregistrements et écrit un fragment dès que
le seuil de lignes est atteint, puis libère le tampon.
"""

from __future__ import annotations

import shutil
import uuid
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, cast

import duckdb
import polars as pl

from abrip.logging_conf import get_logger

log = get_logger(__name__)


class ParquetBatchWriter:
    """Écrit un flux d'enregistrements en fragments Parquet compressés.

    Exemple :
        with ParquetBatchWriter(path, schema, batch_rows=500_000) as writer:
            for record in stream:
                writer.add(record)
    """

    def __init__(
        self,
        directory: Path,
        schema: dict[str, Any],
        *,
        batch_rows: int = 500_000,
        compression: str = "zstd",
        prefix: str = "part",
    ) -> None:
        self.directory = directory
        self.schema = schema
        self.batch_rows = batch_rows
        self.compression = compression
        self.prefix = prefix
        self._buffer: list[dict[str, Any]] = []
        self._fragment = 0
        self.rows_written = 0

    def __enter__(self) -> ParquetBatchWriter:
        self.directory.mkdir(parents=True, exist_ok=True)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc is None:
            self.flush()

    def add(self, record: dict[str, Any]) -> None:
        self._buffer.append(record)
        if len(self._buffer) >= self.batch_rows:
            self.flush()

    def extend(self, records: Iterable[dict[str, Any]]) -> None:
        for record in records:
            self.add(record)

    def flush(self) -> None:
        if not self._buffer:
            return
        frame = pl.DataFrame(self._buffer, schema=self.schema, strict=False)
        target = self.directory / f"{self.prefix}-{self._fragment:05d}.parquet"
        frame.write_parquet(target, compression=cast(Any, self.compression), statistics=True)
        self.rows_written += frame.height
        self._fragment += 1
        self._buffer.clear()
        del frame


def write_frame(
    frame: pl.DataFrame,
    directory: Path,
    *,
    filename: str = "part-00000.parquet",
    compression: str = "zstd",
    replace: bool = True,
    row_group_size: int | None = None,
) -> Path:
    """Écrit une partition de façon atomique : écriture temporaire puis renommage.

    Garantit l'idempotence : une partition retraitée remplace l'ancienne plutôt
    que de s'y ajouter.

    Le nom du fichier temporaire est unique par processus : deux jobs qui
    écrivent la même partition en parallèle (par exemple les caches journaliers
    de la matrice de détection) ne se corrompent pas mutuellement ; le dernier
    ``replace`` gagne, et les écritures concurrentes sont de toute façon
    identiques par construction.
    """
    directory.mkdir(parents=True, exist_ok=True)
    if replace:
        for stale in directory.glob("*.parquet"):
            stale.unlink()
    tmp = directory / f".{filename}.{uuid.uuid4().hex}.tmp"
    frame.write_parquet(
        tmp, compression=cast(Any, compression), statistics=True, row_group_size=row_group_size
    )
    final = directory / filename
    tmp.replace(final)
    return final


def partition_path(
    root: Path, table: str, *, date: str | None = None, collector: str | None = None, **extra: str
) -> Path:
    path = root / table
    if date:
        path = path / f"date={date}"
    if collector:
        path = path / f"collector={collector}"
    for key, value in extra.items():
        path = path / f"{key}={value}"
    return path


def read_partitions(
    root: Path,
    table: str,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    collectors: list[str] | None = None,
) -> pl.LazyFrame:
    """Retourne un LazyFrame sur les partitions correspondantes.

    Le filtre de date est appliqué sur les *chemins* avant lecture : c'est ce qui
    évite d'ouvrir des fichiers inutiles.
    """
    base = root / table
    if not base.exists():
        raise FileNotFoundError(
            f"Table absente : {base}. Lancer l'étape qui la produit avant d'interroger."
        )
    paths = _select_paths(base, date_from, date_to, collectors)
    if not paths:
        raise FileNotFoundError(f"Aucune partition dans {base} pour le filtre demandé.")
    return pl.scan_parquet([str(p) for p in paths])


def _select_paths(
    base: Path, date_from: str | None, date_to: str | None, collectors: list[str] | None
) -> list[Path]:
    selected: list[Path] = []
    for date_dir in sorted(base.glob("date=*")):
        day = date_dir.name.split("=", 1)[1]
        if date_from and day < date_from:
            continue
        if date_to and day > date_to:
            continue
        sub = list(date_dir.glob("collector=*"))
        if not sub:
            selected.extend(date_dir.rglob("*.parquet"))
            continue
        for coll_dir in sub:
            name = coll_dir.name.split("=", 1)[1]
            if collectors and name not in collectors:
                continue
            selected.extend(coll_dir.rglob("*.parquet"))
    if not selected and not list(base.glob("date=*")):
        selected = list(base.rglob("*.parquet"))
    return selected


def iter_partition_dates(root: Path, table: str) -> Iterator[str]:
    base = root / table
    if not base.exists():
        return
    for date_dir in sorted(base.glob("date=*")):
        yield date_dir.name.split("=", 1)[1]


def list_partition_collectors(
    root: Path, table: str, *, date_from: str | None = None, date_to: str | None = None
) -> list[str] | None:
    """Collecteurs déduits des répertoires ``collector=``, sans lire les fichiers.

    Une journée d'``bgp_elements`` compte plusieurs milliers de fichiers : lire la
    colonne ``collector`` de chacun pour n'en extraire qu'une poignée de noms
    coûte plusieurs minutes et plusieurs gigaoctets de décodage. Les noms de
    répertoires donnent la même information.

    Retourne ``None`` quand le partitionnement par collecteur n'existe pas : il
    faut alors retomber sur la lecture de la colonne, comme avant.
    """
    base = root / table
    if not base.exists():
        return None
    noms: set[str] = set()
    for date_dir in sorted(base.glob("date=*")):
        day = date_dir.name.split("=", 1)[1]
        if date_from and day < date_from:
            continue
        if date_to and day > date_to:
            continue
        sous_dossiers = list(date_dir.glob("collector=*"))
        if not sous_dossiers:
            return None
        noms.update(dossier.name.split("=", 1)[1] for dossier in sous_dossiers)
    # Aucun collecteur retenu : laisser l'appelant produire l'erreur explicite
    # « aucune partition pour le filtre demandé » plutôt qu'une métrique vide.
    return sorted(noms) if noms else None


def drop_partition(root: Path, table: str, date: str, collector: str | None = None) -> None:
    path = partition_path(root, table, date=date, collector=collector)
    if path.exists():
        shutil.rmtree(path)


def _trier_polars(
    fragments: list[Path],
    tmp: Path,
    spill: Path,
    by: tuple[str, ...],
    *,
    row_group_size: int,
    compression: str,
) -> int:
    """Tri streaming avec débordement disque (Polars 2.x)."""
    colonnes = [colonne.strip('"') for colonne in by]
    fichiers = [fichier.as_posix() for fichier in fragments]
    spill.mkdir(exist_ok=True)
    pl.scan_parquet(fichiers).sort(colonnes).sink_parquet(
        tmp,
        compression=cast(Any, compression),
        row_group_size=int(row_group_size),
        engine="streaming",
    )
    return int(pl.scan_parquet(tmp).select(pl.len()).collect().item())


def sort_partition(
    directory: Path,
    by: tuple[str, ...] = ("prefix", "ts"),
    *,
    row_group_size: int = 100_000,
    memory_limit: str = "1GB",
    compression: str = "zstd",
    threads: int = 1,
    max_temp_size: str | None = None,
    engine: str = "duckdb",
) -> int:
    """Réécrit une partition en un seul fichier trié, et renvoie son nombre de lignes.

    Pourquoi : les requêtes de l'API filtrent presque toujours par préfixe. Avec
    des lignes dans l'ordre d'arrivée, chaque groupe de lignes Parquet contient
    un peu de tous les préfixes et aucun ne peut être écarté ; triées, chacun
    ne couvre qu'une plage étroite et DuckDB saute les autres grâce aux
    statistiques min/max.

    Deux moteurs : DuckDB (historique, déborde sur disque mais OOM sur une
    journée complète) et Polars 2.x en mode streaming (out-of-core). Le budget
    mémoire de Polars se règle avec ``POLARS_OOC_MEMORY_BUDGET_MB`` dans
    l'environnement **avant** l'import du module : 1024 Mio mesurent ~1,8 Go de
    pic RAM sur 60 M lignes, contre ~12 Go sans budget.

    Atomique et idempotent : écriture temporaire, puis remplacement des anciens
    fragments par ``part-00000.parquet``.
    """
    fragments = sorted(directory.glob("*.parquet"))
    if not fragments:
        return 0
    spill = directory / ".sort-tmp"
    tmp = directory / ".part-00000.sorted.tmp"
    try:
        if engine == "polars":
            rows = _trier_polars(
                fragments,
                tmp,
                spill,
                by,
                row_group_size=row_group_size,
                compression=compression,
            )
        elif engine == "duckdb":
            spill.mkdir(exist_ok=True)
            con = duckdb.connect()
            try:
                con.execute("SET memory_limit = ?", [memory_limit])
                con.execute("SET temp_directory = ?", [str(spill)])
                # Le nouveau tri de DuckDB (1.4+) est plus rapide avec plusieurs
                # threads ; la valeur par défaut reste 1 pour les portables.
                con.execute(f"SET threads = {max(1, int(threads))}")
                con.execute("SET preserve_insertion_order = false")
                if max_temp_size:
                    safe_size = max_temp_size.replace("'", "''")
                    con.execute(f"SET max_temp_directory_size = '{safe_size}'")
                order = ", ".join(f'"{column}"' for column in by)
                source = ", ".join(f"'{f.as_posix()}'" for f in fragments)
                con.execute(
                    f"COPY (SELECT * FROM read_parquet([{source}], union_by_name = true) "
                    f"ORDER BY {order}) TO '{tmp.as_posix()}' "
                    f"(FORMAT PARQUET, COMPRESSION {compression.upper()}, "
                    f"ROW_GROUP_SIZE {int(row_group_size)})"
                )
                rows = int(
                    con.execute(
                        f"SELECT count(*) FROM read_parquet('{tmp.as_posix()}')"
                    ).fetchone()[0]  # type: ignore[index]
                )
            finally:
                con.close()
        else:
            raise ValueError(f"Moteur de tri inconnu : {engine}")
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(spill, ignore_errors=True)
    for fragment in fragments:
        fragment.unlink()
    tmp.replace(directory / "part-00000.parquet")
    return rows
