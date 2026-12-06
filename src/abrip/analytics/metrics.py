"""Indicateurs BGP calculés sur la couche curée.

Tous les calculs sont écrits en Polars *lazy* : les filtres et projections sont
poussés au plus près de la lecture Parquet, ce qui évite de matérialiser des
millions de lignes pour produire quelques milliers d'agrégats.
"""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import polars as pl
from polars.io.partition import FileProviderArgs, SinkedPathsCallbackArgs

from abrip.config import Settings
from abrip.logging_conf import get_logger
from abrip.models import METRIC_COVERAGE_SCHEMA, METRIC_RPKI_COVERAGE_SCHEMA
from abrip.reference.rpki import RpkiValidator
from abrip.storage.catalog import Catalog, RunContext
from abrip.storage.parquet import (
    list_partition_collectors,
    read_partitions,
    write_frame,
)

log = get_logger(__name__)

WINDOW_ALIASES = {"5m": "5m", "15m": "15m", "1h": "1h", "6h": "6h", "24h": "1d", "1d": "1d"}
WINDOW_DELTAS = {
    "5m": timedelta(minutes=5),
    "15m": timedelta(minutes=15),
    "1h": timedelta(hours=1),
    "6h": timedelta(hours=6),
    "24h": timedelta(days=1),
    "1d": timedelta(days=1),
}


def _window(value: str) -> str:
    if value not in WINDOW_ALIASES:
        raise ValueError(f"Fenêtre inconnue : {value}. Valeurs acceptées : {list(WINDOW_ALIASES)}")
    return WINDOW_ALIASES[value]


@contextmanager
def _chronometrer_sous_etape(nom: str) -> Iterator[None]:
    """Encadre un calcul pour attribuer les relevés mémoire du runner.

    Le moniteur externe échantillonne la commande entière toutes les 30 s. Sans
    bornes explicites, un pic ne peut pas être rattaché à une métrique précise.
    """
    debut = perf_counter()
    log.info(
        "sous-étape analytics démarrée: %s",
        nom,
        extra={"event": "analytics_step_started", "analytics_step": nom},
    )
    statut = "ok"
    try:
        yield
    except Exception:
        statut = "failed"
        raise
    finally:
        duree = perf_counter() - debut
        journal = log.warning if statut == "failed" else log.info
        journal(
            "sous-étape analytics %s: %s (durée=%.2fs)",
            nom,
            statut,
            duree,
            extra={
                "event": "analytics_step_finished",
                "analytics_step": nom,
                "analytics_step_status": statut,
                "duration_s": round(duree, 3),
            },
        )


def _elements(
    settings: Settings, start: date, end: date, collectors: list[str] | None
) -> pl.LazyFrame:
    return read_partitions(
        settings.curated_dir,
        "bgp_elements",
        date_from=start.isoformat(),
        date_to=end.isoformat(),
        collectors=collectors,
    )


# ---------------------------------------------------------------------------
# F4.1 — churn
# ---------------------------------------------------------------------------
def _collecteurs_avec_donnees(
    settings: Settings, start: date, end: date, collectors: list[str] | None
) -> list[str]:
    """Collecteurs réellement présents, dans un ordre stable.

    Sert à découper les agrégats dont la clé contient déjà ``collector`` : le
    résultat est identique, mais l'état du moteur est borné à un collecteur.
    Les noms viennent des répertoires de partition, ce qui évite de décoder la
    colonne ``collector`` de plusieurs milliers de fichiers. Si le
    partitionnement par collecteur n'existe pas, on retombe sur la lecture de
    la colonne pour ne jamais inventer ni oublier un collecteur.
    """
    presents = list_partition_collectors(
        settings.curated_dir,
        "bgp_elements",
        date_from=start.isoformat(),
        date_to=end.isoformat(),
    )
    if presents is None:
        presents = (
            read_partitions(
                settings.curated_dir,
                "bgp_elements",
                date_from=start.isoformat(),
                date_to=end.isoformat(),
            )
            .select("collector")
            .unique()
            .collect(engine="streaming")
            .get_column("collector")
            .to_list()
        )
    wanted = set(collectors) if collectors else None
    return sorted(name for name in presents if wanted is None or name in wanted)


