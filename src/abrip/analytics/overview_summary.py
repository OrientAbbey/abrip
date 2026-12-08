"""Précalcul de la synthèse de la vue d'ensemble.

L'API reconstruisait cette synthèse à chaque démarrage (ou toutes les 60 s) en
relisant ``metric_visibility`` et ``events`` : plusieurs centaines de Mo en
HTTPS sur un hébergeur gratuit. La même fonction est ici exécutée là où les
ressources sont disponibles (runner du pipeline), puis publiée en une table de
quelques dizaines de lignes que l'API lit directement.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import polars as pl

from abrip.config import Settings
from abrip.logging_conf import get_logger
from abrip.storage.catalog import Catalog
from abrip.storage.parquet import write_frame

log = get_logger(__name__)

OVERVIEW_SUMMARY = "overview_summary"

# Forme longue : une ligne par indicateur (et clé éventuelle).
OVERVIEW_SUMMARY_SCHEMA: dict[str, Any] = {
    "window_from": pl.Utf8,
    "window_to": pl.Utf8,
    "days": pl.UInt16,
    "indicator": pl.Utf8,
    "key": pl.Utf8,
    "value": pl.Float64,
}


def compute_overview_summary(
    settings: Settings,
    catalog: Catalog | None,
    day: date,
    days: int = 7,
    run_id: str | None = None,
) -> int:
    """Calcule la synthèse pour la fenêtre finissant à ``day`` et la persiste."""
    from abrip.api.deps import DataAccess
    from abrip.api.overview import build_overview, summary_rows

    data = DataAccess(settings)
    overview = build_overview(data, days)
    frame = pl.DataFrame(summary_rows(overview, days), schema=OVERVIEW_SUMMARY_SCHEMA)
    target = settings.analytics_dir / OVERVIEW_SUMMARY / f"date={day.isoformat()}"
    write_frame(frame, target)
    if catalog is not None and run_id:
        taille = sum(f.stat().st_size for f in target.glob("*.parquet"))
        catalog.register_partition(OVERVIEW_SUMMARY, str(target), frame.height, taille, run_id)
    log.info(
        "synthèse de la vue d'ensemble précalculée",
        extra={"event": "overview_summary_finished", "rows": frame.height, "days": days},
    )
    return frame.height
