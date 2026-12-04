"""Précalcul des préfixes par AS et préchauffage du cache de la vue d'ensemble."""

from __future__ import annotations

import shutil

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

import abrip.analytics.precompute as precompute
from abrip.analytics.precompute import ASN_PREFIX_STATS, build_asn_prefix_stats, stats_is_current
from abrip.api.deps import DataAccess, get_data_access
from abrip.api.main import create_app
from abrip.api.routers import system
from abrip.api.schemas import Overview
from abrip.cli import app
from abrip.config import get_settings, reload_settings
from abrip.storage.catalog import Catalog

ASN = 37100


@pytest.fixture
def copie(tmp_path, monkeypatch):
    source = get_settings().data_dir
    for name in ("curated", "analytics"):
        shutil.copytree(source / name, tmp_path / name, dirs_exist_ok=True)
    monkeypatch.setenv("ABRIP_DATA_DIR", str(tmp_path))
    configure = reload_settings()
    get_data_access.cache_clear()
    yield configure
    monkeypatch.undo()
    reload_settings()
    get_data_access.cache_clear()


def _prefixes(data: DataAccess, table: str) -> list[tuple[object, ...]]:
    if table == ASN_PREFIX_STATS:
        # Une partition par jour : l'API agrège de la même façon.
        sql = f"""SELECT prefix, sum(updates) AS updates, min(first_seen) AS first_seen,
                         max(last_seen) AS last_seen, count(DISTINCT peer_asn) AS peers
                  FROM {data.table(table)} WHERE asn = ? GROUP BY 1 ORDER BY 1"""
    else:
        sql = f"""SELECT prefix, count(*) AS updates, min(ts) AS first_seen, max(ts) AS last_seen,
                         count(DISTINCT peer_asn) AS peers
                  FROM {data.table(table)} WHERE origin_asn = ? AND elem_type = 'A'
                  GROUP BY 1 ORDER BY 1"""
    return [tuple(row.values()) for row in data.query(sql, [ASN])]


def test_precalcul_identique_au_calcul_direct(copie):
    data = DataAccess(copie)
    avant = _prefixes(data, "bgp_elements")
    assert avant
    assert not stats_is_current(copie)

    catalogue = Catalog(copie.catalog_path)
    assert build_asn_prefix_stats(copie, catalogue)["rows"] > 0
    assert stats_is_current(copie)
    apres = _prefixes(data, ASN_PREFIX_STATS)
    # Compteurs et bornes temporelles exacts.
    assert [ligne[:4] for ligne in apres] == [ligne[:4] for ligne in avant]
    assert apres == avant


def test_precalcul_partitionne_identique_au_calcul_direct(copie, monkeypatch):
    """Force deux lots pour vérifier que la fusion ne change aucun agrégat."""
    monkeypatch.setattr(precompute, "_PREFIX_BUCKETS", 2)
    data = DataAccess(copie)
    avant = _prefixes(data, "bgp_elements")

    catalogue = Catalog(copie.catalog_path)
    assert build_asn_prefix_stats(copie, catalogue)["rows"] > 0

    assert _prefixes(data, ASN_PREFIX_STATS) == avant


def test_fiche_as_avant_et_apres_precalcul(copie):
    avant = TestClient(create_app(copie)).get(f"/api/asns/{ASN}").json()
    catalogue = Catalog(copie.catalog_path)
    build_asn_prefix_stats(copie, catalogue)
    apres = TestClient(create_app(copie)).get(f"/api/asns/{ASN}").json()
    assert avant["prefixes"] == apres["prefixes"]


def test_fiche_as_distante_agrege_les_partitions_du_manifest(copie, monkeypatch):
    catalogue = Catalog(copie.catalog_path)
    build_asn_prefix_stats(copie, catalogue)
    jours = sorted(
        path.name.removeprefix("date=")
        for path in (copie.curated_dir / "bgp_elements").glob("date=*")
    )
    settings_distants = copie.model_copy(
        update={"remote_data_url": "https://dataset.example/resolve/main"}
    )
    manifest = {
        "bgp_elements": [
            f"curated/bgp_elements/date={jour}/collector=rrc00/part-00000.parquet" for jour in jours
        ],
        ASN_PREFIX_STATS: [
            f"analytics/{ASN_PREFIX_STATS}/date={jour}/part-00000.parquet" for jour in jours
        ],
    }
    # Connexion SQL locale et expressions de lecture locales, mais décision de
    # disponibilité pilotée par les mêmes chemins de manifeste qu'en production.
    data = DataAccess(copie)
    expressions_locales = {table: data.table(table) for table in ("bgp_elements", ASN_PREFIX_STATS)}
    data.remote_base = settings_distants.remote_data_url
    data._manifest = manifest
    monkeypatch.setattr(data, "table", lambda table: expressions_locales[table])
    monkeypatch.setattr("abrip.api.routers.explore.get_settings", lambda: settings_distants)
    monkeypatch.setattr("abrip.api.routers.explore.stats_is_current", lambda _settings: False)

    client = TestClient(create_app(copie))
    client.app.dependency_overrides[get_data_access] = lambda: data
    response = client.get(f"/api/asns/{ASN}")

    assert response.status_code == 200, response.text
    direct_data = DataAccess(copie)
    direct = direct_data.query(
        f"""SELECT prefix, count(*) AS updates, min(ts) AS first_seen, max(ts) AS last_seen,
                   count(DISTINCT peer_asn) AS peers
            FROM {direct_data.table("bgp_elements")}
            WHERE origin_asn = ? AND elem_type = 'A'
            GROUP BY 1 ORDER BY updates DESC LIMIT 200""",
        [ASN],
    )
    prefixes = response.json()["prefixes"]
    assert [(row["prefix"], row["updates"], row["peers"]) for row in prefixes] == [
        (str(row["prefix"]), int(row["updates"]), int(row["peers"])) for row in direct
    ]


def test_commande_analytics_precompute(copie):
    resultat = CliRunner().invoke(app, ["analytics", "precompute"])
    assert resultat.exit_code == 0, resultat.output
    assert "lignes" in resultat.output
    assert stats_is_current(copie)


def test_commande_precalcul_une_journee(copie):
    shutil.rmtree(copie.analytics_dir / ASN_PREFIX_STATS, ignore_errors=True)
    resultat = CliRunner().invoke(app, ["analytics", "precompute", "--day", "2026-08-30"])
    assert resultat.exit_code == 0, resultat.output
    partitions = sorted(
        path.name for path in (copie.analytics_dir / ASN_PREFIX_STATS).glob("date=*")
    )
    assert partitions == ["date=2026-08-30"]
    # Les six autres journées curées n'ont pas de partition : table incomplète.
    assert not stats_is_current(copie)


def test_prewarm_remplit_le_cache(copie, monkeypatch):
    appels: list[int] = []
    faux = Overview(
        window_from=None,
        window_to=None,
        prefixes_tracked=0,
        asns_tracked=0,
        countries_tracked=0,
        median_visibility=None,
        events_by_severity={},
        events_by_detector={},
        top_unstable_prefixes=[],
    )

    def _faux_overview(data: DataAccess, days: int) -> Overview:
        appels.append(days)
        return faux

    monkeypatch.setattr(system, "_build_overview", _faux_overview)
    copie.api.prewarm = True
    create_app(copie)
    assert appels == [7]