def _churn_par_collecteur(
    settings: Settings,
    start: date,
    end: date,
    window: str,
    collectors: list[str] | None,
) -> Iterator[tuple[str, str, pl.LazyFrame]]:
    """Produit les deux tables de churn collecteur par collecteur.

    Le découpage temporel se fait par ``dt.truncate`` puis ``group_by`` plutôt
    que par ``sort`` puis ``group_by_dynamic`` : l'ancrage est le même (fenêtres
    alignées sur l'époque, donc sur l'heure/minuit UTC), mais on évite le tri
    préalable obligatoire de ``group_by_dynamic`` et son moteur de fenêtres.
    Sur une journée de 60 M de lignes, c'est un facteur mesuré d'environ 6x.

    La clé de regroupement contient déjà ``collector`` : chaque collecteur est
    agrégé séparément. Les lignes sont identiques, mais l'état du group-by
    (deux ``n_unique`` par groupe) reste borné à un collecteur. Sans ce
    découpage, une journée à cinq collecteurs dépasse le seuil mémoire de
    Polars et le group-by passe son temps à spiller — 368 162 spills mesurés
    sur le run 46643837889 avant l'abandon.

    Chaque agrégation reste lazy et est écrite directement en Parquet par
    l'appelant : le run 46662468552 a encore franchi le seuil Polars pendant
    qu'un collecteur était calculé, avant que le résultat ne soit livré en
    DataFrame à l'écriture.
    """
    every = _window(window)

    for collecteur in _collecteurs_avec_donnees(settings, start, end, collectors):
        log.info(
            "churn: collecteur %s",
            collecteur,
            extra={"event": "analytics_churn_collector", "collector": collecteur},
        )
        lazy = (
            _elements(settings, start, end, [collecteur])
            # O9 : projection explicite au début du scan.
            .select(["collector", "prefix", "ts", "elem_type", "peer_asn", "origin_asn"])
            .filter(pl.col("elem_type") != "R")
            .with_columns(pl.col("ts").dt.truncate(every).alias("window_start"))
        )
        yield (
            collecteur,
            "metric_churn_prefix",
            lazy.group_by(["collector", "prefix", "window_start"])
            .agg(
                announcements=(pl.col("elem_type") == "A").sum(),
                withdrawals=(pl.col("elem_type") == "W").sum(),
                updates_total=pl.len(),
                distinct_peers=pl.col("peer_asn").n_unique(),
                distinct_origins=pl.col("origin_asn").n_unique(),
            )
            .with_columns(pl.lit(window).alias("window")),
        )
        yield (
            collecteur,
            "metric_churn_asn",
            lazy.filter(pl.col("origin_asn").is_not_null())
            .group_by(["collector", "origin_asn", "window_start"])
            .agg(
                announcements=(pl.col("elem_type") == "A").sum(),
                withdrawals=(pl.col("elem_type") == "W").sum(),
                updates_total=pl.len(),
                distinct_prefixes=pl.col("prefix").n_unique(),
            )
            .with_columns(pl.lit(window).alias("window")),
        )


def compute_churn(
    settings: Settings,
    start: date,
    end: date,
    window: str = "1h",
    collectors: list[str] | None = None,
) -> dict[str, pl.DataFrame]:
    """Annonces, retraits et total par fenêtre, déclinés par préfixe et par AS d'origine.

    Version en mémoire, pratique pour les petits volumes (tests, journées de
    démonstration). La chaîne de production utilise ``_churn_par_collecteur``
    pour écrire chaque table dès qu'elle est calculée.
    """
    lots: dict[str, list[pl.DataFrame]] = {
        "metric_churn_prefix": [],
        "metric_churn_asn": [],
    }
    for _, nom, lazy in _churn_par_collecteur(settings, start, end, window, collectors):
        lots[nom].append(lazy.collect(engine="streaming"))
    return {nom: pl.concat(frames) if frames else pl.DataFrame() for nom, frames in lots.items()}


# ---------------------------------------------------------------------------
# F4.2 — visibilité
# ---------------------------------------------------------------------------
def compute_visibility(
    settings: Settings,
    start: date,
    end: date,
    collectors: list[str] | None = None,
    *,
    ts_from: datetime | None = None,
    ts_to: datetime | None = None,
) -> pl.DataFrame:
    """Proportion de peers voyant chaque préfixe, ventilée local / extérieur.

    La ventilation est le point important : une chute de visibilité vue depuis
    l'extérieur mais pas depuis l'Afrique ne raconte pas la même histoire qu'une
    chute vue partout.
    """
    lazy = read_partitions(
        settings.curated_dir,
        "rib_snapshots",
        date_from=start.isoformat(),
        date_to=end.isoformat(),
        collectors=collectors,
    ).select(["snapshot_ts", "collector", "peer_asn", "prefix", "origin_asn", "as_path_len"])
    if ts_from is not None:
        lazy = lazy.filter(pl.col("snapshot_ts") >= ts_from)
    if ts_to is not None:
        lazy = lazy.filter(pl.col("snapshot_ts") < ts_to)
    roles = {c.name: c.role for c in settings.collectors}

    peers_per_snapshot = lazy.group_by(["snapshot_ts", "collector"]).agg(
        peers_total=pl.col("peer_asn").n_unique()
    )

    # Comptage au niveau (collecteur, peer) : un ASN present sur deux collecteurs
    # compte pour deux points de vue, ce qui est bien la realite de la mesure.
    seen = lazy.group_by(["snapshot_ts", "collector", "prefix"]).agg(
        peers_seeing=pl.col("peer_asn").n_unique(),
        origin_asn=pl.col("origin_asn").mode().first(),
        median_path_len=pl.col("as_path_len").median(),
    )

    joined = (
        seen.join(peers_per_snapshot, on=["snapshot_ts", "collector"], how="left")
        .with_columns(
            (pl.col("peers_seeing") / pl.col("peers_total")).alias("visibility_ratio"),
            pl.col("collector")
            .replace_strict(roles, default="local", return_dtype=pl.Utf8)
            .alias("collector_role"),
        )
        .collect(engine="streaming")
    )

    return (
        joined.group_by(["snapshot_ts", "prefix"])
        .agg(
            peers_seeing=pl.col("peers_seeing").sum(),
            peers_total=pl.col("peers_total").sum(),
            collectors_seeing=pl.col("collector").n_unique(),
            origin_asn=pl.col("origin_asn").mode().first(),
            median_path_len=pl.col("median_path_len").median(),
            visibility_local=pl.col("visibility_ratio")
            .filter(pl.col("collector_role") == "local")
            .mean(),
            visibility_external=pl.col("visibility_ratio")
            .filter(pl.col("collector_role") == "external")
            .mean(),
        )
        .with_columns((pl.col("peers_seeing") / pl.col("peers_total")).alias("visibility_ratio"))
        .sort(["snapshot_ts", "prefix"])
    )


