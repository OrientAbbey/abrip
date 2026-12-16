"""Mode lecture distante : manifeste HTTPS et accès DuckDB sans fichiers locaux."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from abrip.analytics.precompute import ASN_PREFIX_STATS
from abrip.api.deps import DataAccess, DataUnavailable
from abrip.config import get_settings
from abrip.storage.remote import file_url, load_manifest

BASE = "https://huggingface.co/datasets/user/abrip-data/resolve/main"


def test_construction_des_urls():
    assert file_url(BASE, "manifest.json") == f"{BASE}/manifest.json"
    assert file_url(BASE + "/", "/curated/date=2026-11-20/part-00000.parquet") == (
        f"{BASE}/curated/date=2026-11-20/part-00000.parquet"
    )


def test_chargement_du_manifest(monkeypatch):
    appels: list[dict] = []

    class FauxClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, headers=None):
            appels.append({"url": url, "headers": headers or {}})
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {
                    "tables": {
                        "bgp_elements": ["curated/bgp_elements/date=2026-11-20/part-00000.parquet"]
                    }
                },
            )

    monkeypatch.setattr("abrip.storage.remote.httpx.Client", FauxClient)
    manifeste = load_manifest(BASE, token="secret")
    assert appels[0]["url"] == f"{BASE}/manifest.json"
    assert appels[0]["headers"]["Authorization"] == "Bearer secret"
    assert manifeste["bgp_elements"] == [
        f"{BASE}/curated/bgp_elements/date=2026-11-20/part-00000.parquet"
    ]


def test_table_distante_sans_fichier_local():
    settings = get_settings().model_copy(deep=True)
    settings.remote_data_url = BASE
    url = f"{BASE}/curated/bgp_elements/date=2026-11-20/part-00000.parquet"
    data = DataAccess(settings, manifest={"bgp_elements": [url]})

    assert data.remote_base == BASE
    assert data.exists("bgp_elements")
    assert not data.exists("events")
    assert data.table("bgp_elements") == f"read_parquet(['{url}'], union_by_name=true)"
    try:
        data.table("events")
    except DataUnavailable:
        pass
    else:
        raise AssertionError("une table absente doit lever DataUnavailable")


def test_valeurs_de_partitions_depuis_manifest_distant():
    settings = get_settings().model_copy(deep=True)
    settings.remote_data_url = BASE
    data = DataAccess(
        settings,
        manifest={
            "bgp_elements": [
                f"{BASE}/curated/bgp_elements/date=2026-11-20/part-00000.parquet",
                f"{BASE}/curated/bgp_elements/date=2026-11-21/part-00000.parquet",
            ],
            "asn_prefix_stats": [
                f"{BASE}/analytics/asn_prefix_stats/date=2026-11-20/part-00000.parquet",
            ],
        },
    )

    assert data.partition_values("bgp_elements", "date") == {"2026-11-20", "2026-11-21"}
    assert data.partition_values(ASN_PREFIX_STATS, "date") == {"2026-11-20"}


def test_mode_local_reste_identique():
    settings = get_settings().model_copy(deep=True)
    data = DataAccess(settings)
    assert data.remote_base is None
    assert data.table("bgp_elements").startswith("read_parquet('")


def test_resumer_collecteurs_depuis_le_manifeste():
    from abrip.api.routers.system import resumer_collecteurs

    stats = resumer_collecteurs(
        [
            f"{BASE}/curated/bgp_elements/date=2026-12-04/collector=rrc19/part.parquet",
            f"{BASE}/curated/bgp_elements/date=2026-12-05/collector=rrc19/part.parquet",
            f"{BASE}/curated/bgp_elements/date=2026-12-05/collector=rrc00/part.parquet",
            f"{BASE}/analytics/events/part.parquet",
        ]
    )

    assert stats["rrc19"] == {"files": 2, "last": "2026-12-05"}
    assert stats["rrc00"] == {"files": 1, "last": "2026-12-05"}
    assert len(stats) == 2


def test_limiter_manifeste_a_la_fenetre_recente():
    from abrip.api.deps import limiter_manifeste

    manifeste = {
        "bgp_elements": [
            f"{BASE}/curated/bgp_elements/date=2026-11-20/part.parquet",
            f"{BASE}/curated/bgp_elements/date=2026-12-04/part.parquet",
            f"{BASE}/curated/bgp_elements/date=2026-12-05/part.parquet",
        ],
        "events": [f"{BASE}/analytics/events/part.parquet"],
    }

    limite = limiter_manifeste(manifeste, 2)

    assert [chemin.split("/date=")[1][:10] for chemin in limite["bgp_elements"]] == [
        "2026-12-04",
        "2026-12-05",
    ]
    # Les tables à plat restent entières.
    assert limite["events"] == manifeste["events"]


def test_limiter_manifeste_sans_borne_ou_sans_date():
    from abrip.api.deps import limiter_manifeste

    manifeste = {"events": [f"{BASE}/analytics/events/part.parquet"]}
    assert limiter_manifeste(manifeste, 7) == manifeste
    assert limiter_manifeste(manifeste, 0) == manifeste


def test_max_days_s_applique_au_manifeste_distant():
    settings = get_settings().model_copy(deep=True)
    settings.remote_data_url = BASE
    settings.api.max_days = 1
    data = DataAccess(
        settings,
        manifest={
            "bgp_elements": [
                f"{BASE}/curated/bgp_elements/date=2026-12-04/part.parquet",
                f"{BASE}/curated/bgp_elements/date=2026-12-05/part.parquet",
            ]
        },
    )

    assert data.partition_values("bgp_elements", "date") == {"2026-12-05"}


def _mib(valeur: str) -> float:
    nombre, unite = valeur.split()
    facteurs = {"B": 1 / 1024**2, "KiB": 1 / 1024, "MiB": 1, "GiB": 1024}
    return float(nombre) * facteurs[unite]


def test_connexion_bornee_en_memoire():
    settings = get_settings().model_copy(deep=True)
    settings.api.duckdb_memory_limit = "64MB"
    data = DataAccess(settings)

    limite = data._connection().execute("SELECT current_setting('memory_limit')").fetchone()

    assert limite is not None
    assert _mib(limite[0]) <= 128


def test_sante_distante_ne_lit_aucun_fichier():
    from abrip.api.routers.system import health

    settings = get_settings().model_copy(deep=True)
    settings.remote_data_url = BASE
    data = DataAccess(
        settings,
        manifest={
            "bgp_elements": [f"{BASE}/curated/bgp_elements/date=2026-11-20/part-00000.parquet"],
            "events": [f"{BASE}/analytics/events/part-00000.parquet"],
        },
    )

    def _interdit(*_: Any, **__: Any) -> Any:
        raise AssertionError("la sonde de santé ne doit pas interroger le stockage distant")

    data.query = _interdit
    data.scalar = _interdit

    resultat = health(data)

    assert resultat.status == "ok"
    couches = {couche.name: couche for couche in resultat.layers}
    assert couches["bgp_elements"].present
    assert couches["bgp_elements"].rows is None
    assert couches["events"].present
    assert couches["events"].rows is None
    assert not couches["rib_snapshots"].present
