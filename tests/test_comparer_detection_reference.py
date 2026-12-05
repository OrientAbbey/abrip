from __future__ import annotations

import importlib.util
import json
import shutil
from pathlib import Path
from types import ModuleType

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

RACINE = Path(__file__).resolve().parents[1]

JOUR = "2026-11-20"
TABLES = ("analytics/events", "analytics/incidents")


@pytest.fixture(scope="module")
def module() -> ModuleType:
    path = RACINE / "scripts" / "deploy" / "comparer_detection_reference.py"
    spec = importlib.util.spec_from_file_location("comparer_detection_reference", path)
    assert spec and spec.loader
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


def _table(root: Path, table: str) -> Path:
    path = root / table
    path.mkdir(parents=True, exist_ok=True)
    return path


def _manifest(path: Path, day: str = JOUR) -> Path:
    manifest = path / "reference-manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "date": day,
                "repo_id": "OrientAbbey/abrip-data",
                "revision": "a" * 40,
            }
        ),
        encoding="utf-8",
    )
    return manifest


def _compare(module: ModuleType, baseline: Path, candidate: Path, **kwargs):
    return module.compare(
        baseline,
        candidate,
        day=JOUR,
        manifest_path=_manifest(baseline.parent),
        temp_directory=baseline.parent / "duckdb-temp",
        **kwargs,
    )


def test_comparaison_reconnait_les_tables_vides(tmp_path, module):
    baseline = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    baseline.mkdir()
    candidate.mkdir()

    report = _compare(module, baseline, candidate)

    assert report["result"] == "identical"
    assert set(report["tables"]) == set(TABLES)
    assert all(table["matches"] for table in report["tables"].values())


def test_comparaison_binaire_identique_est_exacte(tmp_path, module):
    baseline = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    source = _table(baseline, "analytics/events") / "part-00000.parquet"
    pq.write_table(pa.table({"event_id": ["e1", "e2"], "score": [0.1, None]}), source)
    shutil.copyfile(source, _table(candidate, "analytics/events") / source.name)

    report = _compare(module, baseline, candidate)

    assert report["tables"]["analytics/events"]["method"] == "sha256_identical"
    assert report["tables"]["analytics/events"]["matches"] is True


def test_comparaison_semantique_garde_les_doublons_et_nulls(tmp_path, module):
    baseline = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    gauche = _table(baseline, "analytics/incidents") / "incidents-a-000.parquet"
    droite = _table(candidate, "analytics/incidents") / "incidents-b-000.parquet"
    pq.write_table(
        pa.table(
            {
                "incident_id": ["i1", "i1", "i2", None],
                "score": [1.0, 1.0, None, 2.0],
            }
        ),
        gauche,
    )
    pq.write_table(
        pa.table(
            {
                "incident_id": [None, "i2", "i1", "i1"],
                "score": [2.0, None, 1.0, 1.0],
            }
        ),
        droite,
    )

    report = _compare(module, baseline, candidate, bucket_target_rows=1)

    table = report["tables"]["analytics/incidents"]
    assert table["matches"] is True
    assert table["method"] == "bucketed_except_all"
    assert table["baseline_only_rows"] == 0
    assert table["candidate_only_rows"] == 0
    assert table["bucket_count"] > 1


def test_comparaison_detecte_une_ligne_manquante(tmp_path, module):
    baseline = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    pq.write_table(
        pa.table({"event_id": ["e1", "e2"]}),
        _table(baseline, "analytics/events") / "part-00000.parquet",
    )
    pq.write_table(
        pa.table({"event_id": ["e1"]}),
        _table(candidate, "analytics/events") / "part-00000.parquet",
    )

    report = _compare(module, baseline, candidate)

    table = report["tables"]["analytics/events"]
    assert report["result"] == "different"
    assert table["baseline_only_rows"] == 1
    assert table["candidate_only_rows"] == 0


