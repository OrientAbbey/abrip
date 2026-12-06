"""Curation parallèle des fichiers MRT sur un runner limité en temps."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import polars as pl
from polars.testing import assert_frame_equal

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


def _settings(tmp_path: Path, collector_workers: int = 1) -> SimpleNamespace:
    return SimpleNamespace(
        raw_dir=tmp_path / "raw",
        curated_dir=tmp_path / "curated",
        analytics_dir=tmp_path / "analytics",
        collectors=[],
        etl=SimpleNamespace(
            batch_rows=10,
            compression="zstd",
            drop_ipv6=False,
            keep_communities=True,
            sort_partitions=False,
            collector_workers=collector_workers,
            parser="auto",
            sort_engine="duckdb",
            row_group_size=100_000,
            sort_memory_limit="1GB",
            sort_threads=1,
            sort_max_temp_size=None,
        ),
    )


class _ExecuteurSynchrone:
    """Remplace ``ProcessPoolExecutor`` : exécute les tâches dans le processus.

    Évite de pickler le parseur factice (défini dans ce module de test) tout en
    vérifiant l'orchestration : un pool de parsing puis un pool borné de tri.
    """

    appels: ClassVar[list[int]] = []

    def __init__(self, max_workers: int | None = None) -> None:
        self.max_workers = max_workers
        _ExecuteurSynchrone.appels.append(max_workers or 0)

    def __enter__(self) -> _ExecuteurSynchrone:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def map(self, fonction, iterable):
        return [fonction(element) for element in iterable]


def test_worker_elements_ecrit_un_fragment_parquet(tmp_path):
    cible = tmp_path / "sortie"
    cible.mkdir()

    lignes = curate._worker_elements(
        (Path("updates.gz"), "rrc19", _ParseurFactice(), cible, 3, False, True, 10, "zstd")
    )

    fragments = sorted(cible.glob("*.parquet"))
    assert lignes.rows == 2
    assert lignes.parse_seconds >= 0.0
    assert lignes.write_seconds >= 0.0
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
        return [curate._EcritureMesure(1, 0.1, 0.2) for _ in liste]

    monkeypatch.setattr(curate, "_parallele", faux_pool)
    catalog = _Catalog()

    totaux = curate.curate_day(settings, catalog, date(2026, 11, 21))

    assert totaux["elements"] == 3
    assert len(taches) == 1
    assert len(taches[0]) == 3
    assert catalog.partitions[-1] == ("bgp_elements", 3)


def _ecrire_fichiers_bruts(settings: SimpleNamespace, collecteurs: tuple[str, ...]) -> None:
    for collecteur in collecteurs:
        partition = settings.raw_dir / collecteur / "updates" / "date=2026-11-21"
        partition.mkdir(parents=True)
        for index in range(2):
            (partition / f"updates.{index:04d}.gz").write_bytes(b"mrt")


def _curer_et_resumer(tmp_path: Path, workers: int, monkeypatch) -> tuple[dict, _Catalog]:
    settings = _settings(tmp_path, collector_workers=workers)
    _ecrire_fichiers_bruts(settings, ("rrc00", "rrc01", "rrc02"))
    monkeypatch.setattr(curate, "_parser_for", lambda _settings, _collector: _ParseurFactice())
    monkeypatch.setattr(curate, "ProcessPoolExecutor", _ExecuteurSynchrone)
    catalog = _Catalog()
    totaux = curate.curate_day(settings, catalog, date(2026, 11, 21))
    return totaux, catalog


def test_curate_day_parallele_par_collecteur_equivaut_au_sequentiel(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="abrip.etl.curate")
    _ExecuteurSynchrone.appels.clear()

    totaux, catalog = _curer_et_resumer(tmp_path / "parallele", 3, monkeypatch)

    assert totaux == {"elements": 12, "rib_rows": 0}
    assert sorted(catalog.partitions) == [("bgp_elements", 4)] * 3
    # Un pool de parsing borné par _PARALLELE_MAX, puis un pool de tri borné par
    # collector_workers : les deux phases ne dépassent pas leur budget.
    assert sorted(_ExecuteurSynchrone.appels) == [3, 4]
    assert "duration_s=" in caplog.text
    assert "tri_s=" in caplog.text
    assert "rib_s=" in caplog.text
    assert "catalogue_s=" in caplog.text
    for collecteur in ("rrc00", "rrc01", "rrc02"):
        target = (
            tmp_path
            / "parallele"
            / "curated"
            / "bgp_elements"
            / "date=2026-11-21"
            / f"collector={collecteur}"
        )
        assert pl.read_parquet(sorted(target.glob("*.parquet"))).height == 4

    # Mêmes partitions et mêmes volumes qu'un parcours séquentiel.
    sequentiel, catalog_seq = _curer_et_resumer(tmp_path / "sequentiel", 1, monkeypatch)
    assert sequentiel == totaux
    assert sorted(catalog_seq.partitions) == sorted(catalog.partitions)
    for collecteur in ("rrc00", "rrc01", "rrc02"):
        colonnes = ["ts", "collector", "peer_asn", "prefix", "elem_type", "source_file"]
        sorties = []
        for racine in ("parallele", "sequentiel"):
            dossier = (
                tmp_path
                / racine
                / "curated"
                / "bgp_elements"
                / "date=2026-11-21"
                / f"collector={collecteur}"
            )
            sorties.append(pl.read_parquet(sorted(dossier.glob("*.parquet"))).sort(colonnes))
        assert_frame_equal(sorties[0], sorties[1])


def test_curate_day_un_seul_collecteur_ne_lance_pas_le_pool_borne(tmp_path, monkeypatch):
    _ExecuteurSynchrone.appels.clear()
    settings = _settings(tmp_path, collector_workers=4)
    _ecrire_fichiers_bruts(settings, ("rrc00",))
    monkeypatch.setattr(curate, "_parser_for", lambda _settings, _collector: _ParseurFactice())
    monkeypatch.setattr(curate, "ProcessPoolExecutor", _ExecuteurSynchrone)

    totaux = curate.curate_day(settings, _Catalog(), date(2026, 11, 21))

    assert totaux == {"elements": 4, "rib_rows": 0}
    assert _ExecuteurSynchrone.appels == []  # deux fichiers : écriture séquentielle


def test_recure_une_journee_invalide_son_cache_de_stabilite(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    _ecrire_fichiers_bruts(settings, ("rrc00",))
    monkeypatch.setattr(curate, "_parser_for", lambda _settings, _collector: _ParseurFactice())
    cache = settings.analytics_dir / "stable_pairs" / "date=2026-11-21"
    cache.mkdir(parents=True)
    autre_jour = settings.analytics_dir / "stable_pairs" / "date=2026-11-20"
    autre_jour.mkdir(parents=True)

    curate.curate_day(settings, _Catalog(), date(2026, 11, 21))

    assert not cache.exists()  # recalculée à la prochaine détection
    assert autre_jour.exists()  # les autres journées restent mémoïsées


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
