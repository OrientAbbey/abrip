"""Préparation d'un échantillon MRT réel et borné pour le benchmark."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

RACINE = Path(__file__).resolve().parents[1]
SCRIPT = RACINE / "scripts" / "bench" / "preparer_partition_bench.py"


def _module():
    spec = importlib.util.spec_from_file_location("preparer_partition_bench", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_urls_couvrent_une_heure_de_fichiers_de_5_minutes():
    module = _module()

    urls = module._urls("2026-11-21", "rrc19", 21, 12)

    assert len(urls) == 12
    assert urls[0] == "https://data.ris.ripe.net/rrc19/2026.11/updates.20261121.2100.gz"
    assert urls[-1] == "https://data.ris.ripe.net/rrc19/2026.11/updates.20261121.2155.gz"


def test_urls_sont_bornees_par_max_files():
    module = _module()

    urls = module._urls("2026-11-21", "rrc19", 21, 3)

    assert urls == [
        "https://data.ris.ripe.net/rrc19/2026.11/updates.20261121.2100.gz",
        "https://data.ris.ripe.net/rrc19/2026.11/updates.20261121.2105.gz",
        "https://data.ris.ripe.net/rrc19/2026.11/updates.20261121.2110.gz",
    ]


@pytest.mark.parametrize(
    "options",
    [
        ["--date", "21-11-2026"],
        ["--date", "2026-02-30"],
        ["--collector", "../rrc19"],
        ["--collector", "route-views2"],
        ["--hour", "24"],
        ["--hour", "-1"],
        ["--max-files", "0"],
        ["--max-files", "13"],
        ["--repo", "pas-un-repo"],
    ],
)
def test_entrees_invalides_refusees_sans_reseau(options):
    commande = [
        sys.executable,
        str(SCRIPT),
        "--date",
        "2026-11-21",
        "--collector",
        "rrc19",
        "--hour",
        "21",
        "--max-files",
        "12",
        "--repo",
        "compte/dataset",
        "--destination",
        "destination",
    ]
    for i in range(0, len(options), 2):
        option, valeur = options[i : i + 2]
        commande[commande.index(option) + 1] = valeur

    resultat = subprocess.run(commande, capture_output=True, text=True, check=False, timeout=60)

    assert resultat.returncode != 0


def test_upload_utilise_l_api_huggingface_compatible(monkeypatch, tmp_path):
    module = _module()
    appels: list[tuple[str, str]] = []

    class ApiStricte:
        def __init__(self, token=None):
            self.token = token

        def upload_file(self, path_or_fileobj, *, path_in_repo, repo_id, repo_type):
            assert repo_type == "dataset"
            appels.append((str(path_or_fileobj), path_in_repo))

    class ParserFactice:
        def iter_tuple_batches(self, fields, batch_size):
            yield [
                [
                    1700000000,
                    "A",
                    "192.0.2.1",
                    64500,
                    "10.0.0.0/24",
                    "64500 64501",
                    "192.0.2.2",
                    [],
                    None,
                    None,
                ]
            ]

    monkeypatch.setitem(sys.modules, "huggingface_hub", SimpleNamespace(HfApi=ApiStricte))
    monkeypatch.setitem(
        sys.modules, "pybgpkit_parser", SimpleNamespace(Parser=lambda url: ParserFactice())
    )
    monkeypatch.setattr(module, "_telecharger", lambda urls, dossier: [tmp_path / "faux.gz"])
    monkeypatch.setenv("HF_TOKEN", "jeton_de_test")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "preparer_partition_bench.py",
            "--date",
            "2026-11-21",
            "--collector",
            "rrc19",
            "--hour",
            "21",
            "--repo",
            "compte/dataset",
            "--destination",
            str(tmp_path / "sortie"),
        ],
    )

    module.main()

    assert len(appels) == 1
    assert Path(appels[0][0]).exists()
    assert appels[0][1] == "curated/bgp_elements/date=2026-11-21/collector=rrc19/part-00000.parquet"
