"""Équivalence des optimisations du lot 20.

Trois accélérations remplacent un calcul par un autre, supposé strictement
équivalent :

1. ``dt.truncate`` + ``group_by`` au lieu de ``sort`` + ``group_by_dynamic`` ;
2. score z robuste par fonctions fenêtre au lieu d'une boucle Python par préfixe ;
3. index RPKI/IRR entier au lieu d'un index textuel par ancêtre.

Ces tests comparent chaque version optimisée à une implémentation de référence
qui reproduit l'ancien calcul. Ils ne mesurent pas la vitesse (le benchmark et
les runs cloud s'en chargent) : ils garantissent que le gain ne change aucune
valeur produite.
"""

from __future__ import annotations

import ipaddress
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import polars as pl
import pytest
from polars.testing import assert_frame_equal

import abrip.anomaly.detectors as detector_module
from abrip.analytics.metrics import (
    _aspath_slices,
    compute_aspath,
    compute_aspath_lazy,
    compute_churn,
    compute_upstream,
)
from abrip.anomaly.base import DetectionContext, confidence_from_peers, robust_zscore
from abrip.anomaly.detectors import ChurnSpikeDetector, MoasDetector
from abrip.models import BGP_ELEMENTS_SCHEMA, Event, RoaEntry, RpkiStatus
from abrip.reference.irr import IrrValidator
from abrip.reference.rpki import RpkiValidator

DAY = date(2026, 8, 24)

_BASE: dict[str, Any] = {
    "ts": datetime(2026, 8, 24),
    "collector": "rrc19",
    "peer_asn": 174,
    "peer_ip": "196.60.1.1",
    "elem_type": "A",
    "prefix": "197.155.64.0/22",
    "prefix_ip_version": 4,
    "prefix_len": 22,
    "origin_asn": 37100,
    "as_path": [3320, 37100],
    "as_path_dedup": [3320, 37100],
    "as_path_len": 2,
    "has_as_set": False,
    "next_hop": "196.60.1.1",
    "communities": None,
    "med": None,
    "local_pref": None,
    "source_file": "test.gz",
}


def _row(
    ts: datetime,
    *,
    elem_type: str = "A",
    prefix: str = "197.155.64.0/22",
    origin_asn: int = 37100,
    path: tuple[int, ...] = (3320, 37100),
    peer_asn: int = 174,
    has_as_set: bool = False,
) -> dict[str, Any]:
    return {
        **_BASE,
        "ts": ts,
        "elem_type": elem_type,
        "prefix": prefix,
        "prefix_ip_version": 6 if ":" in prefix else 4,
        "prefix_len": int(prefix.split("/")[1]),
        "origin_asn": origin_asn,
        "as_path": list(path),
        "as_path_dedup": list(path),
        "as_path_len": len(path),
        "peer_asn": peer_asn,
        "has_as_set": has_as_set,
    }


def _dataset_rows() -> list[dict[str, Any]]:
    """Fenêtres à cheval sur les frontières 15 min et 1 h, plusieurs origines.

    La ligne ``R`` et le chemin d'un seul AS sont là pour vérifier que les
    filtres restent identiques entre les deux implémentations.
    """
    return [
        _row(datetime(2026, 8, 24, 0, 0), peer_asn=174),
        _row(datetime(2026, 8, 24, 0, 14, 59), elem_type="W", peer_asn=3356),
        _row(datetime(2026, 8, 24, 0, 15, 0), peer_asn=3356),
        _row(datetime(2026, 8, 24, 0, 59, 59), elem_type="R", peer_asn=174),
        _row(
            datetime(2026, 8, 24, 1, 0, 0),
            prefix="197.155.64.0/22",
            origin_asn=45090,
            path=(3356, 45090),
            peer_asn=174,
        ),
        _row(
            datetime(2026, 8, 24, 0, 30, 0),
            prefix="41.0.0.0/8",
            origin_asn=36800,
            path=(174, 3320, 36800),
            peer_asn=174,
        ),
        _row(
            datetime(2026, 8, 24, 0, 40, 0),
            prefix="41.0.0.0/8",
            origin_asn=36800,
            path=(174, 3320, 36800),
            peer_asn=3356,
        ),
        _row(
            datetime(2026, 8, 24, 0, 45, 0),
            prefix="41.0.0.0/8",
            origin_asn=36800,
            path=(174, 36800),
            peer_asn=3356,
        ),
        _row(
            datetime(2026, 8, 24, 1, 10, 0),
            prefix="41.0.0.0/8",
            origin_asn=36800,
            path=(3320, 36800),
            peer_asn=174,
            has_as_set=True,
        ),
        _row(
            datetime(2026, 8, 24, 0, 20, 0),
            prefix="196.60.0.0/18",
            origin_asn=37400,
            path=(3356,),
            peer_asn=174,
        ),
        _row(
            datetime(2026, 8, 24, 23, 59, 59),
            prefix="196.60.0.0/18",
            origin_asn=37400,
            path=(3356,),
            peer_asn=3356,
        ),
    ]


