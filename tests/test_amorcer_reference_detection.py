from __future__ import annotations

import importlib.util
from datetime import datetime
from pathlib import Path
from types import ModuleType

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

RACINE = Path(__file__).resolve().parents[1]
JOUR = "2026-11-20"


@pytest.fixture(scope="module")
def module() -> ModuleType:
    path = RACINE / "scripts" / "deploy" / "amorcer_reference_detection.py"
    spec = importlib.util.spec_from_file_location("amorcer_reference_detection", path)
    assert spec and spec.loader
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


def _ecrire_events(path: Path, evenements: list[tuple[str, datetime]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    table = pa.table(
        {
            "event_id": pa.array([identifiant for identifiant, _ in evenements], pa.string()),
            "first_seen": pa.array([quand for _, quand in evenements], pa.timestamp("us")),
            "detector": pa.array(["moas"] * len(evenements), pa.string()),
        }
    )
    pq.write_table(table, path)


def _lire_first_seen(path: Path) -> list[datetime]:
    return pq.read_table(path).column("first_seen").to_pylist()


def test_amorce_retire_la_journee_et_vide_les_incidents(tmp_path, module):
    reference = tmp_path / "reference"
    destination = tmp_path / "data"
    _ecrire_events(
        reference / "analytics" / "events" / "part-00000.parquet",
        [
            ("veille", datetime(2026, 11, 19, 23, 59)),
            ("jour", datetime(2026, 11, 20, 12, 0)),
            ("lendemain", datetime(2026, 11, 21, 0, 0)),
        ],
    )
    _ecrire_events(
        destination / "analytics" / "events" / "part-00000.parquet",
        [("stale", datetime(2026, 10, 1, 0, 0))],
    )
    incident = destination / "analytics" / "incidents" / "incidents-abc-00000.parquet"
    incident.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table({"incident_id": ["x"]}), incident)

    mesures = module.amorcer(reference, destination, JOUR)

    assert mesures["reference_rows"] == 3
    assert mesures["excluded_day_rows"] == 1
    assert mesures["seeded_rows"] == 2
    fichiers = sorted((destination / "analytics" / "events").glob("*.parquet"))
    assert [path.name for path in fichiers] == ["part-00000.parquet"]
    assert _lire_first_seen(fichiers[0]) == [
        datetime(2026, 11, 19, 23, 59),
        datetime(2026, 11, 21, 0, 0),
    ]
    assert list((destination / "analytics" / "incidents").glob("*.parquet")) == []


def test_amorce_ignore_les_fichiers_non_parquet(tmp_path, module):
    reference = tmp_path / "reference"
    events = reference / "analytics" / "events"
    events.mkdir(parents=True)
    (events / "notes.txt").write_text("ignoré", encoding="utf-8")
    _ecrire_events(events / "part-00000.parquet", [("jour", datetime(2026, 11, 20, 8, 0))])

    mesures = module.amorcer(reference, tmp_path / "data", JOUR)

    assert mesures["reference_files"] == 1
    assert mesures["seeded_rows"] == 0


def test_amorce_refuse_une_reference_vide(tmp_path, module):
    (tmp_path / "reference" / "analytics" / "events").mkdir(parents=True)

    with pytest.raises(FileNotFoundError, match="aucun événement"):
        module.amorcer(tmp_path / "reference", tmp_path / "data", JOUR)


def test_amorce_refuse_une_date_invalide(tmp_path, module):
    with pytest.raises(ValueError, match="date invalide"):
        module.amorcer(tmp_path / "reference", tmp_path / "data", "20-11-2026")


def test_amorce_refuse_une_table_sans_first_seen(tmp_path, module):
    events = tmp_path / "reference" / "analytics" / "events"
    events.mkdir(parents=True)
    pq.write_table(pa.table({"event_id": ["x"]}), events / "part-00000.parquet")

    with pytest.raises(ValueError, match="first_seen"):
        module.amorcer(tmp_path / "reference", tmp_path / "data", JOUR)


def test_amorce_conserve_le_schema(tmp_path, module):
    reference = tmp_path / "reference"
    _ecrire_events(
        reference / "analytics" / "events" / "part-00000.parquet",
        [("jour", datetime(2026, 11, 20, 8, 0))],
    )

    module.amorcer(reference, tmp_path / "data", JOUR)

    seed = tmp_path / "data" / "analytics" / "events" / "part-00000.parquet"
    assert pq.read_table(seed).schema.names == ["event_id", "first_seen", "detector"]
