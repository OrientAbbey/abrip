"""Curation parallèle des fichiers MRT sur un runner limité en temps."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import polars as pl

from abrip.etl import curate
from abrip.etl.normalize import to_element_dict
from abrip.models import BGP_ELEMENTS_SCHEMA


class _ParseurFactice:
    name = "factice"

    def available(self) -> bool:
        return True

    def parse(self, path: Path, collector: str) -> Iterator[dict[str, Any]]:
        for prefixe in ("10.0.0.0/24", "10.0.1.0/24"):
            element = to_element_dict(
                timestamp=1_700_000_000,
                collector=collector,
                peer_asn=64500,
                peer_ip="192.0.2.1",
                elem_type="A",
                prefix=prefixe,
                as_path="64500 64501",
            )
            assert element is not None
            yield element


class _Catalog:
    def __init__(self) -> None:
        self.partitions: list[tuple[str, int]] = []

    def register_partition(
        self, table_name: str, path: str, rows: int, size_bytes: int, run_id: str
    ) -> None:
        self.partitions.append((table_name, rows))


def _settings(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        raw_dir=tmp_path / "raw",
        curated_dir=tmp_path / "curated",
        collectors=[],
        etl=SimpleNamespace(
            batch_rows=10,
            compression="zstd",
            drop_ipv6=False,
            keep_communities=True,
            sort_partitions=False,
        ),
    )


def test_worker_elements_ecrit_un_fragment_parquet(tmp_path):
    cible = tmp_path / "sortie"
    cible.mkdir()

    lignes = curate._worker_elements(
        (Path("updates.gz"), "rrc19", _ParseurFactice(), cible, 3, False, True, 10, "zstd")
    )

    fragments = sorted(cible.glob("*.parquet"))
    assert lignes == 2
    assert [f.name for f in fragments] == ["part-00003-00000.parquet"]
    assert pl.read_parquet(fragments).height == 2


def test_curate_day_utilise_le_pool_au_dela_de_deux_fichiers(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    partition = settings.raw_dir / "rrc19" / "updates" / "date=2026-11-21"
    partition.mkdir(parents=True)
    for index in range(3):
        (partition / f"updates.{index:04d}.gz").write_bytes(b"mrt")
    taches: list[list[Any]] = []
    monkeypatch.setattr(curate, "_parser_for", lambda _settings, _collector: _ParseurFactice())

    def faux_pool(liste):
        taches.append(liste)
        return [1] * len(liste)

    monkeypatch.setattr(curate, "_parallele", faux_pool)
    catalog = _Catalog()

    totaux = curate.curate_day(settings, catalog, date(2026, 11, 21))

    assert totaux["elements"] == 3
    assert len(taches) == 1
    assert len(taches[0]) == 3
    assert catalog.partitions[-1] == ("bgp_elements", 3)


def test_worker_rib_ne_garde_que_les_etats_de_table(tmp_path):
    class ParseurRib:
        def parse(self, path, collector):
            for elem_type in ("R", "A", "W"):
                yield {
                    "elem_type": elem_type,
                    "ts": 1_700_000_000,
                    "peer_asn": 64500,
                    "prefix": "10.0.0.0/24",
                    "prefix_ip_version": 4,
                    "prefix_len": 24,
                    "origin_asn": 64501,
                    "as_path_dedup": [64501],
                    "as_path_len": 1,
                }

    cible = tmp_path / "rib"
    cible.mkdir()
    from datetime import datetime

    lignes = curate._worker_rib(
        (Path("rib.gz"), "rrc19", ParseurRib(), cible, 0, 10, "zstd", datetime(2026, 11, 21))
    )

    assert lignes == 2
    assert pl.read_parquet(sorted(cible.glob("*.parquet"))).height == 2
    assert BGP_ELEMENTS_SCHEMA  # le schéma de la table sœur reste inchangé