@pytest.fixture
def settings(tmp_path) -> SimpleNamespace:
    rows = _dataset_rows()
    frame = pl.DataFrame(rows, schema=BGP_ELEMENTS_SCHEMA)
    target = tmp_path / "bgp_elements" / "date=2026-08-24" / "collector=rrc19"
    target.mkdir(parents=True)
    frame.write_parquet(target / "part-00000.parquet")
    return SimpleNamespace(curated_dir=tmp_path)


def _scan(settings: SimpleNamespace) -> pl.LazyFrame:
    return pl.scan_parquet(settings.curated_dir / "bgp_elements" / "date=*" / "*" / "*.parquet")


# ---------------------------------------------------------------------------
# 1. dt.truncate + group_by
# ---------------------------------------------------------------------------
def _ref_churn(lazy: pl.LazyFrame, every: str, window: str) -> tuple[pl.DataFrame, pl.DataFrame]:
    filtered = lazy.filter(pl.col("elem_type") != "R")
    by_prefix = (
        filtered.sort("ts")
        .group_by_dynamic("ts", every=every, group_by=["collector", "prefix"])
        .agg(
            announcements=(pl.col("elem_type") == "A").sum(),
            withdrawals=(pl.col("elem_type") == "W").sum(),
            updates_total=pl.len(),
            distinct_peers=pl.col("peer_asn").n_unique(),
            distinct_origins=pl.col("origin_asn").n_unique(),
        )
        .rename({"ts": "window_start"})
        .with_columns(pl.lit(window).alias("window"))
        .collect(engine="streaming")
    )
    by_asn = (
        filtered.filter(pl.col("origin_asn").is_not_null())
        .sort("ts")
        .group_by_dynamic("ts", every=every, group_by=["collector", "origin_asn"])
        .agg(
            announcements=(pl.col("elem_type") == "A").sum(),
            withdrawals=(pl.col("elem_type") == "W").sum(),
            updates_total=pl.len(),
            distinct_prefixes=pl.col("prefix").n_unique(),
        )
        .rename({"ts": "window_start"})
        .with_columns(pl.lit(window).alias("window"))
        .collect(engine="streaming")
    )
    return by_prefix, by_asn


def test_churn_equivaut_group_by_dynamic(settings):
    got = compute_churn(settings, DAY, DAY, "1h")
    ref_prefix, ref_asn = _ref_churn(_scan(settings), "1h", "1h")

    assert_frame_equal(
        got["metric_churn_prefix"].sort(["collector", "prefix", "window_start"]),
        ref_prefix.sort(["collector", "prefix", "window_start"]),
    )
    assert_frame_equal(
        got["metric_churn_asn"].sort(["collector", "origin_asn", "window_start"]),
        ref_asn.sort(["collector", "origin_asn", "window_start"]),
    )


def test_churn_decoupe_par_collecteur_equivaut_au_passage_unique(tmp_path):
    frame = pl.DataFrame(_dataset_rows(), schema=BGP_ELEMENTS_SCHEMA)
    for nom in ("rrc00", "rrc19"):
        target = tmp_path / "bgp_elements" / "date=2026-08-24" / f"collector={nom}"
        target.mkdir(parents=True)
        # Le collecteur est une colonne du fichier, pas seulement du chemin.
        frame.with_columns(pl.lit(nom).alias("collector")).write_parquet(
            target / "part-00000.parquet"
        )
    settings = SimpleNamespace(curated_dir=tmp_path)

    got = compute_churn(settings, DAY, DAY, "1h")
    ref_prefix, ref_asn = _ref_churn(_scan(settings), "1h", "1h")

    # Le découpage par collecteur ne doit ni perdre ni inventer de lignes.
    assert set(got["metric_churn_prefix"].get_column("collector")) == {"rrc00", "rrc19"}
    assert_frame_equal(
        got["metric_churn_prefix"].sort(["collector", "prefix", "window_start"]),
        ref_prefix.sort(["collector", "prefix", "window_start"]),
    )
    assert_frame_equal(
        got["metric_churn_asn"].sort(["collector", "origin_asn", "window_start"]),
        ref_asn.sort(["collector", "origin_asn", "window_start"]),
    )

    # Un filtre explicite reste respecté, et un nom absent est ignoré comme avant.
    partiel = compute_churn(settings, DAY, DAY, "1h", collectors=["rrc00", "absent"])
    assert set(partiel["metric_churn_prefix"].get_column("collector")) == {"rrc00"}


