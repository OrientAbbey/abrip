"""Exploration : AS, préfixes, pays, recherche unifiée."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from abrip.analytics.daily import PREFIX_ORIGIN, summary_is_current
from abrip.analytics.precompute import ASN_PREFIX_STATS, stats_is_current
from abrip.api.deps import DataAccess, clamp_limit, get_data_access
from abrip.api.schemas import (
    AsnDetail,
    AsnEvent,
    AsnIdentity,
    AsnNames,
    AsnPrefix,
    AsnSummary,
    AsnUpstream,
    CountryIndicator,
    Page,
    PrefixDetail,
    PrefixEvent,
    PrefixOrigin,
    PrefixSummary,
    RoaEntry,
    SearchHit,
    TopPath,
    VisibilitySnapshot,
)
from abrip.api.search import escape_like
from abrip.config import get_settings

router = APIRouter(tags=["exploration"])


def _journalier_disponible(data: DataAccess) -> bool:
    """La table journalière peut-elle servir cette requête ?

    En distant, il n'y a pas de dates de modification locales à comparer : le
    manifeste est regénéré après la matrice journalière, sa présence fait donc
    foi (même raisonnement que pour `asn_prefix_stats` dans `asn_detail`).
    """
    return data.exists(PREFIX_ORIGIN) and (
        data.remote_base is not None or summary_is_current(data.settings, PREFIX_ORIGIN)
    )


@router.get(
    "/asns/names",
    response_model=AsnNames,
    summary="Table de correspondance ASN → nom, pour l'affichage",
)
def asn_names(data: DataAccess = Depends(get_data_access)) -> AsnNames:
    """Nom court (AS2Org ``aut_name``) ou, à défaut, nom d'organisation, par ASN.

    Une seule table, chargée une fois côté client (voir ``useAsnNames`` côté
    frontend) : ``ref_as_org`` reste petite (quelques milliers de lignes au
    plus), un aller-retour suffit plutôt qu'une jointure par composant.
    """
    if not data.exists("ref_as_org"):
        return AsnNames(root={})
    rows = data.query(
        f"""SELECT asn, coalesce(asn_name, org_name) AS name
            FROM {data.table("ref_as_org")}
            WHERE coalesce(asn_name, org_name) IS NOT NULL"""
    )
    return AsnNames(root={str(row["asn"]): row["name"] for row in rows})


@router.get("/asns", response_model=Page[AsnSummary], summary="Systèmes autonomes suivis")
def list_asns(
    country: str | None = Query(None, min_length=2, max_length=2),
    q: str | None = Query(None, description="Recherche par numéro d'AS"),
    african_only: bool = Query(True),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    data: DataAccess = Depends(get_data_access),
) -> Page[AsnSummary]:
    limit = clamp_limit(limit)
    elements = data.table("bgp_elements")
    ref = data.optional_table("ref_asn")
    upstream = data.optional_table("metric_upstream")
    events = data.optional_table("events")

    conditions: list[str] = ["e.origin_asn IS NOT NULL"]
    params: list[object] = []
    if country:
        conditions.append("r.country_iso2 = ?")
        params.append(country.upper())
    if african_only and ref:
        conditions.append("r.is_african")
    if q:
        conditions.append(r"CAST(e.origin_asn AS VARCHAR) LIKE ? ESCAPE '\'")
        params.append(f"%{escape_like(q)}%")

    ref_join = f"LEFT JOIN {ref} r ON r.asn = e.origin_asn" if ref else ""
    ref_cols = (
        "r.country_iso2, r.is_african" if ref else "NULL AS country_iso2, false AS is_african"
    )

    if _journalier_disponible(data):
        # Même agrégat depuis la table journalière (0,6 s -> 0,05 s à 50 M de lignes) :
        # `updates` y est la somme annonces + retraits + RIB, comme le count(*) d'origine.
        base = f"""
            SELECT e.origin_asn AS asn, {ref_cols},
                   count(DISTINCT e.prefix) AS prefixes,
                   sum(e.announcements + e.withdrawals + e.ribs) AS updates
            FROM {data.table(PREFIX_ORIGIN)} e
            {ref_join}
            WHERE {" AND ".join(conditions)}
            GROUP BY 1, 2, 3
        """
    else:
        base = f"""
            SELECT e.origin_asn AS asn, {ref_cols},
                   count(DISTINCT e.prefix) AS prefixes,
                   count(*) AS updates
            FROM {elements} e
            {ref_join}
            WHERE {" AND ".join(conditions)}
            GROUP BY 1, 2, 3
        """
    total = int(data.scalar(f"SELECT count(*) FROM ({base})", params) or 0)
    rows = data.query(
        f"{base} ORDER BY updates DESC, asn LIMIT ? OFFSET ?", [*params, limit, offset]
    )

    up_by_asn = {}
    if upstream and rows:
        asns = [int(r["asn"]) for r in rows]
        placeholders = ",".join("?" * len(asns))
        up_by_asn = {
            int(r["origin_asn"]): r
            for r in data.query(
                f"""SELECT origin_asn, arg_max(upstream_count, window_start) AS upstream_count,
                           arg_max(primary_upstream, window_start) AS primary_upstream,
                           round(avg(hhi_transit), 6) AS hhi_transit
                    FROM {upstream} WHERE origin_asn IN ({placeholders}) GROUP BY 1""",
                asns,
            )
        }

    open_events: dict[int, int] = {}
    if events and rows:
        open_events = {
            int(r["asn"]): int(r["n"])
            for r in data.query(
                # DuckDB refuse UNNEST dans un SELECT agrégé : on déplie
                # d'abord dans une sous-requête, on agrège ensuite.
                f"""SELECT asn, count(*) AS n FROM (
                        SELECT unnest(asns_involved) AS asn FROM {events}
                    ) GROUP BY 1"""
            )
        }

    items = [
        AsnSummary(
            asn=int(r["asn"]),
            country_iso2=r.get("country_iso2"),
            is_african=bool(r.get("is_african")),
            prefixes=int(r["prefixes"]),
            updates=int(r["updates"]),
            upstream_count=_int_or_none(up_by_asn.get(int(r["asn"]), {}).get("upstream_count")),
            primary_upstream=_int_or_none(up_by_asn.get(int(r["asn"]), {}).get("primary_upstream")),
            hhi_transit=_float_or_none(up_by_asn.get(int(r["asn"]), {}).get("hhi_transit")),
            open_events=open_events.get(int(r["asn"]), 0),
        )
        for r in rows
    ]
    return Page[AsnSummary](items=items, total=total, limit=limit, offset=offset)


@router.get("/asns/{asn}", response_model=AsnDetail, summary="Fiche d'un système autonome")
def asn_detail(asn: int, data: DataAccess = Depends(get_data_access)) -> AsnDetail:
    settings = get_settings()
    # En production, les Parquet viennent du dataset distant : `stats_is_current`
    # ne peut pas comparer les dates de modification locales. Le manifeste est
    # regénéré après la matrice journalière, sa présence suffit donc à faire foi.
    if data.remote_base is not None:
        jours_curés = data.partition_values("bgp_elements", "date")
        jours_précalculés = data.partition_values(ASN_PREFIX_STATS, "date")
        stats_disponibles = bool(jours_curés) and jours_curés <= jours_précalculés
    else:
        stats_disponibles = data.exists(ASN_PREFIX_STATS) and stats_is_current(settings)
    if stats_disponibles:
        # Une partition par jour et par pair : agréger compteurs/dates par
        # préfixe, puis compter les pairs distincts sur toute la fenêtre.
        prefixes = data.query(
            f"""SELECT prefix,
                       sum(updates) AS updates,
                       min(first_seen) AS first_seen,
                       max(last_seen) AS last_seen,
                       count(DISTINCT peer_asn) AS peers
                FROM {data.table(ASN_PREFIX_STATS)} WHERE asn = ?
                GROUP BY 1 ORDER BY updates DESC LIMIT 200""",
            [asn],
        )
    else:
        elements = data.table("bgp_elements")
        prefixes = data.query(
            f"""SELECT prefix, count(*) AS updates, min(ts) AS first_seen, max(ts) AS last_seen,
                       count(DISTINCT peer_asn) AS peers
                FROM {elements} WHERE origin_asn = ? AND elem_type = 'A'
                GROUP BY 1 ORDER BY updates DESC LIMIT 200""",
            [asn],
        )
    if not prefixes:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "asn_not_found",
                "message": f"AS{asn} n'apparaît pas dans les données disponibles.",
            },
        )

    identity = {}
    if data.exists("ref_asn"):
        rows = data.query(f"SELECT * FROM {data.table('ref_asn')} WHERE asn = ?", [asn])
        identity = rows[0] if rows else {}

    upstreams = []
    if data.exists("metric_upstream"):
        upstreams = data.query(
            f"""SELECT primary_upstream, avg(hhi_transit) AS hhi_transit,
                       max(upstream_count) AS upstream_count, count(*) AS windows
                FROM {data.table("metric_upstream")} WHERE origin_asn = ?
                GROUP BY 1 ORDER BY windows DESC""",
            [asn],
        )

    events = []
    if data.exists("events"):
        events = data.query(
            f"""SELECT event_id, detector, severity, score, prefix, first_seen, explanation
                FROM {data.table("events")}
                WHERE list_contains(asns_involved, ?) ORDER BY first_seen DESC LIMIT 50""",
            [asn],
        )

    return AsnDetail(
        asn=asn,
        identity=AsnIdentity(**identity),
        prefixes=[AsnPrefix(**row) for row in prefixes],
        upstreams=[AsnUpstream(**row) for row in upstreams],
        events=[AsnEvent(**row) for row in events],
    )


@router.get("/prefixes", response_model=Page[PrefixSummary], summary="Préfixes observés")
def list_prefixes(
    q: str | None = Query(None),
    origin_asn: int | None = Query(None),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    data: DataAccess = Depends(get_data_access),
) -> Page[PrefixSummary]:
    limit = clamp_limit(limit)
    params: list[object] = []
    if _journalier_disponible(data):
        # Depuis la table journalière : quelques centaines de milliers de lignes au lieu
        # de tout bgp_elements (4,8 s à 50 M de lignes, voir docs/performances.md).
        conditions = ["TRUE"]
        if q:
            conditions.append(r"prefix LIKE ? ESCAPE '\'")
            params.append(f"{escape_like(q)}%")
        if origin_asn is not None:
            conditions.append("origin_asn = ?")
            params.append(origin_asn)
        # La sous-requête a déjà une ligne par (préfixe, origine) : le nombre
        # d'origines distinctes est simplement son nombre de lignes. Éviter
        # `count(DISTINCT)` retire l'état d'agrégation que DuckDB ne sait pas
        # déborder sur disque (cause du 500 observé à 320 Mo).
        base = f"""
            SELECT prefix, arg_max(origin_asn, upd) FILTER (WHERE origin_asn IS NOT NULL) AS origin_asn,
                   sum(upd) AS updates, count(*) AS distinct_origins
            FROM (SELECT prefix, origin_asn, sum(announcements + withdrawals) AS upd
                  FROM {data.table(PREFIX_ORIGIN)} WHERE {" AND ".join(conditions)}
                  GROUP BY 1, 2)
            GROUP BY 1 HAVING sum(upd) > 0
        """
    else:
        elements = data.table("bgp_elements")
        conditions = ["elem_type <> 'R'"]
        if q:
            conditions.append(r"prefix LIKE ? ESCAPE '\'")
            params.append(f"{escape_like(q)}%")
        if origin_asn is not None:
            conditions.append("origin_asn = ?")
            params.append(origin_asn)
        base = f"""
            SELECT prefix, mode(origin_asn) AS origin_asn, count(*) AS updates,
                   count(DISTINCT origin_asn) AS distinct_origins
            FROM {elements} WHERE {" AND ".join(conditions)} GROUP BY 1
        """
    total = int(data.scalar(f"SELECT count(*) FROM ({base})", params) or 0)
    # Départage par préfixe : sans cela, deux préfixes à égalité d'activité changent
    # de page d'un appel à l'autre.
    rows = data.query(
        f"{base} ORDER BY updates DESC, prefix LIMIT ? OFFSET ?", [*params, limit, offset]
    )

    visibility: dict[str, float] = {}
    if data.exists("metric_visibility") and rows:
        placeholders = ",".join("?" * len(rows))
        visibility = {
            r["prefix"]: float(r["v"])
            for r in data.query(
                f"""SELECT prefix, round(avg(visibility_ratio), 6) AS v
                    FROM {data.table("metric_visibility")}
                    WHERE prefix IN ({placeholders}) GROUP BY 1""",
                [r["prefix"] for r in rows],
            )
        }

    items = [
        PrefixSummary(
            prefix=r["prefix"],
            origin_asn=_int_or_none(r["origin_asn"]),
            visibility_ratio=visibility.get(r["prefix"]),
            distinct_origins=int(r["distinct_origins"]),
            updates=int(r["updates"]),
        )
        for r in rows
    ]
    return Page[PrefixSummary](items=items, total=total, limit=limit, offset=offset)


@router.get("/prefixes/{prefix:path}", response_model=PrefixDetail, summary="Fiche d'un préfixe")
def prefix_detail(prefix: str, data: DataAccess = Depends(get_data_access)) -> PrefixDetail:
    elements = data.table("bgp_elements")
    origins = data.query(
        f"""SELECT origin_asn, count(*) AS announcements, min(ts) AS first_seen,
                   max(ts) AS last_seen, count(DISTINCT peer_asn) AS peers
            FROM {elements} WHERE prefix = ? AND elem_type = 'A' AND origin_asn IS NOT NULL
            GROUP BY 1 ORDER BY announcements DESC""",
        [prefix],
    )
    if not origins:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "prefix_not_found",
                "message": f"Le préfixe {prefix} n'apparaît pas dans les données disponibles.",
            },
        )

    paths = data.query(
        f"""SELECT list_aggregate(as_path_dedup, 'string_agg', ' ') AS as_path,
                   count(*) AS observations, count(DISTINCT peer_asn) AS peers
            FROM {elements} WHERE prefix = ? AND elem_type = 'A'
            GROUP BY 1 ORDER BY observations DESC LIMIT 15""",
        [prefix],
    )

    visibility = []
    if data.exists("metric_visibility"):
        visibility = data.query(
            f"""SELECT snapshot_ts, visibility_ratio, peers_seeing, peers_total, collectors_seeing
                FROM {data.table("metric_visibility")} WHERE prefix = ?
                ORDER BY snapshot_ts""",
            [prefix],
        )

    roa = []
    if data.exists("ref_roa"):
        roa = data.query(
            f"SELECT prefix, asn, max_len, ta FROM {data.table('ref_roa')} WHERE prefix = ?",
            [prefix],
        )

    events = []
    if data.exists("events"):
        events = data.query(
            f"""SELECT event_id, detector, severity, score, confidence, first_seen, explanation
                FROM {data.table("events")} WHERE prefix = ? ORDER BY first_seen DESC LIMIT 50""",
            [prefix],
        )

    return PrefixDetail(
        prefix=prefix,
        origins=[PrefixOrigin(**row) for row in origins],
        top_paths=[TopPath(**row) for row in paths],
        visibility=[VisibilitySnapshot(**row) for row in visibility],
        roa=[RoaEntry(**row) for row in roa],
        events=[PrefixEvent(**row) for row in events],
    )


@router.get(
    "/countries", response_model=list[CountryIndicator], summary="Indicateurs agrégés par pays"
)
def countries(data: DataAccess = Depends(get_data_access)) -> list[CountryIndicator]:
    if not data.exists("metric_country"):
        return []
    rpki_join = ""
    rpki_select = "NULL AS rpki_coverage_ratio"
    if data.exists("metric_rpki_coverage"):
        rpki_select = "round(avg(r.rpki_coverage_ratio), 6) AS rpki_coverage_ratio"
        rpki_join = (
            f"LEFT JOIN {data.table('metric_rpki_coverage')} r ON r.country_iso2 = c.country_iso2"
        )
    rows = data.query(
        f"""SELECT c.country_iso2 AS country_iso2,
                   round(avg(c.transit_dependency_ratio), 6) AS transit_dependency_ratio,
                   round(avg(c.avg_hhi_transit), 6) AS hhi_transit,
                   round(avg(c.avg_upstream_count), 6) AS avg_upstream_count,
                   max(c.asns_observed) AS asns_observed,
                   round(avg(c.avg_visibility), 6) AS avg_visibility,
                   max(c.prefixes_visible) AS prefixes_visible,
                   round(avg(c.coverage_ratio), 6) AS coverage_ratio,
                   {rpki_select}
            FROM {data.table("metric_country")} c
            {rpki_join}
            GROUP BY 1
            ORDER BY transit_dependency_ratio DESC"""
    )
    return [CountryIndicator(**row) for row in rows]


@router.get("/search", response_model=list[SearchHit], summary="Recherche unifiée")
def search(
    q: str = Query(..., min_length=1), data: DataAccess = Depends(get_data_access)
) -> list[SearchHit]:
    hits: list[SearchHit] = []
    term = q.strip()

    if term.upper().startswith("AS") and term[2:].isdigit():
        term = term[2:]

    if term.isdigit() and data.exists("ref_asn"):
        for row in data.query(
            f"""SELECT asn, country_iso2, is_african FROM {data.table("ref_asn")}
                WHERE CAST(asn AS VARCHAR) LIKE ? ESCAPE '\' LIMIT 10""",
            [f"{escape_like(term)}%"],
        ):
            hits.append(
                SearchHit(
                    kind="asn",
                    value=str(row["asn"]),
                    label=f"AS{row['asn']}",
                    detail={"country": row["country_iso2"], "african": row["is_african"]},
                )
            )

    if any(char in term for char in "./:") or term[:1].isdigit():
        for row in data.query(
            f"""SELECT DISTINCT prefix FROM {data.table("bgp_elements")}
                WHERE prefix LIKE ? ESCAPE '\' LIMIT 10""",
            [f"{escape_like(term)}%"],
        ):
            hits.append(SearchHit(kind="prefix", value=row["prefix"], label=row["prefix"]))

    if len(term) == 2 and term.isalpha() and data.exists("ref_asn"):
        count = data.scalar(
            f"SELECT count(*) FROM {data.table('ref_asn')} WHERE country_iso2 = ?", [term.upper()]
        )
        if count:
            hits.append(
                SearchHit(
                    kind="country",
                    value=term.upper(),
                    label=term.upper(),
                    detail={"asns": int(count)},
                )
            )
    return hits[:20]


def _int_or_none(value: Any) -> int | None:
    return int(value) if value is not None else None


def _float_or_none(value: Any) -> float | None:
    return round(float(value), 4) if value is not None else None
