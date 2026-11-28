"""Validation des entrées du workflow de benchmark avant téléchargement."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

RACINE = Path(__file__).resolve().parents[1]
SCRIPT = RACINE / "scripts" / "bench" / "valider_benchmark.py"


def _module():
    spec = importlib.util.spec_from_file_location("valider_benchmark", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _commande(**valeurs):
    defauts = {
        "--day": "2026-11-21",
        "--collector": "rrc19",
        "--threads": "4",
        "--memory-limit": "4GB",
        "--max-temp-size": "3GiB",
        "--max-input-gib": "2",
        "--query-samples": "20",
        "--query-repeats": "3",
    }
    defauts.update(valeurs)
    commande = [sys.executable, str(SCRIPT)]
    for option, valeur in defauts.items():
        commande += [option, valeur]
    return commande


def _executer(**valeurs):
    return subprocess.run(
        _commande(**valeurs), capture_output=True, text=True, check=False, timeout=60
    )


def test_entrees_valides_acceptees():
    resultat = _executer()

    assert resultat.returncode == 0, resultat.stderr
    assert "2026-11-21 / rrc19" in resultat.stdout


@pytest.mark.parametrize(
    "valeurs",
    [
        {"--day": "2026-02-30"},
        {"--day": "21-11-2026"},
        {"--day": "2026-1-1"},
        {"--collector": ".."},
        {"--collector": "rrc19/../../secret"},
        {"--threads": "0"},
        {"--threads": "9"},
        {"--query-samples": "0"},
        {"--query-samples": "101"},
        {"--query-repeats": "0"},
        {"--query-repeats": "11"},
        {"--max-input-gib": "0"},
        {"--max-input-gib": "3"},
        {"--memory-limit": "256MiB"},
        {"--memory-limit": "9GiB"},
        {"--memory-limit": "4 Go"},
        {"--max-temp-size": "0GiB"},
        {"--max-temp-size": "4GiB"},
        {"--max-temp-size": "3G"},
    ],
)
def test_entrees_invalides_refusees(valeurs):
    resultat = _executer(**valeurs)

    assert resultat.returncode != 0
    assert resultat.stdout == ""


def test_tailles_acceptees_dans_les_unites_du_workflow():
    module = _module()

    assert module._valider_taille("spill", "3GiB", 3 * 1024**3) == 3 * 1024**3
    assert module._valider_taille("spill", "3221225472B", 3 * 1024**3) == 3221225472
    assert module._valider_taille("memoire", "4gb", 8 * 1024**3) == 4_000_000_000
