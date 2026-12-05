from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from typing import Any

import polars as pl
import pytest

from abrip.etl import curate as curate_module
from abrip.etl.curate import _curate_rib, _publier_partition, _write_rib


class _Catalog:
    def __init__(self) -> None:
        self.partitions: list[tuple[str, str, int]] = []

    def register_partition(
        self, table_name: str, path: str, rows: int, size_bytes: int, run_id: str
    ) -> None:
        self.partitions.append((table_name, path, rows))


def _settings(tmp_path) -> SimpleNamespace:
    return SimpleNamespace(
        curated_dir=tmp_path / "curated",
        etl=SimpleNamespace(batch_rows=50, compression="zstd"),
    )


_DAY = date(2026, 8, 24)
_RIB_FILE = "dump.mrt"
_UPDATES_FILE = "updates.mrt"


def _element(
    *,
    source_file: str,
    elem_type: str = "A",
    ts: datetime | None = datetime(2026, 8, 24, 1, 0),
    prefix: str = "10.0.0.0/24",
    origin_asn: int = 64500,
    peer_asn: int = 174,
    path: tuple[int, ...] = (3356, 64500),
) -> dict[str, Any]:
    return {
        "ts": ts,
        "collector": "rrc00",
        "peer_asn": peer_asn,
        "elem_type": elem_type,
        "prefix": prefix,
        "prefix_ip_version": 6 if ":" in prefix else 4,
        "prefix_len": int(prefix.split("/")[1]),
        "origin_asn": origin_asn,
        "as_path_dedup": list(path),
        "as_path_len": len(path),
        "source_file": source_file,
    }


def _raw_rib_file(settings: SimpleNamespace) -> None:
    for type_dir, name in (("rib", _RIB_FILE), ("updates", _UPDATES_FILE)):
        target = settings.raw_dir / "rrc00" / type_dir / f"date={_DAY.isoformat()}"
        target.mkdir(parents=True, exist_ok=True)
        (target / name).write_bytes(b"")


def _stub_parser(records: list[dict[str, Any]]) -> Any:
    class _Parser:
        def parse(self, path: Any, collector: str) -> Any:
            yield from records

    return _Parser()


def _settings_rib(tmp_path: Any, *, drop_ipv6: bool) -> SimpleNamespace:
    return SimpleNamespace(
        curated_dir=tmp_path / "curated",
        raw_dir=tmp_path / "raw",
        collectors=[],
        etl=SimpleNamespace(
            batch_rows=50,
            compression="zstd",
            drop_ipv6=drop_ipv6,
            parser="mrt",
        ),
    )


def _write_elements(settings: SimpleNamespace, rows: list[dict[str, Any]]) -> None:
    target = settings.curated_dir / "bgp_elements" / f"date={_DAY.isoformat()}" / "collector=rrc00"
    target.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows).write_parquet(target / "part-00000.parquet")


def _tri(frame: pl.DataFrame) -> pl.DataFrame:
    return frame.sort(["prefix", "snapshot_ts", "peer_asn"], nulls_last=True)


def test_write_rib_projette_les_elements_sans_reparser(tmp_path, monkeypatch):
    settings = _settings_rib(tmp_path, drop_ipv6=False)
    _raw_rib_file(settings)
    v4 = _element(source_file=_RIB_FILE)
    retrait = _element(source_file=_RIB_FILE, elem_type="R", ts=None, prefix="10.0.1.0/24")
    v6 = _element(
        source_file=_RIB_FILE,
        ts=datetime(2026, 8, 24, 2, 0),
        prefix="2001:db8::/32",
    )
    updates = _element(source_file=_UPDATES_FILE, prefix="10.0.2.0/24")
    _write_elements(settings, [v4, retrait, v6, updates])

    # Le parseur historique ne doit pas être appelé sur ce chemin.
    monkeypatch.setattr(curate_module, "_parser_for", lambda *_: pytest.fail("second parsing MRT"))

    write = _write_rib(settings, _DAY, "rrc00", synthetic=False)

    assert write is not None
    frame = pl.read_parquet(write.path / "*.parquet")
    attendu = pl.DataFrame(
        [
            {"snapshot_ts": v4["ts"], "prefix": v4["prefix"], "peer_asn": v4["peer_asn"]},
            {
                "snapshot_ts": datetime(2026, 8, 24),
                "prefix": retrait["prefix"],
                "peer_asn": retrait["peer_asn"],
            },
            {"snapshot_ts": v6["ts"], "prefix": v6["prefix"], "peer_asn": v6["peer_asn"]},
        ]
    )
    assert (
        frame.select(["snapshot_ts", "prefix", "peer_asn"])
        .sort(["prefix", "snapshot_ts"])
        .to_dicts()
        == attendu.sort(["prefix", "snapshot_ts"]).to_dicts()
    )
    # Aucune ligne des updates, et le schéma RIB est respecté.
    assert set(frame.columns) == {
        "snapshot_ts",
        "collector",
        "peer_asn",
        "prefix",
        "prefix_ip_version",
        "prefix_len",
        "origin_asn",
        "as_path_dedup",
        "as_path_len",
    }
    assert frame.height == 3

    # Rejeu : même contenu, aucun doublon.
    again = _write_rib(settings, _DAY, "rrc00", synthetic=False)
    assert again is not None
    assert _tri(pl.read_parquet(again.path / "*.parquet")).equals(_tri(frame))