def _ref_aspath(lazy: pl.LazyFrame, every: str, window: str) -> pl.DataFrame:
    return (
        lazy.filter((pl.col("elem_type") == "A") & pl.col("origin_asn").is_not_null())
        .with_columns(
            pl.col("as_path_dedup").cast(pl.List(pl.Utf8)).list.join(" ").alias("path_str")
        )
        .sort("ts")
        .group_by_dynamic("ts", every=every, group_by=["prefix"])
        .agg(
            distinct_paths=pl.col("path_str").n_unique(),
            distinct_origins=pl.col("origin_asn").n_unique(),
            origins=pl.col("origin_asn").unique(),
            median_path_len=pl.col("as_path_len").median(),
            max_path_len=pl.col("as_path_len").max(),
            has_as_set=pl.col("has_as_set").any(),
            announcements=pl.len(),
            peers=pl.col("peer_asn").n_unique(),
        )
        .rename({"ts": "window_start"})
        .with_columns(pl.lit(window).alias("window"))
        .collect(engine="streaming")
    )


def test_aspath_equivaut_group_by_dynamic(settings):
    got = compute_aspath(settings, DAY, DAY, "1h")
    ref = _ref_aspath(_scan(settings), "1h", "1h")
    # ``unique()`` conserve l'ordre de rencontre : on neutralise cet ordre, qui
    # n'a aucune signification métier, avant de comparer.
    assert_frame_equal(
        got.with_columns(pl.col("origins").list.sort()).sort(["prefix", "window_start"]),
        ref.with_columns(pl.col("origins").list.sort()).sort(["prefix", "window_start"]),
    )


def test_aspath_lazy_filtre_les_lots_temporels(settings):
    lazy = compute_aspath_lazy(
        settings,
        DAY,
        DAY,
        "1h",
        ts_from=datetime(2026, 8, 24),
        ts_to=datetime(2026, 8, 24, 1),
    )

    result = lazy.collect(engine="streaming")
    assert result.height == 3
    assert result.get_column("window_start").unique().to_list() == [datetime(2026, 8, 24)]


def test_aspath_slices_ne_coupent_pas_une_fenetre():
    midnight = datetime.combine(DAY, datetime.min.time())
    assert list(_aspath_slices(DAY, DAY, "15m")) == [
        (midnight + timedelta(hours=hour), midnight + timedelta(hours=hour + 1))
        for hour in range(24)
    ]
    assert list(_aspath_slices(DAY, DAY, "6h")) == [
        (midnight + timedelta(hours=hour), midnight + timedelta(hours=hour + 6))
        for hour in range(0, 24, 6)
    ]


def _ref_upstream(lazy: pl.LazyFrame, every: str, window: str) -> pl.DataFrame:
    per_upstream = (
        lazy.filter((pl.col("elem_type") == "A") & (pl.col("as_path_len") >= 2))
        .with_columns(pl.col("as_path_dedup").list.get(-2, null_on_oob=True).alias("upstream_asn"))
        .filter(pl.col("upstream_asn").is_not_null())
        .sort("ts")
        .group_by_dynamic("ts", every=every, group_by=["origin_asn", "upstream_asn"])
        .agg(observations=pl.len(), peers=pl.col("peer_asn").n_unique())
        .rename({"ts": "window_start"})
        .collect(engine="streaming")
    )
    if per_upstream.is_empty():
        return per_upstream
    return (
        per_upstream.with_columns(
            (
                pl.col("observations")
                / pl.col("observations").sum().over(["window_start", "origin_asn"])
            ).alias("share")
        )
        .group_by(["window_start", "origin_asn"])
        .agg(
            upstreams=pl.col("upstream_asn").unique(),
            upstream_count=pl.col("upstream_asn").n_unique(),
            primary_upstream=pl.col("upstream_asn")
            .sort_by("observations", descending=True)
            .first(),
            hhi_transit=(pl.col("share") ** 2).sum(),
            observations=pl.col("observations").sum(),
        )
        .with_columns(pl.lit(window).alias("window"))
        .sort(["window_start", "origin_asn"])
    )


def test_upstream_equivaut_group_by_dynamic(settings):
    got = compute_upstream(settings, DAY, DAY, "1h")
    ref = _ref_upstream(_scan(settings), "1h", "1h")
    assert_frame_equal(
        got.with_columns(pl.col("upstreams").list.sort()),
        ref.with_columns(pl.col("upstreams").list.sort()),
    )


@pytest.mark.parametrize("every", ["15m", "1h", "1d"])
def test_truncate_et_group_by_dynamic_decoupent_identiquement(every):
    """Frontières exactes, trous et passage de minuit : mêmes fenêtres."""
    frame = pl.DataFrame(
        {
            "ts": [
                datetime(2026, 8, 24, 0, 0),
                datetime(2026, 8, 24, 0, 14, 59),
                datetime(2026, 8, 24, 0, 15, 0),
                datetime(2026, 8, 24, 3, 0),
                datetime(2026, 8, 24, 23, 59, 59),
            ],
            "g": ["a"] * 5,
            "v": [1, 2, 3, 4, 5],
        }
    )
    dynamic = (
        frame.sort("ts")
        .group_by_dynamic("ts", every=every, group_by=["g"])
        .agg(pl.len().alias("n"), pl.col("v").sum())
        .rename({"ts": "window_start"})
        .sort("window_start")
    )
    truncated = (
        frame.with_columns(pl.col("ts").dt.truncate(every).alias("window_start"))
        .group_by(["g", "window_start"])
        .agg(pl.len().alias("n"), pl.col("v").sum())
        .sort("window_start")
    )
    assert_frame_equal(truncated, dynamic)


