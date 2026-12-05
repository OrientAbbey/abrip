"""O1 — équivalence de la base d'annonces partagée entre détecteurs.

La base agrège une seule fois les annonces par ``(préfixe, origine)``. Ces tests
vérifient qu'elle porte exactement les mêmes valeurs que l'agrégation propre à
chaque détecteur, qu'elle n'est construite qu'une fois, et que les détecteurs qui
la consomment produisent les mêmes événements qu'avant. Le churn horaire garde son
agrégation séparée : il ne doit jamais déclencher la base.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import polars as pl
from polars.testing import assert_frame_equal

from abrip.anomaly.base import DetectionContext
from abrip.anomaly.detectors import (
    BogonDetector,
    ChurnSpikeDetector,
    MoasDetector,
    RpkiInvalidDetector,
    SubprefixDetector,
)
from abrip.etl.normalize import is_bogon_prefix, is_private_asn
from abrip.models import BGP_ELEMENTS_SCHEMA, RoaEntry
from abrip.reference.rpki import RpkiValidator

DAY = date(2026, 8, 24)

_BASE_ROW: dict[str, Any] = {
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
    prefix: str = "197.155.64.0/22",
    origin_asn: int | None = 37100,
    peer_asn: int = 174,
    collector: str = "rrc19",
    elem_type: str = "A",
    path: tuple[int, ...] = (3320, 37100),
) -> dict[str, Any]:
    return {
        **_BASE_ROW,
        "ts": ts,
        "prefix": prefix,
        "prefix_ip_version": 6 if ":" in prefix else 4,
        "prefix_len": int(prefix.split("/")[1]),
        "origin_asn": origin_asn,
        "peer_asn": peer_asn,
        "collector": collector,
        "elem_type": elem_type,
        "as_path": list(path),
        "as_path_dedup": list(path),
        "as_path_len": len(path),
    }


def _context(rows: list[dict[str, Any]]) -> DetectionContext:
    elements = pl.DataFrame(rows, schema=BGP_ELEMENTS_SCHEMA, strict=False)
    return DetectionContext(start=DAY, end=DAY, elements=elements.lazy())


def _rows() -> list[dict[str, Any]]:
    return [
        # Préfixe normal, deux pairs et deux collecteurs.
        _row(datetime(2026, 8, 24, 0, 1), peer_asn=174),
        _row(datetime(2026, 8, 24, 0, 2), peer_asn=3356, collector="rrc20"),
        # Préfixe non routable, origine nulle (bogon doit la conserver).
        _row(datetime(2026, 8, 24, 0, 3), prefix="10.0.0.0/8", origin_asn=None),
        # Origine privée sur un préfixe public.
        _row(datetime(2026, 8, 24, 0, 4), prefix="192.0.2.0/24", origin_asn=64512),
        # Retrait : jamais agrégé.
        _row(datetime(2026, 8, 24, 0, 5), prefix="10.1.0.0/16", elem_type="W"),
    ]


def test_base_porte_les_memes_agregats_que_les_detecteurs():
    context = _context(_rows())
    base = context.announcement_base()

    direct = (
        context.elements.filter(pl.col("elem_type") == "A")
        .group_by(["prefix", "origin_asn"])
        .agg(
            peers=pl.col("peer_asn").n_unique(),
            collectors=pl.col("collector").unique(),
            first_seen=pl.col("ts").min(),
            last_seen=pl.col("ts").max(),
            announcements=pl.len(),
        )
        .collect(engine="streaming")
    )

    tri = ["prefix", "origin_asn"]
    assert_frame_equal(base.sort(tri, nulls_last=True), direct.sort(tri, nulls_last=True))


def test_base_construite_une_seule_fois():
    context = _context(_rows())
    premiere = context.announcement_base()
    seconde = context.announcement_base()
    assert premiere is seconde


def test_bogon_equivaut_a_l_ancienne_voie():
    context = _context(_rows())
    elements = context.elements.filter(pl.col("elem_type") == "A")

    # Ancienne voie : agrégation locale, puis semi-joint des collecteurs sur les
    # seuls candidats.
    frame = (
        elements.group_by(["prefix", "origin_asn"])
        .agg(
            peers=pl.col("peer_asn").n_unique(),
            first_seen=pl.col("ts").min(),
            last_seen=pl.col("ts").max(),
        )
        .collect(engine="streaming")
    )
    candidats = {
        (row["prefix"], int(row["origin_asn"]) if row["origin_asn"] is not None else None)
        for row in frame.iter_rows(named=True)
        if is_bogon_prefix(row["prefix"])
        or (row["origin_asn"] is not None and is_private_asn(int(row["origin_asn"])))
    }
    collecteurs = (
        elements.with_columns(
            pl.col("origin_asn").cast(pl.Utf8).fill_null("__null__").alias("origin_key")
        )
        .group_by(["prefix", "origin_key"])
        .agg(collectors=pl.col("collector").unique())
        .collect(engine="streaming")
    )
    anciens = {
        (row["prefix"], row["origin_key"]): sorted(set(row["collectors"]))
        for row in collecteurs.iter_rows(named=True)
    }

    evenements = BogonDetector({}).detect(context)
    attendus = {
        (prefixe, str(origine) if origine is not None else "__null__"): tuple(
            anciens[(prefixe, str(origine) if origine is not None else "__null__")]
        )
        for prefixe, origine in candidats
    }
    assert {(e.prefix, tuple(e.collectors)) for e in evenements} == {
        (prefixe, collecteurs) for (prefixe, _), collecteurs in attendus.items()
    }
    assert len(evenements) == len(candidats)


def test_moas_consomme_la_base():
    rows = [
        _row(datetime(2026, 8, 24, 0, 1), peer_asn=174),
        _row(datetime(2026, 8, 24, 0, 1), peer_asn=3356),
        _row(
            datetime(2026, 8, 24, 0, 2),
            origin_asn=45090,
            peer_asn=174,
            path=(3356, 45090),
        ),
        _row(
            datetime(2026, 8, 24, 0, 2),
            origin_asn=45090,
            peer_asn=3356,
            path=(3356, 45090),
        ),
    ]
    context = _context(rows)
    evenements = MoasDetector({"min_peers_per_origin": 2}).detect(context)

    assert context._announcement_base is not None
    assert len(evenements) == 1
    assert evenements[0].evidence["incumbent_origin"] == 37100
    assert evenements[0].evidence["competing_origin"] == 45090


def test_sous_prefixe_consomme_la_base():
    roa = RpkiValidator([RoaEntry(prefix="203.0.113.0/24", asn=65000, max_len=24)])
    rows = [
        _row(
            datetime(2026, 8, 24, 0, 1),
            prefix="203.0.113.128/25",
            origin_asn=64512,
            peer_asn=peer,
            path=(3356, 64512),
        )
        for peer in (174, 3356)
    ]
    context = DetectionContext(
        start=DAY,
        end=DAY,
        elements=pl.DataFrame(rows, schema=BGP_ELEMENTS_SCHEMA, strict=False).lazy(),
        rpki=roa,
    )

    evenements = SubprefixDetector({}).detect(context)

    assert context._announcement_base is not None
    assert [(e.prefix, e.asns_involved) for e in evenements] == [
        ("203.0.113.128/25", [64512, 65000])
    ]


def test_rpki_invalide_consomme_la_base():
    roa = RpkiValidator([RoaEntry(prefix="192.0.2.0/24", asn=65000, max_len=24)])
    rows = [
        _row(
            datetime(2026, 8, 24, 0, 1),
            prefix="192.0.2.0/24",
            origin_asn=64512,
            peer_asn=peer,
            path=(3356, 64512),
        )
        for peer in (174, 3356, 6453)
    ]
    context = DetectionContext(
        start=DAY,
        end=DAY,
        elements=pl.DataFrame(rows, schema=BGP_ELEMENTS_SCHEMA, strict=False).lazy(),
        rpki=roa,
    )

    evenements = RpkiInvalidDetector({"min_peers": 3}).detect(context)

    assert context._announcement_base is not None
    assert [(e.prefix, e.asns_involved[0], e.evidence["peers"]) for e in evenements] == [
        ("192.0.2.0/24", 64512, 3)
    ]


def test_churn_garde_son_agregation_separee():
    context = _context(_rows())
    ChurnSpikeDetector({}).detect(context)
    assert context._announcement_base is None
