"""Santé, métadonnées et vue d'ensemble."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query

from abrip import __version__
from abrip.api.deps import DataAccess, get_data_access
from abrip.api.overview import build_overview, overview_from_rows
from abrip.api.schemas import (
    CollectorInfo,
    CountryCoverage,
    DataQuality,
    Health,
    LayerStatus,
    Overview,
    RoaSummary,
    SilentCollector,
    SourceFreshness,
)
from abrip.config import get_settings
from abrip.storage.catalog import Catalog

router = APIRouter(tags=["système"])


@router.get("/health", response_model=Health, summary="État du service et fraîcheur des données")
def health(data: DataAccess = Depends(get_data_access)) -> Health:
    layers: list[LayerStatus] = []
    # En mode distant, compter les lignes ouvrirait des milliers de fichiers HF
    # à chaque sonde (l'hébergeur appelle /api/health toutes les 30 s) : le
    # manifeste suffit à dire qu'une couche est présente.
    distant = data.remote_base is not None
    for table in ("bgp_elements", "rib_snapshots", "events", "metric_visibility", "ref_asn"):
        if not data.exists(table):
            layers.append(LayerStatus(name=table, present=False))
            continue
        if distant:
            # Bornes à la journée depuis le manifeste (aucune lecture de
            # données) : le sélecteur de dates du frontend en a besoin.
            try:
                jours = sorted(data.partition_values(table, "date"))
            except HTTPException:
                jours = []
            layers.append(
                LayerStatus(
                    name=table,
                    present=True,
                    oldest=f"{jours[0]}T00:00:00" if jours else None,
                    newest=f"{jours[-1]}T23:59:59" if jours else None,
                )
            )
            continue
        source = data.table(table)
        rows = data.scalar(f"SELECT count(*) FROM {source}")
        column = _time_column(table)
        oldest = newest = None
        if column:
            bounds = data.query(f"SELECT min({column}) AS a, max({column}) AS b FROM {source}")
            if bounds:
                oldest, newest = str(bounds[0]["a"]), str(bounds[0]["b"])
        layers.append(
            LayerStatus(name=table, present=True, rows=int(rows or 0), oldest=oldest, newest=newest)
        )

    last_run = None
    settings = get_settings()
    if settings.catalog_path.exists():
        last_run = Catalog(settings.catalog_path, read_only=True).coverage().get("last_run")

    degraded = any(
        layer.name in ("bgp_elements", "events") and not layer.present for layer in layers
    )
    return Health(
        status="degraded" if degraded else "ok",
        version=__version__,
        generated_at=datetime.now(UTC),
        layers=layers,
        last_run=last_run,
    )


def _time_column(table: str) -> str | None:
    return {
        "bgp_elements": "ts",
        "rib_snapshots": "snapshot_ts",
        "events": "first_seen",
        "metric_visibility": "snapshot_ts",
    }.get(table)


@router.get("/quality", response_model=DataQuality, summary="Fraîcheur et couverture des données")
def quality(data: DataAccess = Depends(get_data_access)) -> DataQuality:
    """Qualité des données à partir du catalogue et des référentiels.

    Aucune donnée n'est recalculée ici : le but est d'exposer ce qui est déjà
    connu (journal d'ingestion, référentiels) pour repérer une source muette ou
    une couverture manquante avant d'ouvrir l'application.
    """
    settings = get_settings()
    if settings.catalog_path.exists():
        coverage = Catalog(settings.catalog_path, read_only=True).coverage()
    else:
        coverage = {"ingestion": [], "last_run": None}

    today = datetime.now(UTC).date()
    sources: list[SourceFreshness] = []
    last_by_collector: dict[str, datetime] = {}
    for entry in coverage["ingestion"]:
        newest = entry["to"]
        oldest = entry["from"]
        sources.append(
            SourceFreshness(
                collector=entry["collector"],
                file_type=entry["file_type"],
                files=int(entry["files"]),
                oldest=oldest,
                newest=newest,
                age_days=(today - newest.date()).days if newest else None,
            )
        )
        if newest and (
            entry["collector"] not in last_by_collector
            or newest > last_by_collector[entry["collector"]]
        ):
            last_by_collector[entry["collector"]] = newest

    countries: list[CountryCoverage] = []
    if data.exists("ref_asn"):
        rows = data.query(
            f"""SELECT country_iso2, count(*) AS total, bool_or(is_african) AS african
                FROM {data.table("ref_asn")} WHERE country_iso2 IS NOT NULL
                GROUP BY 1 ORDER BY 2 DESC LIMIT 10"""
        )
        countries = [
            CountryCoverage(
                country_iso2=str(row["country_iso2"]),
                asns=int(row["total"]),
                african=bool(row["african"]),
            )
            for row in rows
        ]

    roas = RoaSummary(roas=0, prefixes=0)
    if data.exists("ref_roa"):
        row = data.query(
            f"SELECT count(*) AS total, count(DISTINCT prefix) AS prefixes FROM {data.table('ref_roa')}"
        )[0]
        roas = RoaSummary(roas=int(row["total"]), prefixes=int(row["prefixes"]))

    silent: list[SilentCollector] = []
    for collector in settings.collectors:
        newest = last_by_collector.get(collector.name)
        age = (today - newest.date()).days if newest else None
        if age is None or age > 2:
            silent.append(
                SilentCollector(
                    name=collector.name,
                    enabled=collector.enabled,
                    last_file_ts=newest,
                    age_days=age,
                )
            )

    return DataQuality(
        generated_at=datetime.now(UTC),
        sources=sources,
        countries=countries,
        roa=roas,
        silent_collectors=silent,
    )


def resumer_collecteurs(chemins: list[str]) -> dict[str, dict]:
    """Fichiers et dernière date par collecteur, à partir des chemins du manifeste."""
    stats: dict[str, dict] = {}
    for chemin in chemins:
        collecteur = re.search(r"collector=([^/]+)", chemin)
        if not collecteur:
            continue
        entree = stats.setdefault(collecteur.group(1), {"files": 0, "last": None})
        entree["files"] += 1
        jour = re.search(r"date=(\d{4}-\d{2}-\d{2})", chemin)
        if jour and (entree["last"] is None or jour.group(1) > entree["last"]):
            entree["last"] = jour.group(1)
    return stats


@router.get("/meta/collectors", response_model=list[CollectorInfo], summary="Collecteurs suivis")
def collectors(data: DataAccess = Depends(get_data_access)) -> list[CollectorInfo]:
    settings = get_settings()
    stats: dict[str, dict] = {}
    if data.remote_base is not None:
        # Pas de catalogue local sur le service : compter depuis le manifeste.
        stats = resumer_collecteurs(data.manifest_paths("bgp_elements"))
    elif settings.catalog_path.exists():
        coverage = Catalog(settings.catalog_path, read_only=True).coverage()
        for row in coverage["ingestion"]:
            entry = stats.setdefault(row["collector"], {"files": 0, "last": None})
            entry["files"] += row["files"]
            entry["last"] = max(filter(None, [entry["last"], row["to"]]), default=None)

    return [
        CollectorInfo(
            name=c.name,
            project=c.project,
            location=c.location,
            role=c.role,
            enabled=c.enabled,
            files_ingested=stats.get(c.name, {}).get("files", 0),
            last_file_ts=stats.get(c.name, {}).get("last"),
        )
        for c in settings.collectors
    ]


@router.get("/overview", response_model=Overview, summary="Synthèse du routage africain")
def overview(
    window: str = Query("7d", pattern=r"^\d+d$", description="Profondeur, par exemple 7d"),
    data: DataAccess = Depends(get_data_access),
) -> Overview:
    days = int(window.rstrip("d"))
    precalcule = _overview_precalcule(data, days)
    if precalcule is not None:
        return precalcule
    return data.cached(f"overview:{days}", lambda: build_overview(data, days))


def _overview_precalcule(data: DataAccess, days: int) -> Overview | None:
    """Synthèse préparée par le pipeline, si elle correspond à la fenêtre demandée."""
    if not data.exists("overview_summary"):
        return None
    rows = data.query(
        f"""SELECT window_from, window_to, days, indicator, key, value
            FROM {data.table("overview_summary")}
            WHERE days = ?
            ORDER BY window_to DESC
            LIMIT 500""",
        [days],
    )
    if not rows:
        return None
    dernier = rows[0]["window_to"]
    return overview_from_rows([row for row in rows if row["window_to"] == dernier])


def warm_overview(data: DataAccess) -> None:
    """Remplit le cache de la synthèse par défaut (7 jours) au démarrage."""
    if _overview_precalcule(data, 7) is not None:
        return
    data.cached("overview:7", lambda: build_overview(data, 7))


def _build_overview(data: DataAccess, days: int) -> Overview:
    # O8-like : la table journalière résume déjà les éléments (une ligne par
    # jour, préfixe et origine). Sur elle, la synthèse ne lit que quelques
    # centaines de Mo au lieu des dizaines de Go de bgp_elements, qui suffisaient
    # à dépasser la mémoire d'un hébergeur gratuit.
    daily = data.optional_table("daily_prefix_origin")
    if daily is not None:
        bounds = data.query(f"SELECT min(day) AS a, max(day) AS b FROM {daily}")[0]
        end = bounds["b"]
        start = end - timedelta(days=days) if end is not None else None
        totals = data.query(
            f"""SELECT count(DISTINCT prefix) AS prefixes,
                       count(DISTINCT origin_asn) AS asns
                FROM {daily} WHERE day >= ?""",
            [start],
        )[0]
        top = data.query(
            f"""SELECT prefix,
                       sum(announcements) + sum(withdrawals) AS updates,
                       count(DISTINCT origin_asn) AS origins,
                       sum(withdrawals) AS withdrawals
                FROM {daily} WHERE day >= ?
                GROUP BY 1 ORDER BY updates DESC LIMIT 10""",
            [start],
        )
    else:
        elements = data.table("bgp_elements")
        bounds = data.query(f"SELECT min(ts) AS a, max(ts) AS b FROM {elements}")[0]
        end = bounds["b"]
        # Bornes dérivées du même scan : un second passage sur la table
        # complète coûtait cher en mode distant.
        start = end - timedelta(days=days) if end is not None else None
        totals = data.query(
            f"""SELECT count(DISTINCT prefix) AS prefixes,
                       count(DISTINCT origin_asn) AS asns
                FROM {elements} WHERE ts >= ?""",
            [start],
        )[0]
        top = data.query(
            f"""SELECT prefix, count(*) AS updates,
                       count(DISTINCT origin_asn) AS origins,
                       sum(CASE WHEN elem_type = 'W' THEN 1 ELSE 0 END) AS withdrawals
                FROM {elements} WHERE ts >= ? AND elem_type <> 'R'
                GROUP BY 1 ORDER BY updates DESC LIMIT 10""",
            [start],
        )

    countries = 0
    if data.exists("ref_asn"):
        countries = int(
            data.scalar(
                f"SELECT count(DISTINCT country_iso2) FROM {data.table('ref_asn')} WHERE is_african"
            )
            or 0
        )

    median_visibility = None
    if data.exists("metric_visibility"):
        median_visibility = data.scalar(
            f"SELECT median(visibility_ratio) FROM {data.table('metric_visibility')}"
        )

    by_severity: dict[str, int] = {}
    by_detector: dict[str, int] = {}
    if data.exists("events"):
        events = data.table("events")
        by_severity = {
            r["severity"]: int(r["n"])
            for r in data.query(
                f"SELECT severity, count(*) AS n FROM {events} WHERE first_seen >= ? GROUP BY 1",
                [start],
            )
        }
        by_detector = {
            r["detector"]: int(r["n"])
            for r in data.query(
                f"SELECT detector, count(*) AS n FROM {events} WHERE first_seen >= ? GROUP BY 1",
                [start],
            )
        }

    return Overview(
        window_from=str(start) if start else None,
        window_to=str(end) if end else None,
        prefixes_tracked=int(totals["prefixes"] or 0),
        asns_tracked=int(totals["asns"] or 0),
        countries_tracked=countries,
        median_visibility=float(median_visibility) if median_visibility is not None else None,
        events_by_severity=by_severity,
        events_by_detector=by_detector,
        top_unstable_prefixes=[
            {
                k: (int(v) if isinstance(v, (int, float)) and k != "prefix" else v)
                for k, v in row.items()
            }
            for row in top
        ],
    )