# ---------------------------------------------------------------------------
# 2. Score z robuste fenêtré
# ---------------------------------------------------------------------------
def _spike_elements() -> pl.DataFrame:
    rows: list[dict[str, Any]] = []
    series = {
        "197.155.64.0/22": ([1, 2, 1, 2, 1, 2, 1, 40], 37100),
        "102.64.0.0/12": ([3, 3, 3, 3, 3, 3, 3, 45], 36800),
        "41.0.0.0/8": ([2, 2, 2, 2, 2], 37100),
    }
    for prefix, (counts, origin) in series.items():
        for hour, count in enumerate(counts):
            for index in range(count):
                rows.append(
                    {
                        "ts": datetime(2026, 8, 24, hour, index),
                        "prefix": prefix,
                        "peer_asn": 64500 + (index % 3),
                        "collector": "rrc19",
                        "elem_type": "A",
                        "origin_asn": origin,
                    }
                )
    return pl.DataFrame(rows)


def _ref_spikes(frame: pl.DataFrame, threshold: float, minimum: int):
    hourly = (
        frame.lazy()
        .filter(pl.col("elem_type") != "R")
        .sort("ts")
        .group_by_dynamic("ts", every="1h", group_by=["prefix"])
        .agg(
            updates=pl.len(),
            peers=pl.col("peer_asn").n_unique(),
            collectors=pl.col("collector").unique(),
            withdrawals=(pl.col("elem_type") == "W").sum(),
            origin_asn=pl.col("origin_asn").drop_nulls().mode().first(),
        )
        .collect(engine="streaming")
    )
    found = []
    for prefix, group in hourly.group_by("prefix"):
        prefix_str = prefix[0] if isinstance(prefix, tuple) else prefix
        if group.height < 6:
            continue
        series = group.get_column("updates").cast(pl.Float64)
        scores = robust_zscore(series)
        for row, z in zip(group.iter_rows(named=True), scores.to_list(), strict=False):
            if z is None or z < threshold or row["updates"] < minimum:
                continue
            found.append((prefix_str, row["ts"], round(float(z), 2), int(row["updates"])))
    return sorted(found)


def test_churn_aggregation_par_collecteur_recompose_les_lots(monkeypatch):
    monkeypatch.setattr(detector_module, "_CHURN_INPUT_BATCH_ROWS", 3)
    frame = _spike_elements().with_columns(
        pl.Series(
            "collector",
            ["rrc19" if index % 2 else "rrc20" for index in range(len(_spike_elements()))],
        )
    )
    context = DetectionContext(start=DAY, end=DAY, elements=frame.lazy())

    reference = (
        frame.lazy()
        .filter(pl.col("elem_type") != "R")
        .with_columns(pl.col("ts").dt.truncate("1h").alias("window_start"))
        .group_by(["prefix", "window_start"])
        .agg(
            updates=pl.len(),
            peers=pl.col("peer_asn").n_unique(),
            collectors=pl.col("collector").unique(),
            withdrawals=(pl.col("elem_type") == "W").sum(),
            origin_asn=pl.col("origin_asn").drop_nulls().mode().first(),
        )
        .collect(engine="streaming")
        .with_columns(pl.col("collectors").list.sort())
        .sort(["prefix", "window_start"])
    )
    got = (
        ChurnSpikeDetector._aggregate_by_collector(context)
        .with_columns(pl.col("collectors").list.sort())
        .sort(["prefix", "window_start"])
    )
    assert_frame_equal(got, reference)


def _churn_event_signature(event: Event) -> tuple[Any, ...]:
    return (
        event.event_id,
        event.prefix,
        tuple(event.asns_involved),
        event.first_seen,
        event.last_seen,
        event.confidence,
        tuple(event.collectors),
        event.evidence,
        event.explanation,
    )


