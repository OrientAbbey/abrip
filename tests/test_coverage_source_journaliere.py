"""O8 — `compute_coverage` servi par la table journalière, avec repli exact.

La couverture compte des AS **observés**, pas des annonces : la table
`daily_prefix_origin` doit donner le même ensemble que le scan direct, et le
scan doit rester utilisé dès qu'elle est absente, incomplète, périmée ou
filtrée par collecteur.
"""

from __future__ import annotations

import os
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any

import polars as pl
import pytest

from abrip.analytics import metrics
from abrip.analytics.metrics import compute_coverage
from abrip.models import BGP_ELEMENTS_SCHEMA

JOURS = [date(2026, 8, 24), date(2026, 8, 25)]
REF_ASN = pl.DataFrame(
    {
        "asn": pl.Series([37100, 36800, 45090, 64500], dtype=pl.UInt32),
        "country_iso2": ["ZA", "ZA", "NG", "KE"],
        "is_african": [True, True, True, False],
    }
)
ORIGINES = {JOURS[0]: [37100, 36800], JOURS[1]: [37100, 45090]}


def _settings(tmp_path: Any) -> SimpleNamespace:
    return SimpleNamespace(
        curated_dir=tmp_path / "curated",
        analytics_dir=tmp_path / "analytics",
        etl=SimpleNamespace(sort_memory_limit="256MB"),
    )


def _element(day: date, origin: int) -> dict[str, Any]:
    return {
        "ts": datetime(day.year, day.month, day.day, 12),
        "collector": "rrc19",
        "peer_asn": 174,
        "peer_ip": "196.60.1.1",
        "elem_type": "A",
        "prefix": "197.155.64.0/22",
        "prefix_ip_version": 4,
        "prefix_len": 22,
        "origin_asn": origin,
        "as_path": [3320, origin],
        "as_path_dedup": [3320, origin],
        "as_path_len": 2,
        "has_as_set": False,
        "next_hop": "196.60.1.1",
        "communities": None,
        "med": None,
        "local_pref": None,
        "source_file": "test.gz",
    }


def _ecrire_elements(settings: SimpleNamespace, origines: dict[date, list[int]]) -> None:
    for day, origins in origines.items():
        target = (
            settings.curated_dir / "bgp_elements" / f"date={day.isoformat()}" / "collector=rrc19"
        )
        target.mkdir(parents=True, exist_ok=True)
        pl.DataFrame(
            [_element(day, origin) for origin in origins], schema=BGP_ELEMENTS_SCHEMA
        ).write_parquet(target / "part-00000.parquet")


def _ecrire_journalier(
    settings: SimpleNamespace, origines: dict[date, list[int]], *, jours: list[date] | None = None
) -> None:
    """Reproduit `daily_prefix_origin` : une ligne par (jour, préfixe, origine)."""
    for day in jours if jours is not None else origines:
        target = settings.analytics_dir / "daily_prefix_origin" / f"date={day.isoformat()}"
        target.mkdir(parents=True, exist_ok=True)
        rows = [
            {
                "day": datetime(day.year, day.month, day.day),
                "prefix": "197.155.64.0/22",
                "ip_version": 4,
                "origin_asn": origin,
                "announcements": 1,
                "withdrawals": 0,
                "ribs": 0,
            }
            for origin in origines.get(day, [])
        ]
        pl.DataFrame(
            rows,
            schema={
                "day": pl.Datetime("us"),
                "prefix": pl.String,
                "ip_version": pl.UInt8,
                "origin_asn": pl.UInt32,
                "announcements": pl.UInt32,
                "withdrawals": pl.UInt32,
                "ribs": pl.UInt32,
            },
        ).write_parquet(target / "part-00000.parquet")


def _reference(settings: SimpleNamespace, collectors: list[str] | None = None) -> pl.DataFrame:
    """Résultat du scan direct (chemin historique), sans passer par la table."""
    return compute_coverage(settings, JOURS[0], JOURS[1], REF_ASN, collectors)


def _interdire_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    def _echec(*_: Any, **__: Any) -> Any:
        raise AssertionError("bgp_elements ne doit pas être relu")

    monkeypatch.setattr(metrics, "_elements", _echec)


def test_source_journaliere_donne_les_memes_valeurs(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    _ecrire_elements(settings, ORIGINES)
    attendu = _reference(settings)

    _ecrire_journalier(settings, ORIGINES)
    _interdire_scan(monkeypatch)
    obtenu = compute_coverage(settings, JOURS[0], JOURS[1], REF_ASN)

    assert obtenu.equals(attendu)
    # Définition conservée : des AS observés, pas des annonces.
    assert obtenu.sort("country_iso2").to_dicts() == [
        {
            "country_iso2": "NG",
            "asns_allocated": 1,
            "asns_observed": 1,
            "coverage_ratio": 1.0,
            "window_start": datetime(2026, 8, 24),
        },
        {
            "country_iso2": "ZA",
            "asns_allocated": 2,
            "asns_observed": 2,
            "coverage_ratio": 1.0,
            "window_start": datetime(2026, 8, 24),
        },
    ]


def test_repli_si_un_jour_manque_dans_la_table(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    _ecrire_elements(settings, ORIGINES)
    attendu = _reference(settings)
    _ecrire_journalier(settings, ORIGINES, jours=[JOURS[0]])

    appels: list[Any] = []
    original = metrics._elements

    def _compte(*args: Any, **kwargs: Any) -> Any:
        appels.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(metrics, "_elements", _compte)
    obtenu = compute_coverage(settings, JOURS[0], JOURS[1], REF_ASN)

    assert appels, "un jour absent de la table doit ramener au scan direct"
    assert obtenu.equals(attendu)


def test_repli_si_filtre_collecteur(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    _ecrire_elements(settings, ORIGINES)
    attendu = _reference(settings, ["rrc19"])
    _ecrire_journalier(settings, ORIGINES)

    appels: list[Any] = []
    original = metrics._elements

    def _compte(*args: Any, **kwargs: Any) -> Any:
        appels.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(metrics, "_elements", _compte)
    obtenu = compute_coverage(settings, JOURS[0], JOURS[1], REF_ASN, ["rrc19"])

    assert appels, "la table journalière n'a pas de collecteur : repli obligatoire"
    assert obtenu.equals(attendu)


def test_repli_si_table_perimee(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    _ecrire_elements(settings, ORIGINES)
    attendu = _reference(settings)
    _ecrire_journalier(settings, ORIGINES)
    # Une partition curée réécrite après la table la périme.
    vieux = os.path.getmtime(
        next((settings.analytics_dir / "daily_prefix_origin").rglob("*.parquet"))
    )
    for parquet in (settings.curated_dir / "bgp_elements").rglob("*.parquet"):
        os.utime(parquet, (vieux + 60, vieux + 60))

    appels: list[Any] = []
    original = metrics._elements

    def _compte(*args: Any, **kwargs: Any) -> Any:
        appels.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(metrics, "_elements", _compte)
    obtenu = compute_coverage(settings, JOURS[0], JOURS[1], REF_ASN)

    assert appels, "une table plus ancienne que la curation doit être ignorée"
    assert obtenu.equals(attendu)


def test_jour_sans_donnees_dans_la_plage(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    _ecrire_elements(settings, {JOURS[0]: ORIGINES[JOURS[0]]})
    _ecrire_journalier(settings, ORIGINES)
    attendu = _reference(settings)

    _interdire_scan(monkeypatch)
    obtenu = compute_coverage(settings, JOURS[0], JOURS[1], REF_ASN)

    assert obtenu.equals(attendu)
