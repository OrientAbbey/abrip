"""Filtre de stabilité historique du détecteur MOAS (L6, filtre 2).

Contrairement au filtre « même organisation » (voir ``test_detection.py`` et le
scénario jumeau du générateur de démonstration), ce filtre a besoin de données
*antérieures* à la fenêtre de détection — precisément ce que le jeu de
démonstration standard ne fournit pas (une seule fenêtre de 7 jours, sans
historique avant). Ce fichier construit donc son propre historique minimal
plutôt que de s'appuyer sur ``abrip demo bootstrap``.
"""

from __future__ import annotations

import os
import shutil
from datetime import datetime, timedelta

import polars as pl
import pytest

from abrip.anomaly.engine import _compute_stable_pairs, build_context, warm_stable_pairs_day
from abrip.config import reload_settings
from abrip.models import BGP_ELEMENTS_SCHEMA
from abrip.storage.parquet import partition_path, write_frame

DETECTION_START = datetime(2026, 9, 1).date()
LOOKBACK_DAY = DETECTION_START - timedelta(days=5)


def _rows_for_day(
    day, prefix: str, origin: int, peer_count: int, collector: str = "rrc19"
) -> list[dict]:
    base = datetime.combine(day, datetime.min.time())
    return [
        {
            "ts": base + timedelta(hours=h),
            "collector": collector,
            "peer_asn": 3320 + peer,
            "peer_ip": f"196.60.1.{peer}",
            "elem_type": "A",
            "prefix": prefix,
            "prefix_ip_version": 4,
            "prefix_len": int(prefix.split("/")[1]),
            "origin_asn": origin,
            "as_path": [3320 + peer, origin],
            "as_path_dedup": [3320 + peer, origin],
            "as_path_len": 2,
            "has_as_set": False,
            "next_hop": f"196.60.1.{peer}",
            "communities": [],
            "med": None,
            "local_pref": None,
            "source_file": "test",
        }
        for h in range(3)
        for peer in range(peer_count)
    ]


@pytest.fixture
def settings(tmp_path):
    os.environ["ABRIP_DATA_DIR"] = str(tmp_path)
    s = reload_settings()
    s.ensure_dirs()
    yield s
    del os.environ["ABRIP_DATA_DIR"]
    reload_settings()


def _write_day(settings, day, *entries: tuple[str, int, int], collector: str = "rrc19") -> None:
    """Écrit la partition ``(jour, collecteur)`` en une seule fois.

    ``write_frame`` remplace tout le contenu du répertoire à chaque appel
    (partition idempotente, voir ``storage.parquet``) : plusieurs appels pour
    le même jour s'écraseraient l'un l'autre au lieu de s'accumuler. Chaque
    tuple ``entries`` est ``(prefix, origin, peer_count)``.
    """
    rows: list[dict] = []
    for prefix, origin, peer_count in entries:
        rows.extend(_rows_for_day(day, prefix, origin, peer_count, collector=collector))
    frame = pl.DataFrame(rows, schema=BGP_ELEMENTS_SCHEMA, strict=False)
    target = partition_path(
        settings.curated_dir, "bgp_elements", date=str(day), collector=collector
    )
    write_frame(frame, target)


def _write_partition(settings, partition_day, rows: list[dict], collector: str = "rrc19") -> None:
    """Écrit des lignes dans une partition dont la date peut différer du ``ts``."""
    frame = pl.DataFrame(rows, schema=BGP_ELEMENTS_SCHEMA, strict=False)
    target = partition_path(
        settings.curated_dir, "bgp_elements", date=str(partition_day), collector=collector
    )
    write_frame(frame, target)


def _reference_stable_pairs(settings, start, lookback_days: int, min_days: int, collectors):
    """Calcul direct historique, sans cache : référence d'équivalence."""
    from abrip.storage.parquet import read_partitions

    end = start - timedelta(days=1)
    begin = start - timedelta(days=lookback_days)
    try:
        history = read_partitions(
            settings.curated_dir,
            "bgp_elements",
            date_from=begin.isoformat(),
            date_to=end.isoformat(),
            collectors=collectors,
        )
    except FileNotFoundError:
        return frozenset()
    pairs = (
        history.filter((pl.col("elem_type") == "A") & pl.col("origin_asn").is_not_null())
        .with_columns(pl.col("ts").dt.date().alias("day"))
        .group_by(["prefix", "origin_asn"])
        .agg(days_seen=pl.col("day").n_unique())
        .filter(pl.col("days_seen") >= min_days)
        .select("prefix", "origin_asn")
        .collect(engine="streaming")
    )
    return frozenset((row["prefix"], int(row["origin_asn"])) for row in pairs.iter_rows(named=True))