def test_churn_evenements_equivalents_au_calcul_monolithique(monkeypatch):
    """La détection bornée par fenêtre produit exactement les événements de référence.

    Trois collecteurs et des lots plus petits qu'une fenêtre forcent à la fois
    l'union des pairs, la recomposition des collecteurs et le découpage des
    agrégats intermédiaires.
    """
    monkeypatch.setattr(detector_module, "_CHURN_INPUT_BATCH_ROWS", 7)
    config = {"mad_threshold": 2.0, "min_absolute_updates": 1}
    base = _spike_elements()
    frame = pl.concat(
        [
            base.with_columns(
                pl.lit(collector).alias("collector"),
                (pl.col("peer_asn") + offset).alias("peer_asn"),
            )
            for collector, offset in (
                ("rrc19", 0),
                ("rrc20", 1_000),
                ("route-views2", 2_000),
            )
        ]
    )
    context = DetectionContext(start=DAY, end=DAY, elements=frame.lazy(), config=config)
    detector = ChurnSpikeDetector(config)
    got = sorted(detector.detect(context), key=lambda e: (e.prefix or "", e.first_seen))

    hourly = (
        frame.lazy()
        .filter(pl.col("elem_type") != "R")
        .with_columns(pl.col("ts").dt.truncate("1h").alias("window_start"))
        .group_by(["prefix", "window_start"])
        .agg(
            updates=pl.len(),
            peers=pl.col("peer_asn").n_unique(),
            collectors=pl.col("collector").unique(),
            withdrawals=(pl.col("elem_type") == "W").sum(),
            origin_asn=pl.col("origin_asn").drop_nulls().mode().first(),
        )
        .collect(engine="streaming")
    )
    expected: list[Event] = []
    for prefix, group in hourly.group_by("prefix"):
        if group.height < 6:
            continue
        prefix_str = prefix[0] if isinstance(prefix, tuple) else prefix
        series = group.get_column("updates").cast(pl.Float64)
        scores = robust_zscore(series)
        median = float(series.median())
        for row, score in zip(group.iter_rows(named=True), scores.to_list(), strict=False):
            if score is None or score < config["mad_threshold"]:
                continue
            if row["updates"] < config["min_absolute_updates"]:
                continue
            z = float(score)
            collectors = sorted(set(row["collectors"]))
            origin = int(row["origin_asn"]) if row["origin_asn"] is not None else None
            expected.append(
                detector.build_event(
                    context=context,
                    prefix=prefix_str,
                    asns=[origin] if origin else [],
                    first_seen=row["window_start"],
                    last_seen=row["window_start"] + timedelta(hours=1),
                    score=min(0.75, 0.25 + z / 40),
                    confidence=confidence_from_peers(int(row["peers"]), len(collectors)),
                    collectors=collectors,
                    evidence={
                        "updates_observed": int(row["updates"]),
                        "withdrawals": int(row["withdrawals"]),
                        "baseline_median": median,
                        "robust_zscore": round(z, 2),
                        "threshold": config["mad_threshold"],
                        "window": "1h",
                    },
                    explanation=(
                        f"{prefix_str} a généré {row['updates']} messages sur une heure, "
                        f"contre une médiane de {median:.0f} sur la fenêtre analysée "
                        f"(score z robuste {z:.1f}). Instabilité à corréler avec un "
                        f"événement réseau."
                    ),
                )
            )
    expected.sort(key=lambda e: (e.prefix or "", e.first_seen))

    assert [_churn_event_signature(event) for event in got] == [
        _churn_event_signature(event) for event in expected
    ]
    assert [event.score for event in got] == pytest.approx([event.score for event in expected])


def test_churn_spike_fenetre_equivaut_boucle_par_prefixe():
    frame = _spike_elements()
    config = {"mad_threshold": 2.0, "min_absolute_updates": 1}
    context = DetectionContext(start=DAY, end=DAY, elements=frame.lazy(), config=config)
    events = ChurnSpikeDetector(config).detect(context)

    got = sorted(
        (
            event.prefix,
            event.first_seen,
            event.evidence["robust_zscore"],
            event.evidence["updates_observed"],
        )
        for event in events
    )
    assert got == _ref_spikes(frame, threshold=2.0, minimum=1)
    # Le préfixe à cinq fenêtres est ignoré ; les deux autres ont un pic.
    assert {item[0] for item in got} == {"197.155.64.0/22", "102.64.0.0/12"}


def test_churn_spike_mad_nul_replie_sur_ecart_type():
    frame = _spike_elements()
    config = {"mad_threshold": 2.0, "min_absolute_updates": 1}
    context = DetectionContext(start=DAY, end=DAY, elements=frame.lazy(), config=config)
    events = ChurnSpikeDetector(config).detect(context)
    fallback = [e for e in events if e.prefix == "102.64.0.0/12"]
    # Série [3 x 7, 45] : le MAD vaut 0, le repli écart-type produit un score fini.
    assert len(fallback) == 1
    assert 2.0 <= fallback[0].evidence["robust_zscore"] < 10.0


def test_churn_spike_serie_constante_et_vide_ne_produit_rien():
    constant = pl.DataFrame(
        {
            "ts": [datetime(2026, 8, 24, hour) for hour in range(8)],
            "prefix": ["10.0.0.0/8"] * 8,
            "peer_asn": [174] * 8,
            "collector": ["rrc19"] * 8,
            "elem_type": ["A"] * 8,
            "origin_asn": [37100] * 8,
        }
    )
    config = {"mad_threshold": 2.0, "min_absolute_updates": 1}
    context = DetectionContext(start=DAY, end=DAY, elements=constant.lazy(), config=config)
    assert ChurnSpikeDetector(config).detect(context) == []

    empty = constant.clear()
    empty_context = DetectionContext(start=DAY, end=DAY, elements=empty.lazy(), config=config)
    assert ChurnSpikeDetector(config).detect(empty_context) == []


