"""Construction de la vue d'ensemble, partagée par l'API et le précalcul.

L'API la calcule à la demande, sauf si le pipeline a déjà publié
``analytics/overview_summary`` : sur un hébergeur à 512 Mo et un lien lent vers
Hugging Face, relire ``metric_visibility`` et ``events`` à chaque appel était
injouable. Le précalcul réutilise exactement la même fonction, donc les valeurs
affichées ne changent pas.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from abrip.api.deps import DataAccess
from abrip.api.schemas import Overview


def build_overview(data: DataAccess, days: int) -> Overview:
    # La table journalière résume déjà les éléments (une ligne par jour,
    # préfixe et origine). Sur elle, la synthèse ne lit que quelques centaines
    # de Mo au lieu des dizaines de Go de bgp_elements.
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


# --- forme longue persistée -------------------------------------------------
def summary_rows(overview: Overview, days: int) -> list[dict[str, Any]]:
    """Aplatit la synthèse en lignes (indicateur, clé, valeur), petite table HF."""
    rows: list[dict[str, Any]] = [
        {
            "window_from": overview.window_from,
            "window_to": overview.window_to,
            "days": days,
            "indicator": "summary",
            "key": None,
            "value": float(overview.prefixes_tracked),
        },
        {
            "window_from": overview.window_from,
            "window_to": overview.window_to,
            "days": days,
            "indicator": "asns",
            "key": None,
            "value": float(overview.asns_tracked),
        },
        {
            "window_from": overview.window_from,
            "window_to": overview.window_to,
            "days": days,
            "indicator": "countries",
            "key": None,
            "value": float(overview.countries_tracked),
        },
    ]
    if overview.median_visibility is not None:
        rows.append(
            {
                "window_from": overview.window_from,
                "window_to": overview.window_to,
                "days": days,
                "indicator": "median_visibility",
                "key": None,
                "value": overview.median_visibility,
            }
        )
    for severite, nombre in overview.events_by_severity.items():
        rows.append(
            {
                "window_from": overview.window_from,
                "window_to": overview.window_to,
                "days": days,
                "indicator": "events_by_severity",
                "key": severite,
                "value": float(nombre),
            }
        )
    for detecteur, nombre in overview.events_by_detector.items():
        rows.append(
            {
                "window_from": overview.window_from,
                "window_to": overview.window_to,
                "days": days,
                "indicator": "events_by_detector",
                "key": detecteur,
                "value": float(nombre),
            }
        )
    for prefixe in overview.top_unstable_prefixes:
        for champ in ("updates", "origins", "withdrawals"):
            rows.append(
                {
                    "window_from": overview.window_from,
                    "window_to": overview.window_to,
                    "days": days,
                    "indicator": f"top_{champ}",
                    "key": str(prefixe.get("prefix")),
                    "value": float(prefixe.get(champ) or 0),
                }
            )
    return rows


def overview_from_rows(rows: list[dict[str, Any]]) -> Overview | None:
    """Reconstruit la synthèse depuis les lignes persistées, ou ``None`` si vides."""
    if not rows:
        return None
    valeurs = {row["indicator"]: row["value"] for row in rows if row["indicator"] != "top_updates"}
    par_severite: dict[str, int] = {}
    par_detecteur: dict[str, int] = {}
    prefixes: dict[str, dict[str, Any]] = {}
    for row in rows:
        indicateur = row["indicator"]
        if indicateur == "events_by_severity":
            par_severite[str(row["key"])] = int(row["value"])
        elif indicateur == "events_by_detector":
            par_detecteur[str(row["key"])] = int(row["value"])
        elif indicateur.startswith("top_"):
            prefixes.setdefault(str(row["key"]), {"prefix": str(row["key"])})[
                indicateur.removeprefix("top_")
            ] = int(row["value"])
    return Overview(
        window_from=rows[0]["window_from"],
        window_to=rows[0]["window_to"],
        prefixes_tracked=int(valeurs.get("summary", 0)),
        asns_tracked=int(valeurs.get("asns", 0)),
        countries_tracked=int(valeurs.get("countries", 0)),
        median_visibility=valeurs.get("median_visibility"),
        events_by_severity=par_severite,
        events_by_detector=par_detecteur,
        top_unstable_prefixes=sorted(prefixes.values(), key=lambda p: -int(p.get("updates", 0))),
    )
