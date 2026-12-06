"""Vue d'ensemble : la table journalière doit donner le même résumé que les éléments.

Le déploiement gratuit lit la table journalière (quelques centaines de Mo) plutôt
que les dizaines de Go de ``bgp_elements`` ; ces valeurs doivent rester
identiques, sinon l'accueil mentirait.
"""

from __future__ import annotations

import shutil
from datetime import datetime, timedelta
from typing import Any

import polars as pl

from abrip.api.deps import DataAccess
from abrip.api.routers import system
from abrip.config import get_settings

BASE = datetime(2026, 11, 20, 3, 0)


def _element(ts: datetime, prefix: str, origin: int | None, elem_type: str) -> dict[str, Any]:
    return {
        "ts": ts,
        "prefix": prefix,
        "origin_asn": origin,
        "elem_type": elem_type,
        "peer_asn": 174,
        "collector": "rrc19",
    }


ELEMENTS = [
    _element(BASE, "10.0.0.0/8", 37100, "A"),
    _element(BASE, "10.0.0.0/8", 37100, "A"),
    _element(BASE, "10.0.0.0/8", 45090, "A"),
    _element(BASE, "10.0.0.0/8", 37100, "W"),
    _element(BASE, "10.0.0.0/8", 37100, "R"),
    _element(BASE + timedelta(hours=2), "192.0.2.0/24", 36800, "A"),
    _element(BASE + timedelta(days=1), "192.0.2.0/24", 36800, "W"),
    _element(BASE + timedelta(days=1), "10.0.0.0/8", 37100, "A"),
]


def _ecrire(racine: Any, table: str, frame: pl.DataFrame) -> None:
    cible = racine / table / "date=2026-11-20" / "part-00000.parquet"
    cible.parent.mkdir(parents=True, exist_ok=True)
    frame.write_parquet(cible)


def _journalier(elements: list[dict[str, Any]]) -> pl.DataFrame:
    """Même agrégation que `daily_prefix_origin` (une ligne par jour/préfixe/origine)."""
    return (
        pl.DataFrame(elements)
        .with_columns(pl.col("ts").dt.truncate("1d").alias("day"))
        .group_by(["day", "prefix", "origin_asn"])
        .agg(
            (pl.col("elem_type") == "A").sum().cast(pl.UInt32).alias("announcements"),
            (pl.col("elem_type") == "W").sum().cast(pl.UInt32).alias("withdrawals"),
            (pl.col("elem_type") == "R").sum().cast(pl.UInt32).alias("ribs"),
        )
        .with_columns(pl.lit(4, dtype=pl.UInt8).alias("ip_version"))
    )


def _settings(tmp_path: Any) -> Any:
    settings = get_settings().model_copy(deep=True)
    # curated_dir/analytics_dir/reference_dir sont dérivés de data_dir.
    settings.data_dir = tmp_path
    return settings


def test_overview_journalier_equivaut_aux_elements(tmp_path):
    settings = _settings(tmp_path)
    _ecrire(settings.curated_dir, "bgp_elements", pl.DataFrame(ELEMENTS))
    _ecrire(settings.analytics_dir, "daily_prefix_origin", _journalier(ELEMENTS))
    data = DataAccess(settings)

    avec_journalier = system._build_overview(data, 7)

    shutil.rmtree(settings.analytics_dir / "daily_prefix_origin")
    depuis_elements = system._build_overview(data, 7)

    assert avec_journalier.prefixes_tracked == depuis_elements.prefixes_tracked == 2
    assert avec_journalier.asns_tracked == depuis_elements.asns_tracked == 3
    assert avec_journalier.top_unstable_prefixes == depuis_elements.top_unstable_prefixes
    assert avec_journalier.top_unstable_prefixes[0] == {
        "prefix": "10.0.0.0/8",
        "updates": 5,
        "origins": 2,
        "withdrawals": 1,
    }


def test_overview_repli_sur_les_elements_sans_table_journaliere(tmp_path):
    settings = _settings(tmp_path)
    _ecrire(settings.curated_dir, "bgp_elements", pl.DataFrame(ELEMENTS))
    data = DataAccess(settings)

    resume = system._build_overview(data, 7)

    assert resume.prefixes_tracked == 2
    assert resume.window_to is not None