# ---------------------------------------------------------------------------
# 3. Index RPKI / IRR entier
# ---------------------------------------------------------------------------
def _text_index(entries: list[tuple[str, int, int]]) -> dict[str, list[tuple[int, int]]]:
    index: dict[str, list[tuple[int, int]]] = {}
    for prefix, asn, max_len in entries:
        network = ipaddress.ip_network(prefix, strict=False)
        index.setdefault(str(network), []).append((asn, max_len))
    return index


def _text_covering(index: dict[str, list[tuple[int, int]]], prefix: str):
    network = ipaddress.ip_network(prefix, strict=False)
    found = []
    for length in range(network.prefixlen + 1):
        candidate = str(network.supernet(new_prefix=length))
        for asn, max_len in index.get(candidate, ()):
            found.append((candidate, asn, max_len))
    return found


def _text_validate(index: dict[str, list[tuple[int, int]]], prefix: str, origin: int | None):
    covering = _text_covering(index, prefix)
    if not covering or origin is None:
        return RpkiStatus.NOT_FOUND
    length = ipaddress.ip_network(prefix, strict=False).prefixlen
    for _, asn, max_len in covering:
        if asn == origin and length <= max_len:
            return RpkiStatus.VALID
    return RpkiStatus.INVALID


_ROAS: list[tuple[str, int, int]] = [
    ("197.155.64.0/22", 37100, 24),
    ("102.64.0.0/12", 36800, 12),
    ("0.0.0.0/0", 64500, 0),
    ("2001:db8::/32", 65000, 48),
    ("2001:db8:1::/48", 65001, 48),
    ("::/0", 64501, 0),
]

_QUERIES = [
    "197.155.64.0/22",
    "197.155.64.0/24",
    "197.155.64.0/25",
    "102.64.0.0/16",
    "196.60.0.0/18",
    "8.8.8.0/24",
    "0.0.0.0/0",
    "2001:db8::/32",
    "2001:db8:1::/48",
    "2001:db8:1::/64",
    "2001:db9::/32",
    "::/0",
]


def _roa_validator() -> RpkiValidator:
    return RpkiValidator([RoaEntry(prefix=p, asn=a, max_len=m) for p, a, m in _ROAS])


@pytest.mark.parametrize("prefix", _QUERIES)
def test_index_rpki_entier_equivaut_index_textuel(prefix):
    validator = _roa_validator()
    index = _text_index(_ROAS)
    assert validator.covering_roas(prefix) == _text_covering(index, prefix)
    for origin in (None, 37100, 36800, 65000, 65001, 64500, 64501, 99999):
        assert validator.validate(prefix, origin) == _text_validate(index, prefix, origin)


def test_index_rpki_distingue_ipv4_et_ipv6_pour_la_route_par_defaut():
    validator = _roa_validator()
    v4 = validator.covering_roas("8.8.8.0/24")
    v6 = validator.covering_roas("2001:db9::/32")
    assert any(label == "0.0.0.0/0" for label, _, _ in v4)
    assert not any(label == "::/0" for label, _, _ in v4)
    assert any(label == "::/0" for label, _, _ in v6)
    assert not any(label == "0.0.0.0/0" for label, _, _ in v6)


def test_index_rpki_prefixe_invalide():
    validator = _roa_validator()
    assert validator.covering_roas("pas-un-prefixe") == []
    assert validator.validate("pas-un-prefixe", 37100) is RpkiStatus.NOT_FOUND


_IRR_ROUTES = [
    ("196.60.0.0/18", 37400, "RADB"),
    ("0.0.0.0/0", 64500, "RADB"),
    ("2001:db8::/32", 65000, "RIPE"),
    ("2001:db8:1::/48", 65001, "RADB"),
    ("::/0", 64501, "RIPE"),
]


def _irr_text_index(entries):
    index = {}
    for prefix, asn, source in entries:
        network = ipaddress.ip_network(prefix, strict=False)
        index.setdefault(str(network), []).append((asn, source))
    return index


def _irr_text_covering(index, prefix):
    network = ipaddress.ip_network(prefix, strict=False)
    found = []
    for length in range(network.prefixlen + 1):
        candidate = str(network.supernet(new_prefix=length))
        for asn, source in index.get(candidate, ()):
            found.append((candidate, asn, source))
    return found


@pytest.mark.parametrize("prefix", _QUERIES)
def test_index_irr_entier_equivaut_index_textuel(prefix):
    validator = IrrValidator(_IRR_ROUTES)
    index = _irr_text_index(_IRR_ROUTES)
    assert validator.covering_routes(prefix) == _irr_text_covering(index, prefix)