class TestComputeStablePairs:
    def test_couple_present_plusieurs_jours_est_stable(self, settings):
        for offset in (5, 4, 3):
            _write_day(
                settings, DETECTION_START - timedelta(days=offset), ("10.0.0.0/22", 64500, 3)
            )
        config = {
            "ignore_stable_origins": True,
            "stability_lookback_days": 14,
            "stability_min_days_seen": 3,
        }
        pairs = _compute_stable_pairs(settings, DETECTION_START, config, None)
        assert ("10.0.0.0/22", 64500) in pairs

    def test_couple_vu_une_seule_fois_nest_pas_stable(self, settings):
        _write_day(settings, DETECTION_START - timedelta(days=2), ("10.0.0.0/22", 64500, 3))
        config = {
            "ignore_stable_origins": True,
            "stability_lookback_days": 14,
            "stability_min_days_seen": 3,
        }
        pairs = _compute_stable_pairs(settings, DETECTION_START, config, None)
        assert ("10.0.0.0/22", 64500) not in pairs

    def test_absence_totale_dhistorique(self, settings):
        config = {
            "ignore_stable_origins": True,
            "stability_lookback_days": 14,
            "stability_min_days_seen": 3,
        }
        assert _compute_stable_pairs(settings, DETECTION_START, config, None) == frozenset()

    def test_filtre_desactive_ne_calcule_rien(self, settings):
        for offset in (5, 4, 3):
            _write_day(
                settings, DETECTION_START - timedelta(days=offset), ("10.0.0.0/22", 64500, 3)
            )
        config = {"ignore_stable_origins": False}
        assert _compute_stable_pairs(settings, DETECTION_START, config, None) == frozenset()

    def test_premier_deploiement_sans_historique_ne_leve_pas(self, settings):
        # Aucune partition curee du tout : ni la couche curee elle-meme.
        config = {
            "ignore_stable_origins": True,
            "stability_lookback_days": 14,
            "stability_min_days_seen": 3,
        }
        assert _compute_stable_pairs(settings, DETECTION_START, config, None) == frozenset()


class TestCacheCouplesStables:
    """Le cache journalier doit rendre le même résultat que la lecture directe."""

    def _config(self) -> dict:
        return {
            "ignore_stable_origins": True,
            "stability_lookback_days": 14,
            "stability_min_days_seen": 3,
        }

    def _cache_partition(self, settings, day):
        return settings.analytics_dir / "stable_pairs" / f"date={day.isoformat()}"

    def test_cache_evite_de_relire_la_couche_curee(self, settings):
        for offset in (5, 4, 3):
            _write_day(
                settings, DETECTION_START - timedelta(days=offset), ("10.0.0.0/22", 64500, 3)
            )
        direct = _compute_stable_pairs(settings, DETECTION_START, self._config(), None)
        assert ("10.0.0.0/22", 64500) in direct
        for offset in (5, 4, 3):
            day = DETECTION_START - timedelta(days=offset)
            assert list(self._cache_partition(settings, day).glob("*.parquet"))

        # Sans la couche curée, seule la lecture du cache peut encore répondre.
        shutil.rmtree(settings.curated_dir / "bgp_elements")
        assert _compute_stable_pairs(settings, DETECTION_START, self._config(), None) == direct

    def test_jour_manquant_est_recalcule_depuis_la_couche_curee(self, settings):
        for offset in (5, 4, 3):
            _write_day(
                settings, DETECTION_START - timedelta(days=offset), ("10.0.0.0/22", 64500, 3)
            )
        first = _compute_stable_pairs(settings, DETECTION_START, self._config(), None)
        gap = self._cache_partition(settings, DETECTION_START - timedelta(days=4))
        shutil.rmtree(gap)

        second = _compute_stable_pairs(settings, DETECTION_START, self._config(), None)

        assert second == first
        assert list(gap.glob("*.parquet"))  # la journée manquante a été recalculée

    def test_cache_equivaut_au_calcul_direct_meme_avec_un_trou(self, settings):
        # Deux couples stables, un jour manquant dans la fenêtre, et un couple
        # vu trop peu de jours pour être stable.
        for offset in (5, 4, 3):
            day = DETECTION_START - timedelta(days=offset)
            _write_day(settings, day, ("10.0.0.0/22", 64500, 3), ("10.1.0.0/22", 64600, 3))
        _write_day(settings, DETECTION_START - timedelta(days=2), ("10.2.0.0/22", 64700, 3))

        config = self._config()
        incremental = _compute_stable_pairs(settings, DETECTION_START, config, None)
        reference = _reference_stable_pairs(settings, DETECTION_START, 14, 3, None)

        assert incremental == reference
        assert ("10.0.0.0/22", 64500) in incremental
        assert ("10.2.0.0/22", 64700) not in incremental  # un seul jour

    def test_cache_compte_la_date_du_ts_pas_celle_de_la_partition(self, settings):
        # Un enregistrement daté du 29 est rangé dans la partition du 28. Le
        # calcul direct compte le 29 ; s'il comptait la partition, il verrait un
        # jour supplémentaire et déclarerait le couple stable à tort.
        prefix, origin = "10.9.0.0/22", 64900
        _write_day(settings, DETECTION_START - timedelta(days=5), (prefix, origin, 3))
        _write_partition(
            settings,
            DETECTION_START - timedelta(days=4),
            _rows_for_day(DETECTION_START - timedelta(days=3), prefix, origin, 3),
        )
        _write_day(settings, DETECTION_START - timedelta(days=3), (prefix, origin, 3))

        incremental = _compute_stable_pairs(settings, DETECTION_START, self._config(), None)
        reference = _reference_stable_pairs(settings, DETECTION_START, 14, 3, None)

        assert incremental == reference
        assert (prefix, origin) not in incremental  # deux jours distincts seulement

    def test_prechauffage_permet_au_lendemain_de_lire_le_cache(self, settings):
        # Les runners cloud sont éphémères : le run J mémorise J pour que la
        # fenêtre du run J+1 contienne la veille. On supprime ensuite la couche
        # curée : seul le cache préchauffé peut encore répondre.
        for offset in (3, 2, 1):
            day = DETECTION_START - timedelta(days=offset)
            _write_day(settings, day, ("10.0.0.0/22", 64500, 3))
            assert warm_stable_pairs_day(settings, day)
        shutil.rmtree(settings.curated_dir / "bgp_elements")

        pairs = _compute_stable_pairs(settings, DETECTION_START, self._config(), None)

        assert pairs == frozenset({("10.0.0.0/22", 64500)})

    def test_cache_respecte_le_filtre_de_collecteurs(self, settings):
        for offset in (5, 4, 3):
            day = DETECTION_START - timedelta(days=offset)
            _write_day(settings, day, ("10.0.0.0/22", 64500, 3), collector="rrc19")
            _write_day(settings, day, ("10.1.0.0/22", 64600, 3), collector="rrc20")

        config = self._config()
        rrc19 = _compute_stable_pairs(settings, DETECTION_START, config, ["rrc19"])
        rrc20 = _compute_stable_pairs(settings, DETECTION_START, config, ["rrc20"])
        both = _compute_stable_pairs(settings, DETECTION_START, config, None)

        assert rrc19 == frozenset({("10.0.0.0/22", 64500)})
        assert rrc20 == frozenset({("10.1.0.0/22", 64600)})
        assert both == frozenset({("10.0.0.0/22", 64500), ("10.1.0.0/22", 64600)})