# ---------------------------------------------------------------------------
# F4.3 — évolution des AS-paths
# ---------------------------------------------------------------------------
def compute_aspath(
    settings: Settings,
    start: date,
    end: date,
    window: str = "1h",
    collectors: list[str] | None = None,
) -> pl.DataFrame:
    return compute_aspath_lazy(settings, start, end, window, collectors).collect(engine="streaming")


def compute_aspath_lazy(
    settings: Settings,
    start: date,
    end: date,
    window: str = "1h",
    collectors: list[str] | None = None,
    *,
    ts_from: datetime | None = None,
    ts_to: datetime | None = None,
) -> pl.LazyFrame:
    every = _window(window)
    # O9 : projection explicite des colonnes lues par cette métrique.
    lazy = _elements(settings, start, end, collectors).select(
        [
            "ts",
            "elem_type",
            "origin_asn",
            "prefix",
            "as_path_dedup",
            "as_path_len",
            "has_as_set",
            "peer_asn",
        ]
    )
    if ts_from is not None:
        lazy = lazy.filter(pl.col("ts") >= ts_from)
    if ts_to is not None:
        lazy = lazy.filter(pl.col("ts") < ts_to)
    return (
        lazy.filter((pl.col("elem_type") == "A") & pl.col("origin_asn").is_not_null())
        .with_columns(
            pl.col("ts").dt.truncate(every).alias("window_start"),
        )
        .group_by(["prefix", "window_start"])
        .agg(
            distinct_paths=pl.col("as_path_dedup").n_unique(),
            distinct_origins=pl.col("origin_asn").n_unique(),
            origins=pl.col("origin_asn").unique(),
            median_path_len=pl.col("as_path_len").median(),
            max_path_len=pl.col("as_path_len").max(),
            has_as_set=pl.col("has_as_set").any(),
            announcements=pl.len(),
            peers=pl.col("peer_asn").n_unique(),
        )
        .with_columns(pl.lit(window).alias("window"))
    )


def _aspath_slices(start: date, end: date, window: str) -> Iterator[tuple[datetime, datetime]]:
    """Découpe la période en lots sans jamais couper une fenêtre d'agrégation."""
    _window(window)
    delta = WINDOW_DELTAS[window]
    slice_delta = max(delta, timedelta(hours=1))
    cursor = datetime.combine(start, datetime.min.time())
    stop = datetime.combine(end + timedelta(days=1), datetime.min.time())
    while cursor < stop:
        next_cursor = min(cursor + slice_delta, stop)
        yield cursor, next_cursor
        cursor = next_cursor