def test_write_rib_repli_sur_le_parsing_si_ipv6_ecartes(tmp_path, monkeypatch):
    settings = _settings_rib(tmp_path, drop_ipv6=True)
    _raw_rib_file(settings)
    v4 = _element(source_file=_RIB_FILE)
    _write_elements(settings, [v4])
    records = [
        {**v4, "elem_type": "A"},
        {**v4, "elem_type": "W"},
    ]
    monkeypatch.setattr(curate_module, "_parser_for", lambda *_: _stub_parser(records))

    write = _write_rib(settings, _DAY, "rrc00", synthetic=False)

    assert write is not None
    frame = pl.read_parquet(write.path / "*.parquet")
    assert frame.height == 1
    assert frame["prefix"].to_list() == [v4["prefix"]]


def test_projection_egale_le_parsing_historique(tmp_path, monkeypatch):
    # Le fichier RIB ne contient que des enregistrements RIB ; les updates sont
    # dans un autre fichier et ne doivent jamais alimenter les instantanés.
    rib_records = [
        {**_element(source_file=_RIB_FILE), "elem_type": "A"},
        {
            **_element(source_file=_RIB_FILE, elem_type="R", ts=None, prefix="10.0.1.0/24"),
        },
        {
            **_element(
                source_file=_RIB_FILE,
                ts=datetime(2026, 8, 24, 2, 0),
                prefix="2001:db8::/32",
            ),
        },
        {**_element(source_file=_RIB_FILE), "elem_type": "W"},
    ]
    element_rows = [*rib_records, _element(source_file=_UPDATES_FILE, prefix="10.0.2.0/24")]

    # Voie O4 : projection des éléments déjà écrits.
    projection = _settings_rib(tmp_path / "projection", drop_ipv6=False)
    _raw_rib_file(projection)
    _write_elements(projection, element_rows)
    monkeypatch.setattr(curate_module, "_parser_for", lambda *_: pytest.fail("second parsing MRT"))
    ecrit = _write_rib(projection, _DAY, "rrc00", synthetic=False)
    assert ecrit is not None
    par_projection = _tri(pl.read_parquet(ecrit.path / "*.parquet"))

    # Voie historique : second parcours MRT (forcé par drop_ipv6).
    historique = _settings_rib(tmp_path / "historique", drop_ipv6=True)
    _raw_rib_file(historique)
    _write_elements(historique, [])
    monkeypatch.setattr(curate_module, "_parser_for", lambda *_: _stub_parser(rib_records))
    ecrit = _write_rib(historique, _DAY, "rrc00", synthetic=False)
    assert ecrit is not None
    par_parsing = _tri(pl.read_parquet(ecrit.path / "*.parquet"))

    assert par_projection.height == 3
    assert par_projection.equals(par_parsing)


def test_mesure_ab_rejoue_l_historique_et_compare(tmp_path, monkeypatch, caplog):
    settings = _settings_rib(tmp_path, drop_ipv6=False)
    _raw_rib_file(settings)
    records = [{**_element(source_file=_RIB_FILE), "elem_type": "A"}]
    _write_elements(settings, records)
    appels: list[Any] = []

    class _Temoin:
        def parse(self, path: Any, collector: str) -> Any:
            appels.append(path)
            yield from records

    # Le chemin O4 n'appelle pas le parseur ; seule la mesure doit le réveiller.
    monkeypatch.setattr(curate_module, "_parser_for", lambda *_: _Temoin())
    monkeypatch.setenv("ABRIP_RIB_MEASURE_LEGACY", "true")

    with caplog.at_level("INFO"):
        write = _write_rib(settings, _DAY, "rrc00", synthetic=False)

    assert write is not None
    assert appels, "le second parcours MRT aurait dû être rejoué pour la mesure"
    mesures = [r for r in caplog.records if getattr(r, "event", None) == "rib_measurement"]
    assert mesures and mesures[0].identical is True


def test_publier_partition_conserve_l_ancienne_en_cas_d_echec(tmp_path):
    target = tmp_path / "part"
    target.mkdir()
    (target / "garde.txt").write_text("ancienne", encoding="utf-8")
    tmp = tmp_path / "absent"

    with pytest.raises(OSError):
        _publier_partition(tmp, target)

    assert (target / "garde.txt").read_text(encoding="utf-8") == "ancienne"


def test_curate_rib_ecrit_par_lots_et_remplace_la_partition(tmp_path):
    settings = _settings(tmp_path)
    catalog = _Catalog()

    rows = _curate_rib(settings, catalog, date(2026, 8, 24), "rrc00", "run-1", synthetic=True)
    target = settings.curated_dir / "rib_snapshots" / "date=2026-08-24" / "collector=rrc00"

    assert rows > 50
    fragments = sorted(target.glob("*.parquet"))
    assert len(fragments) > 1  # plusieurs lots, pas un DataFrame complet
    assert pl.read_parquet(fragments).height == rows
    assert catalog.partitions[-1][0] == "rib_snapshots"

    again = _curate_rib(settings, catalog, date(2026, 8, 24), "rrc00", "run-2", synthetic=True)
    assert again == rows
    assert sorted(target.glob("*.parquet")) == fragments  # remplacement, pas ajout
    assert pl.read_parquet(fragments).height == rows