# ---------------------------------------------------------------------------
# 4. MOAS : préfixes multi-origines filtrés avant l'agrégation détaillée
# ---------------------------------------------------------------------------
def _moas_monolithique(context: DetectionContext, min_peers: int) -> list[Event]:
    """Ancien plan de ``MoasDetector`` : détail agrégé pour tous les couples.

    Conservé ici comme référence : l'optimisation ne doit changer ni les
    événements ni leurs preuves, seulement l'ensemble des lignes agrégées.
    """
    frame = (
        context.elements.filter((pl.col("elem_type") == "A") & pl.col("origin_asn").is_not_null())
        .group_by(["prefix", "origin_asn"])
        .agg(
            peers=pl.col("peer_asn").n_unique(),
            collectors=pl.col("collector").unique(),
            first_seen=pl.col("ts").min(),
            last_seen=pl.col("ts").max(),
            announcements=pl.len(),
            paths=pl.col("as_path_dedup").unique().head(5),
        )
        .collect(engine="streaming")
    )
    if frame.is_empty():
        return []
    multi = (
        frame.group_by("prefix")
        .agg(origin_count=pl.col("origin_asn").n_unique())
        .filter(pl.col("origin_count") > 1)
    )
    if multi.is_empty():
        return []
    detector = MoasDetector({"min_peers_per_origin": min_peers})
    events: list[Event] = []
    for prefix, group in frame.join(multi, on="prefix", how="inner").group_by("prefix"):
        prefix_str = prefix[0] if isinstance(prefix, tuple) else prefix
        rows = group.sort(
            ["announcements", "peers", "origin_asn"],
            descending=[True, True, False],
        ).to_dicts()
        incumbent = rows[0]
        challengers = [
            row
            for row in rows[1:]
            if row["peers"] >= min_peers
            and not detector._legitimate(context, prefix_str, incumbent, row)
        ]
        for challenger in challengers:
            origins = [int(incumbent["origin_asn"]), int(challenger["origin_asn"])]
            rpki_status = detector._rpki(context, prefix_str, int(challenger["origin_asn"]))
            score = detector._score(challenger, incumbent, rpki_status)
            collectors = sorted(set(challenger["collectors"]))
            events.append(
                detector.build_event(
                    context=context,
                    prefix=prefix_str,
                    asns=origins,
                    first_seen=challenger["first_seen"],
                    last_seen=challenger["last_seen"],
                    score=score,
                    confidence=confidence_from_peers(int(challenger["peers"]), len(collectors)),
                    collectors=collectors,
                    evidence={
                        "incumbent_origin": int(incumbent["origin_asn"]),
                        "incumbent_peers": int(incumbent["peers"]),
                        "incumbent_announcements": int(incumbent["announcements"]),
                        "competing_origin": int(challenger["origin_asn"]),
                        "competing_peers": int(challenger["peers"]),
                        "competing_announcements": int(challenger["announcements"]),
                        "rpki_status": rpki_status,
                        "collectors": collectors,
                    },
                    explanation=(
                        f"Le préfixe {prefix_str} est annoncé par AS{challenger['origin_asn']} "
                        f"alors que l'origine habituelle sur la fenêtre est "
                        f"AS{incumbent['origin_asn']}. Statut RPKI de l'origine concurrente : "
                        f"{rpki_status}. Candidat à investiguer, pas un détournement confirmé."
                    ),
                )
            )
    return events


def _moas_snapshot(events: list[Event]) -> list[dict[str, Any]]:
    return sorted(
        (event.model_dump(mode="json") for event in events),
        key=lambda event: event["event_id"],
    )


def _moas_rows() -> list[dict[str, Any]]:
    rows = [
        # MOAS simple : deux origines corroborées par deux pairs.
        _row(datetime(2026, 8, 24, 0, 5), peer_asn=174),
        _row(datetime(2026, 8, 24, 0, 5), peer_asn=3356),
        _row(datetime(2026, 8, 24, 0, 10), peer_asn=174),
        _row(
            datetime(2026, 8, 24, 0, 5),
            origin_asn=45090,
            path=(3356, 45090),
            peer_asn=174,
        ),
        _row(
            datetime(2026, 8, 24, 0, 5),
            origin_asn=45090,
            path=(6939, 45090),
            peer_asn=6453,
        ),
        # Une seule origine : jamais candidat.
        _row(datetime(2026, 8, 24, 0, 10), prefix="41.0.0.0/8", origin_asn=36800),
        _row(
            datetime(2026, 8, 24, 0, 10),
            prefix="41.0.0.0/8",
            origin_asn=36800,
            peer_asn=3356,
        ),
        # Deux origines mais un seul pair chacune : écartées par ``min_peers``.
        _row(datetime(2026, 8, 24, 0, 15), prefix="102.0.0.0/24", origin_asn=64500),
        _row(
            datetime(2026, 8, 24, 0, 15),
            prefix="102.0.0.0/24",
            origin_asn=64501,
            path=(3356, 64501),
        ),
        # Anycast connu, chemins disjoints : filtré, mais les chemins doivent
        # rester identiques entre les deux plans.
        _row(
            datetime(2026, 8, 24, 0, 20),
            prefix="192.0.2.0/24",
            origin_asn=65000,
            path=(174, 3320, 65000),
        ),
        _row(
            datetime(2026, 8, 24, 0, 20),
            prefix="192.0.2.0/24",
            origin_asn=65000,
            path=(174, 3320, 65000),
            peer_asn=3356,
        ),
        _row(
            datetime(2026, 8, 24, 0, 20),
            prefix="192.0.2.0/24",
            origin_asn=65001,
            path=(6939, 1299, 65001),
        ),
        _row(
            datetime(2026, 8, 24, 0, 20),
            prefix="192.0.2.0/24",
            origin_asn=65001,
            path=(6939, 1299, 65001),
            peer_asn=6453,
        ),
        # Retraits : ignorés par le filtre ``elem_type == "A"``.
        _row(datetime(2026, 8, 24, 0, 25), elem_type="W", origin_asn=45090),
        _row(
            datetime(2026, 8, 24, 0, 25),
            elem_type="W",
            prefix="41.0.0.0/8",
            origin_asn=36800,
        ),
    ]
    return rows