def test_comparaison_detecte_une_ligne_en_trop(tmp_path, module):
    baseline = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    pq.write_table(
        pa.table({"incident_id": ["i1"]}),
        _table(baseline, "analytics/incidents") / "incidents-a.parquet",
    )
    pq.write_table(
        pa.table({"incident_id": ["i1", "i2"]}),
        _table(candidate, "analytics/incidents") / "incidents-b.parquet",
    )

    report = _compare(module, baseline, candidate)

    table = report["tables"]["analytics/incidents"]
    assert report["result"] == "different"
    assert table["baseline_only_rows"] == 0
    assert table["candidate_only_rows"] == 1


def test_comparaison_detecte_un_champ_modifie(tmp_path, module):
    baseline = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    pq.write_table(
        pa.table({"event_id": ["e1"], "score": [0.5]}),
        _table(baseline, "analytics/events") / "part-00000.parquet",
    )
    pq.write_table(
        pa.table({"event_id": ["e1"], "score": [0.6]}),
        _table(candidate, "analytics/events") / "part-00000.parquet",
    )

    report = _compare(module, baseline, candidate)

    table = report["tables"]["analytics/events"]
    assert report["result"] == "different"
    assert table["baseline_only_rows"] == 1
    assert table["candidate_only_rows"] == 1


def test_comparaison_ignore_le_run_id_des_evenements(tmp_path, module):
    baseline = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    pq.write_table(
        pa.table({"event_id": ["e1"], "score": [0.5], "run_id": ["run-a"]}),
        _table(baseline, "analytics/events") / "part-00000.parquet",
    )
    pq.write_table(
        pa.table({"event_id": ["e1"], "score": [0.5], "run_id": ["run-b"]}),
        _table(candidate, "analytics/events") / "part-00000.parquet",
    )

    report = _compare(module, baseline, candidate)

    table = report["tables"]["analytics/events"]
    assert report["result"] == "identical"
    assert table["ignored_columns"] == ["run_id"]
    assert table["method"] == "bucketed_except_all"


def test_comparaison_detecte_un_champ_modifie_malgre_run_id_ignore(tmp_path, module):
    baseline = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    pq.write_table(
        pa.table({"event_id": ["e1"], "score": [0.5], "run_id": ["run-a"]}),
        _table(baseline, "analytics/events") / "part-00000.parquet",
    )
    pq.write_table(
        pa.table({"event_id": ["e1"], "score": [0.6], "run_id": ["run-b"]}),
        _table(candidate, "analytics/events") / "part-00000.parquet",
    )

    report = _compare(module, baseline, candidate)

    table = report["tables"]["analytics/events"]
    assert report["result"] == "different"
    assert table["baseline_only_rows"] == 1
    assert table["candidate_only_rows"] == 1


def test_comparaison_ne_met_pas_run_id_hors_jeu_pour_les_incidents(tmp_path, module):
    baseline = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    pq.write_table(
        pa.table({"incident_id": ["i1"], "run_id": ["run-a"]}),
        _table(baseline, "analytics/incidents") / "incidents-a.parquet",
    )
    pq.write_table(
        pa.table({"incident_id": ["i1"], "run_id": ["run-b"]}),
        _table(candidate, "analytics/incidents") / "incidents-b.parquet",
    )

    report = _compare(module, baseline, candidate)

    table = report["tables"]["analytics/incidents"]
    assert report["result"] == "different"
    assert table["ignored_columns"] == []


def test_comparaison_refuse_un_manifeste_d_une_autre_journee(tmp_path, module):
    baseline = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    baseline.mkdir()
    candidate.mkdir()
    manifest = _manifest(tmp_path, day="2026-11-21")

    with pytest.raises(ValueError, match="manifeste"):
        module.compare(
            baseline,
            candidate,
            day=JOUR,
            manifest_path=manifest,
            temp_directory=tmp_path / "duckdb-temp",
        )
