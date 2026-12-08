"""O6 — cache borné des violations valley-free.

Le cache ne doit changer aucun événement, réutiliser les séquences de chemins
répétées, respecter sa borne et ne jamais confondre deux chemins distincts.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

import polars as pl

from abrip.anomaly.base import DetectionContext
from abrip.anomaly.detectors import ValleyFreeDetector
from abrip.models import Event
from abrip.reference.relationships import RelationshipIndex

JOUR = datetime(2026, 8, 24, tzinfo=None)
# 36800 est client de 3320 et 174 ; réannoncer 174 vers 36700 est une fuite.
FUITE = (3320, 36800, 174, 36700)
CONFORME = (174, 36800)


def _index() -> RelationshipIndex:
    frame = pl.DataFrame(
        {
            "as_a": [174, 3320, 174, 3320, 174],
            "as_b": [36800, 36800, 36700, 36700, 3320],
            "relationship": ["p2c", "p2c", "p2c", "p2c", "p2p"],
        }
    )
    return RelationshipIndex(frame)


def _row(prefix: str, path: tuple[int, ...], peer: int) -> dict[str, Any]:
    return {
        "ts": JOUR,
        "prefix": prefix,
        "origin_asn": path[-1],
        "peer_asn": peer,
        "elem_type": "A",
        "collector": "rrc19",
        "as_path_dedup": list(path),
        "as_path_len": len(path),
    }


def _contexte(prefixes: int = 50) -> DetectionContext:
    rows: list[dict[str, Any]] = []
    for index in range(prefixes):
        prefix = f"198.51.{index % 256}.0/24"
        # Le même chemin de fuite revient sous chaque préfixe : la séquence est
        # identique, la clé du cache aussi. Deux peers par préfixe pour
        # atteindre ``min_peers``.
        for peer in (174, 3356):
            rows.append(_row(prefix, FUITE, peer))
        rows.append(_row(prefix, CONFORME, 174))
    return DetectionContext(
        start=JOUR.date(),
        end=JOUR.date(),
        elements=pl.DataFrame(rows).lazy(),
        relationships=_index(),
        run_id="test-valley-free",
    )


def _empreinte(events: list[Event]) -> list[dict[str, Any]]:
    return sorted((event.model_dump() for event in events), key=lambda e: e["event_id"])


def test_cache_ne_change_aucun_evenement():
    context = _contexte()
    sans = ValleyFreeDetector({"path_cache_size": 0}).detect(context)
    avec = ValleyFreeDetector({"path_cache_size": 10_000}).detect(context)
    evince = ValleyFreeDetector({"path_cache_size": 1}).detect(context)

    assert _empreinte(sans) == _empreinte(avec) == _empreinte(evince)
    assert sans, "le scénario doit produire au moins un incident de fuite"


def test_classifie_chaque_chemin_distinct_une_fois(caplog):
    with caplog.at_level(logging.INFO, logger="abrip.anomaly.detectors"):
        ValleyFreeDetector({}).detect(_contexte(prefixes=50))

    mesures = [
        r for r in caplog.records if getattr(r, "event", None) == "valley_free_paths_classified"
    ]
    assert mesures
    mesure = mesures[0]
    # Une seule séquence distincte (le chemin conforme a moins de 3 AS et est
    # filtré) est classée, quel que soit le nombre de préfixes qui la portent.
    assert mesure.distinct_paths == 1
    assert mesure.violating_paths == 1


def test_cache_ne_confond_pas_deux_chemins_distincts():
    rows = [
        _row("198.51.1.0/24", FUITE, 174),
        _row("198.51.1.0/24", (3320, 36800, 36700, 174), 174),
    ]
    context = DetectionContext(
        start=JOUR.date(),
        end=JOUR.date(),
        elements=pl.DataFrame(rows).lazy(),
        relationships=_index(),
    )

    sans = ValleyFreeDetector({"path_cache_size": 0}).detect(context)
    avec = ValleyFreeDetector({"path_cache_size": 10_000}).detect(context)

    assert _empreinte(sans) == _empreinte(avec)