def test_moas_decompose_equivaut_au_plan_monolithique(caplog):
    import logging

    elements = pl.DataFrame(_moas_rows(), schema=BGP_ELEMENTS_SCHEMA, strict=False)
    context = DetectionContext(
        start=DAY,
        end=DAY,
        elements=elements.lazy(),
        anycast_prefixes=frozenset({"192.0.2.0/24"}),
        config={"detectors": {}},
    )
    config = {"min_peers_per_origin": 2}

    reference = _moas_monolithique(context, min_peers=2)
    with caplog.at_level(logging.INFO, logger="abrip.anomaly.detectors"):
        events = MoasDetector(config).detect(context)

    assert _moas_snapshot(events) == _moas_snapshot(reference)
    # Contrôle de non-vacuité : l'événement simple et l'événement détaillé
    # doivent bien être présents, et l'anycast connu doit rester filtré.
    prefixes = {event.prefix for event in events}
    assert prefixes == {"197.155.64.0/22"}
    markers = [getattr(record, "event", None) for record in caplog.records]
    assert "moas_multi_prefixes_started" in markers
    assert "moas_multi_prefixes_finished" in markers
    assert "moas_details_started" in markers
    assert "moas_details_finished" in markers


def _moas_events(
    rows: list[dict[str, Any]], *, anycast: frozenset[str] = frozenset()
) -> list[Event]:
    elements = pl.DataFrame(rows, schema=BGP_ELEMENTS_SCHEMA, strict=False)
    context = DetectionContext(
        start=DAY,
        end=DAY,
        elements=elements.lazy(),
        anycast_prefixes=anycast,
        config={"detectors": {}},
    )
    return MoasDetector({"min_peers_per_origin": 2}).detect(context)


def test_moas_origine_habituelle_deterministe_en_cas_d_egalite():
    """À annonces et pairs égaux, l'ordre des lignes ne doit pas changer l'événement."""
    rows = [
        _row(
            datetime(2026, 8, 24, 0, 5),
            prefix="203.0.113.0/24",
            origin_asn=64500,
            path=(3356, 64500),
            peer_asn=174,
        ),
        _row(
            datetime(2026, 8, 24, 0, 5),
            prefix="203.0.113.0/24",
            origin_asn=64500,
            path=(3356, 64500),
            peer_asn=3356,
        ),
        _row(
            datetime(2026, 8, 24, 0, 5),
            prefix="203.0.113.0/24",
            origin_asn=64501,
            path=(6939, 64501),
            peer_asn=174,
        ),
        _row(
            datetime(2026, 8, 24, 0, 5),
            prefix="203.0.113.0/24",
            origin_asn=64501,
            path=(6939, 64501),
            peer_asn=3356,
        ),
    ]

    direct = _moas_snapshot(_moas_events(rows))
    reversed_rows = _moas_snapshot(_moas_events(list(reversed(rows))))

    assert direct == reversed_rows
    assert len(direct) == 1
    evidence = direct[0]["evidence"]
    assert evidence["incumbent_origin"] == 64500
    assert evidence["competing_origin"] == 64501


def test_moas_journalise_les_prefixes_de_debug(monkeypatch, caplog):
    """Le diagnostic ciblé journalise les origines agrégées d'un préfixe demandé."""
    monkeypatch.setenv("ABRIP_MOAS_DEBUG_PREFIXES", "203.0.113.0/24")
    rows = [
        _row(
            datetime(2026, 8, 24, 0, 5),
            prefix="203.0.113.0/24",
            origin_asn=64500,
            path=(3356, 64500),
            peer_asn=174,
        ),
        _row(
            datetime(2026, 8, 24, 0, 5),
            prefix="203.0.113.0/24",
            origin_asn=64501,
            path=(6939, 64501),
            peer_asn=174,
        ),
        _row(
            datetime(2026, 8, 24, 0, 5),
            prefix="203.0.113.0/24",
            origin_asn=64501,
            path=(6939, 64501),
            peer_asn=3356,
        ),
    ]

    with caplog.at_level("INFO"):
        _moas_events(rows)

    assert any(
        "moas debug: 203.0.113.0/24 origines=" in record.message for record in caplog.records
    )