class TestMoasStabiliteDeBoutEnBout:
    """Le scénario complet : un challenger stable depuis plusieurs jours ne
    doit produire aucun événement MOAS, même sans donnée AS2Org ni relation
    CAIDA connue — les deux autres filtres du détecteur seraient ici inopérants."""

    def test_challenger_stable_nest_pas_signale(self, settings):
        prefix = "196.201.0.0/22"
        incumbent, challenger = 36900, 64777

        # Historique : le challenger est déjà présent depuis 4 jours avant la
        # fenêtre de détection — un multihoming ancien, pas une apparition.
        for offset in (4, 3, 2, 1):
            day = DETECTION_START - timedelta(days=offset)
            _write_day(settings, day, (prefix, incumbent, 3), (prefix, challenger, 3))

        # Fenêtre de détection : les deux origines continuent d'annoncer.
        _write_day(settings, DETECTION_START, (prefix, incumbent, 3), (prefix, challenger, 3))

        context = build_context(settings, DETECTION_START, DETECTION_START, collectors=["rrc19"])
        assert context.is_stable_origin(prefix, challenger)

        from abrip.anomaly.detectors import MoasDetector

        detector = MoasDetector({"min_peers_per_origin": 2, "ignore_stable_origins": True})
        events = detector.detect(context)
        assert events == []

    def test_challenger_recent_est_signale(self, settings):
        # Contre-épreuve : sans historique préalable, le même scénario doit
        # produire un événement — sinon le test précédent ne prouverait rien.
        prefix = "196.201.4.0/22"
        incumbent, challenger = 36900, 64778
        _write_day(settings, DETECTION_START, (prefix, incumbent, 3), (prefix, challenger, 3))

        context = build_context(settings, DETECTION_START, DETECTION_START, collectors=["rrc19"])
        assert not context.is_stable_origin(prefix, challenger)

        from abrip.anomaly.detectors import MoasDetector

        detector = MoasDetector({"min_peers_per_origin": 2, "ignore_stable_origins": True})
        events = detector.detect(context)
        matching = [e for e in events if e.prefix == prefix]
        assert len(matching) == 1