# ---------------------------------------------------------------------------
# F4.4 / F4.6 — upstreams et concentration
# ---------------------------------------------------------------------------
def compute_upstream(
    settings: Settings,
    start: date,
    end: date,
    window: str = "1h",
    collectors: list[str] | None = None,
) -> pl.DataFrame:
    """Suit l'AS immédiatement en amont de chaque AS d'origine.

    ``hhi_transit`` est l'indice de Herfindahl sur la répartition des upstreams :
    proche de 1, l'AS dépend d'un transitaire unique — une fragilité structurelle
    fréquente sur le continent.
    """
    every = _window(window)
    lazy = (
        _elements(settings, start, end, collectors)
        # O9 : projection explicite des colonnes lues par cette métrique.
        .select(["ts", "elem_type", "as_path_len", "as_path_dedup", "origin_asn", "peer_asn"])
        .filter((pl.col("elem_type") == "A") & (pl.col("as_path_len") >= 2))
        .with_columns(
            pl.col("as_path_dedup").list.get(-2, null_on_oob=True).alias("upstream_asn"),
            pl.col("ts").dt.truncate(every).alias("window_start"),
        )
        .filter(pl.col("upstream_asn").is_not_null())
    )

    per_upstream = (
        lazy.group_by(["origin_asn", "upstream_asn", "window_start"])
        .agg(observations=pl.len(), peers=pl.col("peer_asn").n_unique())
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


# ---------------------------------------------------------------------------
# F4.5 — indicateurs par pays
# ---------------------------------------------------------------------------
def compute_country(
    settings: Settings,
    upstream: pl.DataFrame,
    visibility: pl.DataFrame,
    ref_asn: pl.DataFrame,
    coverage: pl.DataFrame | None = None,
    *,
    visibility_by_country: pl.DataFrame | None = None,
) -> pl.DataFrame:
    """Agrège par pays : dépendance au transit et concentration.

    ``transit_dependency_ratio`` mesure la part des observations dont l'upstream
    immédiat n'est pas un AS africain — autrement dit, la part du routage qui
    sort du continent dès le premier saut.

    ``coverage_ratio`` (L2) est jointe ici plutôt que laissée dans sa seule
    table dédiée : c'est la valeur qui accompagne chaque chiffre pays dans
    l'interface, pour qu'un indicateur ne s'affiche jamais sans son propre
    degré de confiance.
    """
    if upstream.is_empty() or ref_asn.is_empty():
        return pl.DataFrame()

    african = ref_asn.filter(pl.col("is_african")).select(
        pl.col("asn").cast(pl.UInt32), pl.col("country_iso2")
    )
    african_set = set(african.get_column("asn").to_list())

    enriched = (
        upstream.with_columns(pl.col("origin_asn").cast(pl.UInt32))
        .join(african, left_on="origin_asn", right_on="asn", how="inner")
        .with_columns(pl.col("primary_upstream").is_in(african_set).alias("upstream_is_african"))
    )
    if enriched.is_empty():
        return pl.DataFrame()

    result = (
        enriched.group_by(["window_start", "country_iso2"])
        .agg(
            asns_observed=pl.col("origin_asn").n_unique(),
            avg_hhi_transit=pl.col("hhi_transit").mean(),
            avg_upstream_count=pl.col("upstream_count").mean(),
            transit_dependency_ratio=1 - pl.col("upstream_is_african").mean(),
        )
        .join(
            visibility_by_country
            if visibility_by_country is not None
            else _visibility_by_country(visibility, african),
            on=["country_iso2"],
            how="left",
        )
        .sort(["window_start", "country_iso2"])
    )
    if coverage is not None and not coverage.is_empty():
        # Jointure par pays seul : la couverture est évaluée sur toute la
        # fenêtre calculée, pas heure par heure — elle ne varie pas assez vite
        # pour qu'un découpage plus fin ait un sens.
        result = result.join(
            coverage.select("country_iso2", "coverage_ratio"),
            on="country_iso2",
            how="left",
        )
    else:
        result = result.with_columns(pl.lit(None, dtype=pl.Float64).alias("coverage_ratio"))
    return result


def _visibility_by_country(visibility: pl.DataFrame, african: pl.DataFrame) -> pl.DataFrame:
    if visibility.is_empty():
        return pl.DataFrame({"country_iso2": [], "avg_visibility": []})
    return _visibility_by_country_lazy(visibility.lazy(), african).collect(engine="streaming")


def _visibility_by_country_lazy(visibility: pl.LazyFrame, african: pl.DataFrame) -> pl.LazyFrame:
    return (
        visibility.with_columns(pl.col("origin_asn").cast(pl.UInt32))
        .join(african.lazy(), left_on="origin_asn", right_on="asn", how="inner")
        .group_by("country_iso2")
        .agg(
            avg_visibility=pl.col("visibility_ratio").mean(),
            prefixes_visible=pl.col("prefix").n_unique(),
        )
    )


# ---------------------------------------------------------------------------
# L2 — couverture observationnelle par pays
# ---------------------------------------------------------------------------
def compute_coverage(
    settings: Settings,
    start: date,
    end: date,
    ref_asn: pl.DataFrame,
    collectors: list[str] | None = None,
) -> pl.DataFrame:
    """Part des AS alloués à un pays effectivement vus depuis les collecteurs.

    La remédiation à une vue partielle n'est pas de prétendre la combler, mais
    de la mesurer et de la publier — voir ``docs/limites-et-remediations.md``
    (L2). Un pays à 8 % de couverture doit voir ses indicateurs marqués comme
    peu fiables, pas traités à égalité avec un pays à 90 %.
    """
    if ref_asn.is_empty():
        return pl.DataFrame(schema=METRIC_COVERAGE_SCHEMA)

    african = ref_asn.filter(pl.col("is_african")).select(
        pl.col("asn").cast(pl.UInt32), pl.col("country_iso2")
    )
    if african.is_empty():
        return pl.DataFrame(schema=METRIC_COVERAGE_SCHEMA)

    allocated = african.group_by("country_iso2").agg(asns_allocated=pl.col("asn").n_unique())

    # O8 : la table journalière `daily_prefix_origin` contient déjà une ligne
    # par (jour, préfixe, origine) ; en dériver les origines observées évite de
    # relire bgp_elements. Elle n'a pas de colonne collecteur et peut être
    # absente ou périmée : dans ces cas on retombe sur le scan direct.
    origins: pl.LazyFrame | None = None
    if not collectors:
        from abrip.analytics.daily import PREFIX_ORIGIN, summary_is_current

        days = [start + timedelta(days=offset) for offset in range((end - start).days + 1)]
        if summary_is_current(settings, PREFIX_ORIGIN, [day.isoformat() for day in days]):
            fichiers = [
                str(path)
                for day in days
                for path in sorted(
                    (settings.analytics_dir / PREFIX_ORIGIN / f"date={day.isoformat()}").glob(
                        "*.parquet"
                    )
                )
            ]
            if fichiers:
                # Même ensemble que le scan : la table agrège toutes les lignes
                # (annonces, retraits, RIB) par origine, comme `_elements`.
                origins = (
                    pl.scan_parquet(fichiers)
                    .select(pl.col("origin_asn").cast(pl.UInt32).alias("asn"))
                    .filter(pl.col("asn").is_not_null())
                    .unique()
                )
    if origins is None:
        origins = (
            _elements(settings, start, end, collectors)
            # O9 : seule l'origine est lue.
            .select(pl.col("origin_asn").cast(pl.UInt32).alias("asn"))
            .filter(pl.col("asn").is_not_null())
            .unique()
        )

    observed = (
        origins.join(african.lazy(), on="asn", how="inner")
        .group_by("country_iso2")
        .agg(asns_observed=pl.col("asn").n_unique())
        .collect(engine="streaming")
    )

    window_start = datetime.combine(start, datetime.min.time())
    return (
        allocated.join(observed, on="country_iso2", how="left")
        .with_columns(pl.col("asns_observed").fill_null(0))
        .with_columns(
            (pl.col("asns_observed") / pl.col("asns_allocated")).alias("coverage_ratio"),
            pl.lit(window_start).alias("window_start"),
        )
        .select(list(METRIC_COVERAGE_SCHEMA))
        .sort("country_iso2")
    )


# ---------------------------------------------------------------------------
# L4b — couverture ROA par pays
# ---------------------------------------------------------------------------
def compute_rpki_coverage(
    settings: Settings,
    start: date,
    end: date,
    ref_roa: pl.DataFrame,
    ref_asn: pl.DataFrame,
    collectors: list[str] | None = None,
) -> pl.DataFrame:
    """Part des préfixes annoncés couverte par un ROA valide, par pays.

    ``not-found`` est le statut RPKI majoritaire dans la zone AFRINIC : plutôt
    que de le subir comme un angle mort, cette métrique le mesure et le suit
    dans le temps. C'est une donnée que les opérateurs et régulateurs de la
    région n'ont, aujourd'hui, nulle part où consulter facilement (L4b).
    """
    if ref_asn.is_empty():
        return pl.DataFrame(schema=METRIC_RPKI_COVERAGE_SCHEMA)

    african = ref_asn.filter(pl.col("is_african")).select(
        pl.col("asn").cast(pl.UInt32), pl.col("country_iso2")
    )
    if african.is_empty():
        return pl.DataFrame(schema=METRIC_RPKI_COVERAGE_SCHEMA)

    announced = (
        _elements(settings, start, end, collectors)
        # O9 : projection explicite des colonnes lues par cette métrique.
        .select(["elem_type", "origin_asn", "prefix"])
        .filter((pl.col("elem_type") == "A") & pl.col("origin_asn").is_not_null())
        .select(
            pl.col("prefix"),
            pl.col("origin_asn").cast(pl.UInt32).alias("asn"),
        )
        .unique()
        .join(african.lazy(), on="asn", how="inner")
        .collect(engine="streaming")
    )
    if announced.is_empty():
        return pl.DataFrame(schema=METRIC_RPKI_COVERAGE_SCHEMA)

    validator = RpkiValidator.from_frame(ref_roa) if not ref_roa.is_empty() else None
    if validator is None:
        validated = announced.with_columns(pl.lit("not-found").alias("rpki_status"))
    else:
        validated = validator.validate_frame(announced, asn_col="asn")

    window_start = datetime.combine(start, datetime.min.time())
    return (
        validated.group_by("country_iso2")
        .agg(
            prefixes_announced=pl.col("prefix").n_unique(),
            prefixes_valid=pl.col("prefix").filter(pl.col("rpki_status") == "valid").n_unique(),
            prefixes_invalid=pl.col("prefix").filter(pl.col("rpki_status") == "invalid").n_unique(),
            prefixes_not_found=pl.col("prefix")
            .filter(pl.col("rpki_status") == "not-found")
            .n_unique(),
        )
        .with_columns(
            (pl.col("prefixes_valid") / pl.col("prefixes_announced")).alias("rpki_coverage_ratio"),
            pl.lit(window_start).alias("window_start"),
        )
        .select(list(METRIC_RPKI_COVERAGE_SCHEMA))
        .sort("country_iso2")
    )


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def compute_all(
    settings: Settings,
    catalog: Catalog,
    start: date,
    end: date,
    window: str | None = None,
    collectors: list[str] | None = None,
) -> dict[str, int]:
    window = window or settings.analytics.default_window
    written: dict[str, int] = {}

    with RunContext(
        catalog, "analytics.compute", start=str(start), end=str(end), window=window
    ) as run:
        with _chronometrer_sous_etape("churn"):
            # Garder le résultat lazy jusqu'au sink évite de matérialiser les
            # agrégats churn en DataFrames avant persistance.
            ecritures = {
                name: _EcritureParLots(settings, catalog, name, run.run_id)
                for name in ("metric_churn_prefix", "metric_churn_asn")
            }
            try:
                for collecteur, name, lazy in _churn_par_collecteur(
                    settings, start, end, window, collectors
                ):
                    log.info(
                        "churn: métrique %s démarrée pour %s",
                        name,
                        collecteur,
                        extra={
                            "event": "analytics_churn_metric_started",
                            "collector": collecteur,
                            "metric": name,
                        },
                    )
                    ecritures[name].ajouter_lazy(lazy)
                    log.info(
                        "churn: métrique %s terminée pour %s",
                        name,
                        collecteur,
                        extra={
                            "event": "analytics_churn_metric_finished",
                            "collector": collecteur,
                            "metric": name,
                        },
                    )
                    del lazy
                for name, ecriture in ecritures.items():
                    written[name] = ecriture.fermer()
            except BaseException:
                for ecriture in ecritures.values():
                    ecriture.annuler()
                raise
            del ecritures

        with _chronometrer_sous_etape("aspath"):
            ecriture = _EcritureParLots(settings, catalog, "metric_aspath", run.run_id)
            try:
                for ts_from, ts_to in _aspath_slices(start, end, window):
                    ecriture.ajouter_lazy(
                        compute_aspath_lazy(
                            settings,
                            start,
                            end,
                            window,
                            collectors,
                            ts_from=ts_from,
                            ts_to=ts_to,
                        )
                    )
                written["metric_aspath"] = ecriture.fermer()
            except BaseException:
                ecriture.annuler()
                raise

        ref_asn = _load_reference(settings, "ref_asn")

        with _chronometrer_sous_etape("coverage"):
            coverage = compute_coverage(settings, start, end, ref_asn, collectors)
            written["metric_coverage"] = _persist(
                settings, catalog, "metric_coverage", coverage, run.run_id
            )

        with _chronometrer_sous_etape("visibility"):
            ecriture = _EcritureParLots(settings, catalog, "metric_visibility", run.run_id)
            try:
                for ts_from, ts_to in _aspath_slices(start, end, "1h"):
                    ecriture.ajouter(
                        compute_visibility(
                            settings,
                            start,
                            end,
                            collectors,
                            ts_from=ts_from,
                            ts_to=ts_to,
                        )
                    )
                written["metric_visibility"] = ecriture.fermer()
            except BaseException:
                ecriture.annuler()
                raise

        if ref_asn.is_empty():
            visibility_by_country = _visibility_by_country(pl.DataFrame(), ref_asn)
        else:
            african = ref_asn.filter(pl.col("is_african")).select(
                pl.col("asn").cast(pl.UInt32), pl.col("country_iso2")
            )
        if written["metric_visibility"] and not ref_asn.is_empty():
            visibility_by_country = _visibility_by_country_lazy(
                read_partitions(
                    settings.analytics_dir,
                    "metric_visibility",
                    date_from=start.isoformat(),
                    date_to=end.isoformat(),
                ),
                african,
            ).collect(engine="streaming")
        elif not ref_asn.is_empty():
            visibility_by_country = _visibility_by_country(pl.DataFrame(), african)

        with _chronometrer_sous_etape("upstream"):
            upstream = compute_upstream(settings, start, end, window, collectors)
            written["metric_upstream"] = _persist(
                settings, catalog, "metric_upstream", upstream, run.run_id
            )

        with _chronometrer_sous_etape("country"):
            country = compute_country(
                settings,
                upstream,
                pl.DataFrame(),
                ref_asn,
                coverage,
                visibility_by_country=visibility_by_country,
            )
            del upstream, visibility_by_country, coverage
            written["metric_country"] = _persist(
                settings, catalog, "metric_country", country, run.run_id
            )
            del country

        with _chronometrer_sous_etape("rpki_coverage"):
            ref_roa = _load_reference(settings, "ref_roa")
            rpki_coverage = compute_rpki_coverage(
                settings, start, end, ref_roa, ref_asn, collectors
            )
            written["metric_rpki_coverage"] = _persist(
                settings, catalog, "metric_rpki_coverage", rpki_coverage, run.run_id
            )
            del rpki_coverage, ref_roa, ref_asn

        # Tables journalières qui évitent de relire bgp_elements (docs/performances.md).
        from abrip.analytics.daily import compute_daily_summaries

        with _chronometrer_sous_etape("daily_summaries"):
            written.update(compute_daily_summaries(settings, catalog, start, end, run.run_id))

        run.rows_out = sum(written.values())

    log.info("indicateurs calculés", extra=written)
    return written


def _timestamp_column(name: str, frame: pl.DataFrame) -> str:
    if "window_start" in frame.columns:
        return "window_start"
    if "snapshot_ts" in frame.columns:
        return "snapshot_ts"
    raise ValueError(f"Métrique {name} sans colonne temporelle : partitionnement impossible.")


def _persist(
    settings: Settings, catalog: Catalog, name: str, frame: pl.DataFrame, run_id: str
) -> int:
    """Écrit les métriques en partitions journalières, sans effacer l'historique."""
    if frame is None or frame.is_empty():
        return 0

    target = settings.analytics_dir / name
    timestamp = _timestamp_column(name, frame)
    _migrer_partitions_plates(target, name, catalog, run_id)

    rows_written = 0
    for day, partition in _by_day(frame, timestamp):
        _write_metric_partition(target, name, day, partition, catalog, run_id)
        rows_written += partition.height
    return rows_written


def _persist_lazy(
    settings: Settings,
    catalog: Catalog,
    name: str,
    lazy: pl.LazyFrame,
    run_id: str,
) -> int:
    """Écrit une métrique lazy sans matérialiser son résultat en DataFrame."""
    ecriture = _EcritureParLots(settings, catalog, name, run_id)
    try:
        ecriture.ajouter_lazy(lazy)
        return ecriture.fermer()
    except BaseException:
        ecriture.annuler()
        raise


def _migrer_partitions_plates(target: Path, name: str, catalog: Catalog, run_id: str) -> None:
    legacy_files = sorted(target.glob("*.parquet")) if target.exists() else []
    if not legacy_files:
        return
    legacy = pl.read_parquet(legacy_files)
    timestamp = _timestamp_column(name, legacy)
    for day, partition in _by_day(legacy, timestamp):
        _write_metric_partition(target, name, day, partition, catalog, run_id)
    for path in legacy_files:
        path.unlink()


class _EcritureParLots:
    """Écrit une agrégation en streaming vers des fragments Parquet.

    Les agrégats volumineux peuvent franchir le seuil mémoire de Polars si leur
    résultat est matérialisé avant persistance. Le sink écrit vers un répertoire
    de staging, puis les fragments sont publiés une fois le calcul terminé.
    """

    def __init__(self, settings: Settings, catalog: Catalog, name: str, run_id: str) -> None:
        self._root = settings.analytics_dir / name
        self._name = name
        self._catalog = catalog
        self._run_id = run_id
        self._timestamp: str | None = None
        self._rows: dict[str, int] = {}
        self._staging = self._root.parent.parent / f".{name}-staging-{uuid4().hex}"
        self._sink_index = 0
        _migrer_partitions_plates(self._root, name, catalog, run_id)

    def ajouter(self, frame: pl.DataFrame | None) -> None:
        """Compatibilité pour les appels de test et les petits volumes."""
        if frame is None or frame.is_empty():
            return
        if self._timestamp is None:
            self._timestamp = _timestamp_column(self._name, frame)
        self.ajouter_lazy(frame.lazy())

    def ajouter_lazy(self, lazy: pl.LazyFrame) -> None:
        """Écrit l'agrégat streaming directement en fragments journaliers."""
        if self._timestamp is None:
            schema = lazy.collect_schema()
            if "window_start" in schema:
                self._timestamp = "window_start"
            elif "snapshot_ts" in schema:
                self._timestamp = "snapshot_ts"
            else:
                raise ValueError(
                    f"Métrique {self._name} sans colonne temporelle : partitionnement impossible."
                )

        day_key = "_abrip_day"
        partitioned = lazy.with_columns(
            pl.col(self._timestamp).dt.date().cast(pl.String).alias(day_key)
        )

        sink_index = self._sink_index
        self._sink_index += 1

        def file_path(args: FileProviderArgs) -> Path:
            day = str(args.partition_keys.item(0, 0))
            self._rows.setdefault(day, 0)
            return (
                self._staging
                / f"date={day}"
                / f"part-{sink_index:05d}-{args.index_in_partition:05d}.parquet"
            )

        def written(args: SinkedPathsCallbackArgs) -> None:
            for item in args.paths:
                if item.num_rows <= 0:
                    continue
                path = Path(item.path)
                day = next(part for part in path.parts if part.startswith("date="))[5:]
                self._rows[day] += item.num_rows
                log.info(
                    "métrique: fragment Parquet écrit",
                    extra={
                        "event": "analytics_metric_fragment_written",
                        "metric": self._name,
                        "date": day,
                        "rows": item.num_rows,
                        "bytes": item.num_bytes,
                    },
                )

        # Le fragment temporaire reste isolé : si le calcul échoue, les résultats
        # incomplets ne remplacent pas la partition actuellement publiée.
        log.info(
            "métrique: écriture streaming démarrée",
            extra={
                "event": "analytics_metric_sink_started",
                "metric": self._name,
                "sink_index": sink_index,
            },
        )
        partitioned.sink_parquet(
            pl.PartitionBy(
                self._staging,
                file_path_provider=file_path,
                key=day_key,
                include_key=False,
                max_rows_per_file=1_000_000,
                approximate_bytes_per_file=None,
            ),
            compression="zstd",
            statistics=True,
            mkdir=True,
            sinked_paths_callback=written,
            engine="streaming",
        )
        log.info(
            "métrique: écriture streaming terminée",
            extra={
                "event": "analytics_metric_sink_finished",
                "metric": self._name,
                "sink_index": sink_index,
            },
        )

    def annuler(self) -> None:
        """Supprime le staging sans modifier les partitions publiées."""
        shutil.rmtree(self._staging, ignore_errors=True)

    def fermer(self) -> int:
        backups: list[tuple[Path, Path, list[Path], list[Path]]] = []
        try:
            for day, rows in sorted(self._rows.items()):
                if rows <= 0:
                    continue
                target = self._root / f"date={day}"
                staged_files = sorted((self._staging / f"date={day}").glob("*.parquet"))
                target.mkdir(parents=True, exist_ok=True)
                backup = self._staging / "backup" / f"date={day}"
                backup.mkdir(parents=True, exist_ok=True)
                stale_files = list(target.glob("part-*.parquet"))
                backups.append((target, backup, stale_files, []))
                for stale in stale_files:
                    stale.replace(backup / stale.name)
                for staged in staged_files:
                    published = target / staged.name
                    staged.replace(published)
                    backups[-1][3].append(published)
                _register_metric_partition(
                    self._root, self._name, day, rows, self._catalog, self._run_id
                )
            return sum(self._rows.values())
        except BaseException:
            for _target, backup, stale_files, published_files in reversed(backups):
                for published in published_files:
                    if published.exists():
                        published.unlink()
                for previous in stale_files:
                    saved = backup / previous.name
                    if saved.exists():
                        saved.replace(previous)
            raise
        finally:
            shutil.rmtree(self._staging, ignore_errors=True)


def _by_day(frame: pl.DataFrame, timestamp: str) -> list[tuple[str, pl.DataFrame]]:
    """Regroupe une métrique temporelle par date UTC, sans garder la colonne auxiliaire.

    Cas courant (une seule journée, aucune valeur nulle) : la trame est rendue
    telle quelle. L'ancien chemin la recopiait deux fois — ``with_columns`` puis
    ``partition_by`` — ce qui doublait le pic mémoire juste au moment d'écrire
    une métrique volumineuse.
    """
    if frame.is_empty():
        return []
    colonne = frame.get_column(timestamp)
    minimum = colonne.min()
    maximum = colonne.max()
    if (
        minimum is not None
        and maximum is not None
        and colonne.null_count() == 0
        and str(minimum)[:10] == str(maximum)[:10]
    ):
        return [(str(minimum)[:10], frame)]
    grouped = frame.filter(pl.col(timestamp).is_not_null()).with_columns(
        pl.col(timestamp).dt.date().cast(pl.String).alias("_day")
    )
    partitions = []
    for group in grouped.partition_by("_day", maintain_order=True):
        day = str(group.get_column("_day")[0])
        partitions.append((day, group.drop("_day")))
    return partitions


def _write_metric_partition(
    root: Path, name: str, day: str, frame: pl.DataFrame, catalog: Catalog, run_id: str
) -> None:
    target = root / f"date={day}"
    write_frame(frame, target)
    _register_metric_partition(root, name, day, frame.height, catalog, run_id)


def _register_metric_partition(
    root: Path, name: str, day: str, rows: int, catalog: Catalog, run_id: str
) -> None:
    target = root / f"date={day}"
    size = sum(path.stat().st_size for path in target.glob("*.parquet"))
    catalog.register_partition(name, str(target), rows, size, run_id)


def _load_reference(settings: Settings, name: str) -> pl.DataFrame:
    path = settings.reference_dir / name
    files = sorted(path.glob("**/*.parquet")) if path.exists() else []
    return pl.read_parquet(files) if files else pl.DataFrame()


def latest_reference_path(settings: Settings, name: str) -> Path | None:
    path = settings.reference_dir / name
    if not path.exists():
        return None
    return path
