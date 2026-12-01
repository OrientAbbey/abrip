"""Instrumentation des phases lourdes du workflow cloud."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

RACINE = Path(__file__).resolve().parents[1]
SCRIPT = RACINE / "scripts" / "deploy" / "monitorer_ressources.py"


def _module():
    spec = importlib.util.spec_from_file_location("monitorer_ressources", SCRIPT)
    assert spec and spec.loader
    charge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(charge)
    return charge


def test_lit_cgroup_v2(tmp_path):
    module = _module()
    (tmp_path / "memory.current").write_text("2048\n", encoding="ascii")
    (tmp_path / "memory.peak").write_text("4096\n", encoding="ascii")
    (tmp_path / "memory.max").write_text("max\n", encoding="ascii")
    (tmp_path / "memory.events").write_text("oom 1\nhigh 2\n", encoding="ascii")

    mesures = module.lire_cgroup(tmp_path)

    assert mesures["memory_current_bytes"] == 2048
    assert mesures["memory_peak_bytes"] == 4096
    assert mesures["memory_limit_bytes"] is None
    assert mesures["memory_events"] == {"oom": 1, "high": 2}


def test_lit_cgroup_v1_en_repli(tmp_path):
    module = _module()
    v2 = tmp_path / "v2"
    v1 = tmp_path / "v1"
    v1.mkdir()
    (v1 / "memory.usage_in_bytes").write_text("1024\n", encoding="ascii")
    (v1 / "memory.max_usage_in_bytes").write_text("2048\n", encoding="ascii")
    (v1 / "memory.limit_in_bytes").write_text("4096\n", encoding="ascii")
    (v1 / "memory.failcnt").write_text("3\n", encoding="ascii")

    mesures = module.lire_cgroup(v2, v1)

    assert mesures["memory_current_bytes"] == 1024
    assert mesures["memory_peak_bytes"] == 2048
    assert mesures["memory_limit_bytes"] == 4096
    assert mesures["memory_events"] == {"failcnt": 3}


def test_lit_cgroup_dans_le_sous_groupe_du_processus(tmp_path):
    module = _module()
    racine = tmp_path / "cgroup"
    sous_groupe = racine / "actions.slice" / "job.scope"
    sous_groupe.mkdir(parents=True)
    (sous_groupe / "memory.current").write_text("8192\n", encoding="ascii")
    (sous_groupe / "memory.peak").write_text("16384\n", encoding="ascii")
    (sous_groupe / "memory.max").write_text("32768\n", encoding="ascii")
    (sous_groupe / "memory.events").write_text("oom 0\nhigh 1\n", encoding="ascii")
    cgroup_proc = tmp_path / "proc-cgroup"
    cgroup_proc.write_text("0::/actions.slice/job.scope\n", encoding="ascii")

    mesures = module.lire_cgroup(racine, tmp_path / "v1", cgroup_proc)

    assert mesures["memory_current_bytes"] == 8192
    assert mesures["memory_peak_bytes"] == 16384
    assert mesures["memory_limit_bytes"] == 32768
    assert mesures["memory_events"] == {"oom": 0, "high": 1}


def test_lit_memoire_hote(tmp_path):
    module = _module()
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 8192 kB\nMemAvailable: 2048 kB\n", encoding="ascii")

    mesures = module.lire_memoire_hote(meminfo)

    assert mesures == {"total_bytes": 8192 * 1024, "available_bytes": 2048 * 1024}


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="nécessite /proc")
def test_lit_rss_de_l_arbre_courant():
    module = _module()

    mesures = module.lire_rss_arbre(os.getpid())

    assert mesures is not None
    assert mesures["process_count"] >= 1
    assert mesures["rss_bytes"] > 0


def test_main_journalise_le_debut_et_la_fin(capsys):
    module = _module()

    code = module.main(
        [
            "--phase",
            "test",
            "--interval",
            "1",
            "--",
            sys.executable,
            "-c",
            "print('ok')",
        ]
    )

    assert code == 0
    evenements = [
        json.loads(ligne) for ligne in capsys.readouterr().out.splitlines() if ligne.startswith("{")
    ]
    assert [evenement["event"] for evenement in evenements] == [
        "command_started",
        "command_finished",
    ]
    assert evenements[-1]["phase"] == "test"
    assert evenements[-1]["exit_code"] == 0


def test_main_refuse_un_intervalle_invalide(capsys):
    module = _module()

    with pytest.raises(SystemExit) as erreur:
        module.main(["--phase", "test", "--interval", "0", "--", sys.executable, "-c", "pass"])

    assert erreur.value.code == 2
    assert "--interval" in capsys.readouterr().err
