"""Le parseur bgpkit utilise `iter_tuple_batches` de pybgpkit-parser 0.24.

L'ancienne API (`parse_iter`) n'existe plus, et `Elem.to_dict()` créait un dict
Python par élément — coût dominant de la curation sur une journée complète.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

from abrip.etl.mrt_parser import BgpkitParser


def test_api_iter_tuple_batches(monkeypatch):
    appels: dict[str, object] = {}

    class FauxParser:
        def __init__(self, url: str):
            self.url = url

        def iter_tuple_batches(self, fields, batch_size):
            appels["fields"] = fields
            appels["batch_size"] = batch_size
            yield [
                (
                    1_700_000_000.0,
                    "A",
                    "192.0.2.1",
                    37100,
                    "197.1.0.0/24",
                    "37100 174",
                    "192.0.2.1",
                    ["64500:1"],
                    0,
                    100,
                )
            ]

    module = types.ModuleType("pybgpkit_parser")
    module.Parser = FauxParser
    monkeypatch.setitem(sys.modules, "pybgpkit_parser", module)

    assert BgpkitParser().available()
    records = list(BgpkitParser().parse(Path("updates.2026-11-20.gz"), "rrc19"))

    assert len(records) == 1
    assert appels["fields"] == list(BgpkitParser.FIELDS)
    assert appels["batch_size"] == BgpkitParser.BATCH_SIZE
    assert records[0]["prefix"] == "197.1.0.0/24"
    assert records[0]["collector"] == "rrc19"
    assert records[0]["peer_asn"] == 37100
    assert records[0]["as_path_dedup"] == [37100, 174]
    assert records[0]["communities"] == ["64500:1"]
    assert records[0]["med"] == 0
    assert records[0]["local_pref"] == 100
    assert records[0]["source_file"] == "updates.2026-11-20.gz"


def test_retrait_sans_origine(monkeypatch):
    class FauxParser:
        def __init__(self, url: str):
            self.url = url

        def iter_tuple_batches(self, fields, batch_size):
            yield [
                (
                    1_700_000_000.0,
                    "W",
                    "192.0.2.1",
                    37100,
                    "197.1.0.0/24",
                    None,
                    None,
                    None,
                    0,
                    0,
                )
            ]

    module = types.ModuleType("pybgpkit_parser")
    module.Parser = FauxParser
    monkeypatch.setitem(sys.modules, "pybgpkit_parser", module)

    records = list(BgpkitParser().parse(Path("updates.2026-11-20.gz"), "rrc19"))
    assert records[0]["elem_type"] == "W"
    assert records[0]["origin_asn"] is None
    assert records[0]["as_path"] == []
