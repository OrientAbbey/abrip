"""Fichiers de déploiement cloud : manifeste, fenêtres et YAML valide."""

from __future__ import annotations

import importlib.util
import sys
import types
from datetime import date
from pathlib import Path

import pytest
import yaml

RACINE = Path(__file__).resolve().parents[1]
SCRIPT = RACINE / "scripts" / "deploy" / "run_pipeline.py"


@pytest.fixture(scope="module")
def module():
    if str(RACINE) not in sys.path:
        sys.path.insert(0, str(RACINE))
    spec = importlib.util.spec_from_file_location("run_pipeline", SCRIPT)
    assert spec and spec.loader
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


def test_jours_inclusifs(module):
    assert list(module.jours(date(2026, 11, 20), date(2026, 11, 22))) == [
        date(2026, 11, 20),
        date(2026, 11, 21),
        date(2026, 11, 22),
    ]


def test_manifest_cache_les_tables_sans_le_brut(module, tmp_path):
    for relative in (
        "curated/bgp_elements/date=2026-11-20/part-00000.parquet",
        "analytics/metric_churn_prefix/date=2026-11-20/part-00000.parquet",
        "reference/ref_asn/part-00000.parquet",
        "raw/updates/date=2026-11-20/mrt.gz",
    ):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")

    tables = module.ecrire_manifest(tmp_path)

    assert set(tables) == {"bgp_elements", "metric_churn_prefix", "ref_asn"}
    assert tables["bgp_elements"] == ["curated/bgp_elements/date=2026-11-20/part-00000.parquet"]
    manifeste = (tmp_path / "manifest.json").read_text(encoding="utf-8")
    assert "raw/updates" not in manifeste


def test_carte_dataset_attribue_les_sources(module, tmp_path):
    module.ecrire_carte_dataset(tmp_path)
    carte = (tmp_path / "README.md").read_text(encoding="utf-8")
    assert carte.startswith("---\nlicense: other")
    assert "RouteViews" in carte and "CC BY 4.0" in carte
    assert "RIPE NCC RIS" in carte and "CAIDA" in carte
    assert "Acceptable Use Agreement" in carte


@pytest.mark.parametrize(
    "fichier",
    [
        ".github/workflows/pipeline.yml",
        ".github/workflows/benchmark-sort.yml",
        ".github/workflows/keep-awake.yml",
        "render.yaml",
        "configs/allowlist.yaml",
        "configs/detection.yaml",
    ],
)
def test_yaml_valide(fichier):
    contenu = yaml.safe_load((RACINE / fichier).read_text(encoding="utf-8"))
    assert isinstance(contenu, dict) and contenu


def test_start_script_execute_l_api():
    contenu = (RACINE / "scripts" / "deploy" / "start.sh").read_text(encoding="utf-8")
    assert contenu.startswith("#!/bin/sh")
    assert "abrip api serve --host 0.0.0.0" in contenu


def test_workflow_installe_le_parseur_et_ingere_les_rib():
    workflow = (RACINE / ".github" / "workflows" / "pipeline.yml").read_text(encoding="utf-8")
    script = SCRIPT.read_text(encoding="utf-8")
    assert "uv sync --locked --extra bgpkit" in workflow
    assert '"rib"' in script
    assert "rib_snapshots" in script


def test_pipeline_par_jour_et_collecteur():
    pipeline = (RACINE / ".github" / "workflows" / "pipeline.yml").read_text(encoding="utf-8")
    parsers = (RACINE / ".github" / "workflows" / "parsers.yml").read_text(encoding="utf-8")
    valeur = yaml.safe_load(pipeline)

    # Un runner par (jour, collecteur) pour la curation, un par jour pour l'agrégation.
    assert "curer_collecteur:" in pipeline
    assert "aggreger:" in pipeline
    assert "collector: ${{ fromJson(needs.dates.outputs.collectors) }}" in pipeline
    assert "day: ${{ fromJson(needs.dates.outputs.days) }}" in pipeline
    assert "max-parallel: 5" in pipeline
    assert "max-parallel: 7" in pipeline
    assert "--no-manifest" in pipeline
    assert "finalize_dataset.py" in pipeline
    assert valeur["jobs"]["finalize"]["needs"] == "aggreger"
    assert valeur["jobs"]["aggreger"]["needs"] == ["dates", "curer_collecteur"]
    assert 'ABRIP_ETL__SORT_PARTITIONS: "true"' in pipeline
    assert "ABRIP_ETL__SORT_ENGINE: polars" in pipeline
    assert 'POLARS_OOC_MEMORY_BUDGET_MB: "1024"' in pipeline
    assert 'ABRIP_ETL__COLLECTOR_WORKERS: "1"' in pipeline
    # L'agrégation doit elle aussi borner Polars : sans budget, 12,5 Go de pic
    # RAM mesurés sur une journée suffisent à l'OOM killer avec 5 collecteurs.
    assert valeur["jobs"]["aggreger"]["env"]["POLARS_OOC_MEMORY_BUDGET_MB"] == "1024"
    assert valeur["jobs"]["aggreger"]["env"]["POLARS_MAX_THREADS"] == "4"
    # La VM est morte avant l'OOM killer applicatif (run 46629427950) : Polars
    # doit s'arrêter lui-même pour que l'étape puisse publier ses logs.
    assert valeur["jobs"]["aggreger"]["env"]["POLARS_OOMKILL_THRESHOLD_FRACTION"] == "0.6"
    assert valeur["jobs"]["aggreger"]["env"]["POLARS_OOC_LOG_METRICS"] == "1"
    assert "timeout-minutes: ${{ fromJSON(inputs.timeout_minutes || 360) }}" in pipeline
    assert "0/3 Vérifier la place disque" in pipeline
    assert "2,5/3 Vérifier la place disque après curation" in pipeline
    assert "--all-extras" in parsers
    assert "ABRIP_TEST_MRT_PATH" in parsers


def test_reference_curation_est_opt_in_temporaire_et_sans_publication():
    pipeline = (RACINE / ".github" / "workflows" / "pipeline.yml").read_text(encoding="utf-8")
    valeur = yaml.safe_load(pipeline)
    workflow_dispatch = valeur.get("on", valeur.get(True))["workflow_dispatch"]
    inputs = workflow_dispatch["inputs"]
    saisie = inputs["preserve_curation_reference"]
    comparaison_saisie = inputs["compare_curation_reference"]
    collecteur = valeur["jobs"]["curer_collecteur"]
    validation = next(
        step for step in collecteur["steps"] if step.get("name") == "Valider les phases demandées"
    )
    sauvegarde = next(
        step
        for step in collecteur["steps"]
        if step.get("name") == "Conserver les partitions curées de référence"
    )
    telechargement = next(
        step
        for step in collecteur["steps"]
        if step.get("name") == "Télécharger et figer la référence curée HF"
    )
    comparaison = next(
        step
        for step in collecteur["steps"]
        if step.get("name") == "Comparer exactement les partitions curées"
    )
    rapport = next(
        step
        for step in collecteur["steps"]
        if step.get("name") == "Conserver le rapport de comparaison"
    )

    assert saisie["type"] == "boolean" and saisie["default"] is False
    assert comparaison_saisie["type"] == "boolean" and comparaison_saisie["default"] is False
    assert "PRESERVE_CURATION_REFERENCE" in collecteur["env"]
    assert "COMPARE_CURATION_REFERENCE" in collecteur["env"]
    assert "La conservation de référence exige la phase curate." in validation["run"]
    assert "La conservation de référence interdit la phase $phase." in validation["run"]
    assert "La comparaison de référence exige la phase curate." in validation["run"]
    assert "La comparaison de référence exige la phase ingest" in validation["run"]
    assert "La comparaison de référence interdit la phase $phase." in validation["run"]
    assert "Choisir soit la conservation, soit la comparaison sur le runner." in validation["run"]
    assert sauvegarde["if"] == (
        "${{ success() && inputs.preserve_curation_reference && contains(env.STAGES, 'curate') }}"
    )
    assert sauvegarde["uses"] == "actions/upload-artifact@v4"
    assert sauvegarde["with"]["retention-days"] == 3
    assert sauvegarde["with"]["compression-level"] == 0
    assert "manifest.json" in sauvegarde["with"]["path"]
    assert "rib_snapshots" in sauvegarde["with"]["path"]
    assert telechargement["timeout-minutes"] == 30
    assert "--max-gib 5" in telechargement["run"]
    assert comparaison["timeout-minutes"] == 45
    assert "monitorer_ressources.py" in comparaison["run"]
    assert "comparer_curation_reference.py" in comparaison["run"]
    preflight = next(
        step
        for step in collecteur["steps"]
        if step.get("name") == "Pré-vérifier le disque avant curation et comparaison"
    )
    assert "required_bytes = 3 * reference_bytes + 6 * 1024**3" in preflight["run"]
    assert "bool(raw_bytes) != bool(reference_bytes)" in preflight["run"]
    assert collecteur["steps"].index(telechargement) < collecteur["steps"].index(preflight)
    assert collecteur["steps"].index(preflight) < collecteur["steps"].index(comparaison)
    assert rapport["uses"] == "actions/upload-artifact@v4"
    assert "comparison.json" in rapport["with"]["path"]
    assert "retention-days" in rapport["with"]
    # Les phases suivantes ne doivent pas télécharger 10 Go après la mesure
    # curation-only.
    assert "contains(inputs.stages" in valeur["jobs"]["aggreger"]["if"]


def test_reference_detection_est_opt_in_et_sans_publication():
    pipeline = (RACINE / ".github" / "workflows" / "pipeline.yml").read_text(encoding="utf-8")
    valeur = yaml.safe_load(pipeline)
    workflow_dispatch = valeur.get("on", valeur.get(True))["workflow_dispatch"]
    inputs = workflow_dispatch["inputs"]
    comparaison_saisie = inputs["compare_detection_reference"]
    revision_saisie = inputs["detection_reference_revision"]
    aggreger = valeur["jobs"]["aggreger"]
    etapes = aggreger["steps"]
    validation = next(
        step for step in etapes if step.get("name") == "0/4a Valider la comparaison de détection"
    )
    telechargement = next(
        step
        for step in etapes
        if step.get("name") == "0/4b Télécharger et figer la référence de détection HF"
    )
    amorcage = next(
        step for step in etapes if step.get("name") == "0/4c Amorcer les événements de référence"
    )
    nettoyage = next(
        step for step in etapes if step.get("name") == "2/4c Libérer la curation avant comparaison"
    )
    comparaison = next(
        step
        for step in etapes
        if step.get("name") == "2/4d Comparer exactement les sorties de détection"
    )
    rapport = next(
        step
        for step in etapes
        if step.get("name") == "2/4e Conserver le rapport de comparaison détection"
    )

    assert comparaison_saisie["type"] == "boolean" and comparaison_saisie["default"] is False
    assert revision_saisie["default"] == ""
    assert "COMPARE_DETECTION_REFERENCE" in aggreger["env"]
    assert "DETECTION_REFERENCE_REVISION" in aggreger["env"]
    assert "detection_reference_revision est obligatoire" in validation["run"]
    assert "La comparaison de détection exige la phase analytics." in validation["run"]
    assert "La comparaison de détection exige la phase detect." in validation["run"]
    assert "La comparaison de détection interdit la phase publish." in validation["run"]
    assert "telecharger_reference_detection.py" in telechargement["run"]
    assert "--max-gib 10" in telechargement["run"]
    assert telechargement["timeout-minutes"] == 30
    assert "amorcer_reference_detection.py" in amorcage["run"]
    assert '--date "$JOUR"' in amorcage["run"]
    assert "--reference-root" in amorcage["run"]
    assert "--destination-root" in amorcage["run"]
    assert "comparer_detection_reference.py" in comparaison["run"]
    assert comparaison["timeout-minutes"] == 45
    assert "--stage publish" not in comparaison["run"]
    assert 'rm -rf "$ABRIP_DATA_DIR/curated"' in nettoyage["run"]
    assert rapport["uses"] == "actions/upload-artifact@v4"
    assert "detection-comparison-" in rapport["with"]["name"]
    assert rapport["with"]["retention-days"] == 7
    noms = [step.get("name", "") for step in etapes]
    assert noms.index("0/4b Télécharger et figer la référence de détection HF") < noms.index(
        "0/4c Amorcer les événements de référence"
    )
    assert noms.index("0/4c Amorcer les événements de référence") < noms.index("2/4 Détection")
    assert noms.index("2/4 Détection") < noms.index("2/4c Libérer la curation avant comparaison")
    assert noms.index("2/4c Libérer la curation avant comparaison") < noms.index(
        "2/4d Comparer exactement les sorties de détection"
    )


def test_chaque_phase_est_une_etape_visible():
    pipeline = (RACINE / ".github" / "workflows" / "pipeline.yml").read_text(encoding="utf-8")
    for phase in ("ingest", "curate", "analytics", "detect", "precompute", "publish"):
        assert f"--stage {phase}" in pipeline, phase


def test_xet_et_mesures_sont_limites_au_job_d_agregation():
    contenu = (RACINE / ".github" / "workflows" / "pipeline.yml").read_text(encoding="utf-8")
    valeur = yaml.safe_load(contenu)
    aggreger = valeur["jobs"]["aggreger"]
    telechargement = next(
        etape for etape in aggreger["steps"] if etape.get("name", "").startswith("0/4")
    )

    assert telechargement["env"]["HF_XET_HIGH_PERFORMANCE"] == "1"
    assert "HF_XET_HIGH_PERFORMANCE" not in aggreger["env"]
    assert aggreger["env"]["ABRIP_HF_DOWNLOAD_WORKERS"] == "16"
    assert "HF_HUB_ENABLE_HF_TRANSFER" not in contenu
    assert "--with hf_transfer" not in contenu
    for phase in ("analytics", "detect", "precompute", "publish"):
        assert f"--phase {phase}" in contenu, phase
    assert contenu.count("huggingface_hub==2.5.0") >= 5
    assert contenu.count("hf-xet==1.8.0") >= 5


def test_logs_analytics_sont_conserves_meme_en_cas_d_annulation():
    contenu = (RACINE / ".github" / "workflows" / "pipeline.yml").read_text(encoding="utf-8")
    aggreger = yaml.safe_load(contenu)["jobs"]["aggreger"]
    indicateurs = next(
        etape for etape in aggreger["steps"] if etape.get("name") == "1/4 Indicateurs"
    )
    sauvegarde = next(
        etape
        for etape in aggreger["steps"]
        if etape.get("name") == "1/4b Conserver les logs d'analytics"
    )

    # L'archive du job a déjà été perdue après annulation : la sortie console
    # doit être capturée sur disque puis publiée en artefact inconditionnel.
    assert indicateurs["timeout-minutes"] == 45
    assert 'tee "$RUNNER_TEMP/analytics-logs/analytics-console.log"' in contenu
    assert sauvegarde["if"] == "${{ always() && contains(env.STAGES, 'analytics') }}"
    assert sauvegarde["uses"] == "actions/upload-artifact@v4"
    assert "analytics-console.log" in sauvegarde["with"]["path"]
    assert "${{ env.ABRIP_DATA_DIR }}/logs/abrip.log" in sauvegarde["with"]["path"]
    assert sauvegarde["with"]["include-hidden-files"] is True


def test_logs_detection_sont_conserves_meme_en_cas_d_annulation():
    contenu = (RACINE / ".github" / "workflows" / "pipeline.yml").read_text(encoding="utf-8")
    aggreger = yaml.safe_load(contenu)["jobs"]["aggreger"]
    detection = next(etape for etape in aggreger["steps"] if etape.get("name") == "2/4 Détection")
    sauvegarde = next(
        etape
        for etape in aggreger["steps"]
        if etape.get("name") == "2/4b Conserver les logs de détection"
    )

    assert 'tee "$RUNNER_TEMP/detection-logs/detection-console.log"' in detection["run"]
    assert sauvegarde["if"] == "${{ always() && contains(env.STAGES, 'detect') }}"
    assert sauvegarde["uses"] == "actions/upload-artifact@v4"
    assert "detection-console.log" in sauvegarde["with"]["path"]
    assert "${{ env.ABRIP_DATA_DIR }}/logs/abrip.log" in sauvegarde["with"]["path"]
    assert sauvegarde["with"]["include-hidden-files"] is True


def test_benchmark_manuel_reserve_au_main_et_sans_donnees_publiees():
    workflow = (RACINE / ".github" / "workflows" / "benchmark-sort.yml").read_text(encoding="utf-8")
    assert "workflow_dispatch:" in workflow
    assert "github.ref == 'refs/heads/main'" in workflow
    assert "telecharger_partition_hf.py" in workflow
    assert "valider_benchmark.py" in workflow
    assert "preparer_partition_bench.py" in workflow
    assert "benchmark_sort.py" in workflow
    assert 'ABRIP_ETL__SORT_PARTITIONS: "false"' in workflow
    assert "--delete-outputs" in workflow
    assert "--variantes" in workflow
    assert "retention-days: 30" in workflow
    # L'artefact ne doit contenir que les mesures, jamais la partition privée.
    assert "${{ runner.temp }}/benchmark.json" in workflow
    assert "${{ runner.temp }}/partition" not in workflow.split("Conserver les mesures")[1]


def test_benchmark_o5_est_manuel_sur_main_avec_des_garde_fous():
    chemin = RACINE / ".github" / "workflows" / "benchmark-curation-o5.yml"
    contenu = chemin.read_text(encoding="utf-8")

    assert isinstance(yaml.safe_load(contenu), dict)
    assert "workflow_dispatch:" in contenu
    assert "github.ref == 'refs/heads/main'" in contenu
    assert "timeout-minutes: ${{ fromJSON(inputs.timeout_minutes) }}" in contenu
    assert "telecharger_partition_hf.py" in contenu
    assert "benchmark_curation_o5.py" in contenu
    assert "--max-ram-gib 12" in contenu
    assert "--max-temp-gib 8" in contenu
    assert "--timeout-s 900" in contenu
    # L'artefact ne contient que les mesures, jamais la partition privée.
    assert "${{ runner.temp }}/partition" not in contenu.split("Conserver les mesures")[1]


def test_collecteurs_cibles_valides_avant_le_token(module, monkeypatch, capsys):
    base = [
        "run_pipeline.py",
        "--from",
        "2026-11-21",
        "--to",
        "2026-11-21",
        "--hf-repo",
        "compte/dataset",
        "--collectors",
        "rrc19,route-views.napafrica",
    ]
    monkeypatch.delenv("HF_TOKEN", raising=False)
    monkeypatch.setattr(sys, "argv", base)
    with pytest.raises(SystemExit):
        module.main()
    assert "HF_TOKEN" in capsys.readouterr().err

    monkeypatch.setattr(sys, "argv", [*base[:-1], "rrc19;rm -rf /"])
    with pytest.raises(SystemExit):
        module.main()
    assert "--collectors" in capsys.readouterr().err


def test_workflow_accepte_des_collecteurs_cibles():
    pipeline = (RACINE / ".github" / "workflows" / "pipeline.yml").read_text(encoding="utf-8")
    valeur = yaml.safe_load(pipeline)

    assert "collectors:" in pipeline
    assert "stages:" in pipeline
    assert "INPUT_COLLECTORS" in pipeline
    assert "PIPELINE_COLLECTORS" in pipeline
    assert 'echo "collectors=$COLLECTORS"' in pipeline
    assert "if: ${{ contains(env.STAGES, 'curate') }}" in pipeline
    assert '--stage curate --collectors "$COLLECTEUR" --no-manifest' in pipeline
    assert "max-parallel: 5" in pipeline
    # Le cron n'a pas d'inputs : les phases doivent avoir une valeur par défaut.
    assert "ingest,curate,analytics,detect,precompute,publish" in pipeline
    assert (
        valeur["jobs"]["dates"]["outputs"]["collectors"]
        == "${{ steps.compute.outputs.collectors }}"
    )


def test_curation_peut_etre_ignoree_sans_bloquer_les_etapes_suivantes():
    pipeline = (RACINE / ".github" / "workflows" / "pipeline.yml").read_text(encoding="utf-8")
    valeur = yaml.safe_load(pipeline)
    curation = valeur["jobs"]["curer_collecteur"]
    agregation = valeur["jobs"]["aggreger"]

    # Sans ingest ni curate, aucun job par collecteur ne doit démarrer : son
    # étape de publication enverrait un dossier local vide.
    assert "inputs.stages" in curation["if"]
    assert "'ingest'" in curation["if"] and "'curate'" in curation["if"]
    # L'agrégation reprend sur les partitions déjà publiées quand la curation
    # est ignorée, mais reste bloquée si elle a échoué ou été annulée.
    assert agregation["needs"] == ["dates", "curer_collecteur"]
    assert "!cancelled()" in agregation["if"]
    assert "needs.dates.result == 'success'" in agregation["if"]
    assert "needs.curer_collecteur.result != 'failure'" in agregation["if"]
    assert "needs.curer_collecteur.result != 'cancelled'" in agregation["if"]


def test_phases_du_script(module):
    assert set(module.PHASES) == {
        "ingest",
        "curate",
        "analytics",
        "detect",
        "precompute",
        "publish",
    }


def test_curation_sans_rib_tolere_un_seul_collecteur(module, tmp_path, monkeypatch):
    appels: list[tuple[str, ...]] = []
    monkeypatch.setattr(module, "run", lambda *args: appels.append(args))

    module.etape_curate(
        data_dir=tmp_path,
        jour="2026-11-20",
        collecteurs=["--collectors", "route-views.jinx"],
    )

    assert appels
    assert not (tmp_path / "curated" / "rib_snapshots").exists()


def test_curation_sans_rib_refuse_plusieurs_collecteurs(module, tmp_path, monkeypatch):
    monkeypatch.setattr(module, "run", lambda *args: None)

    with pytest.raises(SystemExit, match="Aucune partition rib_snapshots"):
        module.etape_curate(
            data_dir=tmp_path,
            jour="2026-11-20",
            collecteurs=["--collectors", "rrc19,rrc00"],
        )


def test_publication_sans_manifeste(module, tmp_path, monkeypatch):
    appels: list[dict] = []
    monkeypatch.setattr(module, "publier", lambda *a, **k: appels.append(k))
    module.etape_publish(
        data_dir=tmp_path,
        jour="2026-11-20",
        collecteurs=[],
        repo_id="compte/abrip-data",
        token="jeton",
        prive=True,
        manifest=False,
    )
    assert appels == [{"prive": True, "replacement_prefixes": []}]
    assert not (tmp_path / "manifest.json").exists()


def test_publication_curation_cible_exactement_les_partitions_du_collecteur(
    module, tmp_path, monkeypatch
):
    appels = []
    monkeypatch.setattr(module, "publier", lambda *a, **k: appels.append(k))

    module.etape_publish(
        data_dir=tmp_path,
        jour="2026-11-20",
        collecteurs=["--collectors", "rrc19,rrc00"],
        repo_id="compte/abrip-data",
        token="jeton",
        prive=True,
        manifest=False,
        replace_curated_partitions=True,
    )

    assert appels == [
        {
            "prive": True,
            "replacement_prefixes": [
                "curated/bgp_elements/date=2026-11-20/collector=rrc19/",
                "curated/rib_snapshots/date=2026-11-20/collector=rrc19/",
                "curated/bgp_elements/date=2026-11-20/collector=rrc00/",
                "curated/rib_snapshots/date=2026-11-20/collector=rrc00/",
            ],
        }
    ]


def test_publication_remplace_les_parquet_obsoletes_dans_un_seul_commit(
    module, tmp_path, monkeypatch
):
    calls = {}
    root = tmp_path / "data"
    target = root / "curated" / "bgp_elements" / "date=2026-11-20" / "collector=rrc19"
    target.mkdir(parents=True)
    current_file = target / "part-00000.parquet"
    current_file.write_bytes(b"new partition")
    brut = root / "raw" / "rrc19" / "updates" / "date=2026-11-20" / "updates.0000.gz"
    brut.parent.mkdir(parents=True)
    brut.write_bytes(b"mrt brut re-telechargeable")
    prefix = "curated/bgp_elements/date=2026-11-20/collector=rrc19/"

    class Operation:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class AddOperation(Operation):
        pass

    class DeleteOperation(Operation):
        pass

    class FakeApi:
        def __init__(self, token):
            assert token == "secret-test-token"

        def create_repo(self, **kwargs):
            calls["create_repo"] = kwargs

        def repo_info(self, **kwargs):
            return types.SimpleNamespace(sha="pinned-parent")

        def list_repo_tree(self, **kwargs):
            calls["list_repo_tree"] = kwargs
            return [
                types.SimpleNamespace(path=prefix + "obsolete-fragment.parquet"),
                types.SimpleNamespace(path=prefix + "part-00000.parquet"),
                types.SimpleNamespace(
                    path="curated/bgp_elements/date=2026-11-20/collector=rrc190/untouched.parquet"
                ),
                types.SimpleNamespace(path=prefix + "metadata.json"),
            ]

        def create_commit(self, **kwargs):
            calls["create_commit"] = kwargs

        def upload_folder(self, **kwargs):
            pytest.fail("la curation ciblée doit publier par commit atomique")

    hub = types.ModuleType("huggingface_hub")
    hub.HfApi = FakeApi  # type: ignore[attr-defined]
    hub.CommitOperationAdd = AddOperation  # type: ignore[attr-defined]
    hub.CommitOperationDelete = DeleteOperation  # type: ignore[attr-defined]
    errors = types.ModuleType("huggingface_hub.errors")
    errors.EntryNotFoundError = type("EntryNotFoundError", (Exception,), {})  # type: ignore[attr-defined]
    errors.HfHubHTTPError = type("HfHubHTTPError", (Exception,), {})  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    monkeypatch.setitem(sys.modules, "huggingface_hub.errors", errors)

    module.publier(
        root,
        "compte/abrip-data",
        "secret-test-token",
        prive=True,
        replacement_prefixes=(prefix,),
    )

    assert calls["list_repo_tree"]["revision"] == "pinned-parent"
    commit = calls["create_commit"]
    assert commit["parent_commit"] == "pinned-parent"
    operations = commit["operations"]
    assert [(type(operation), operation.path_in_repo) for operation in operations] == [
        (DeleteOperation, prefix + "obsolete-fragment.parquet"),
        (AddOperation, prefix + "part-00000.parquet"),
    ]


def test_publication_reessaie_apres_reference_perimee(module, tmp_path, monkeypatch):
    """412 = un autre job a commité entre la lecture et l'écriture : on réessaie."""
    root = tmp_path / "data"
    target = root / "curated" / "bgp_elements" / "date=2026-11-20" / "collector=rrc19"
    target.mkdir(parents=True)
    (target / "part-00000.parquet").write_bytes(b"partition")
    prefix = "curated/bgp_elements/date=2026-11-20/collector=rrc19/"
    appels = {"create": 0, "repo_info": 0}

    class Operation:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class FakeApi:
        def __init__(self, token):
            pass

        def create_repo(self, **kwargs):
            pass

        def repo_info(self, **kwargs):
            appels["repo_info"] += 1
            return types.SimpleNamespace(sha=f"parent-{appels['repo_info']}")

        def list_repo_tree(self, **kwargs):
            return []

        def create_commit(self, **kwargs):
            appels["create"] += 1
            if appels["create"] == 1:
                erreur = errors.HfHubHTTPError("référence périmée")
                erreur.response = types.SimpleNamespace(status_code=412)
                raise erreur

    hub = types.ModuleType("huggingface_hub")
    hub.HfApi = FakeApi  # type: ignore[attr-defined]
    hub.CommitOperationAdd = Operation  # type: ignore[attr-defined]
    hub.CommitOperationDelete = Operation  # type: ignore[attr-defined]
    errors = types.ModuleType("huggingface_hub.errors")
    errors.EntryNotFoundError = type("EntryNotFoundError", (Exception,), {})  # type: ignore[attr-defined]
    errors.HfHubHTTPError = type("HfHubHTTPError", (Exception,), {})  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    monkeypatch.setitem(sys.modules, "huggingface_hub.errors", errors)
    monkeypatch.setattr(module.time, "sleep", lambda _: None)

    module.publier(
        root,
        "compte/abrip-data",
        "secret-test-token",
        prive=True,
        replacement_prefixes=(prefix,),
    )

    assert appels["create"] == 2
    # Chaque tentative relit la tête pour repartir d'une référence fraîche.
    assert appels["repo_info"] == 2


def test_publication_refuse_un_prefix_de_suppression_hors_partition(module):
    with pytest.raises(ValueError, match="préfixe"):
        module._validate_replacement_prefix("curated/../manifest.json")


def test_detection_telecharge_seulement_le_cache_stable_pairs(module, tmp_path, monkeypatch):
    appels: list[dict] = []
    lances: list[tuple[str, ...]] = []

    def faux_snapshot(**kwargs):
        appels.append(kwargs)
        cache = tmp_path / ".cache" / "huggingface"
        cache.mkdir(parents=True)
        (cache / "metadata").write_text("x", encoding="utf-8")

    faux_module = types.ModuleType("huggingface_hub")
    faux_module.snapshot_download = faux_snapshot  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "huggingface_hub", faux_module)
    monkeypatch.setattr(module, "run", lambda *args: lances.append(args))

    module.etape_detect(
        data_dir=tmp_path,
        jour="2026-11-20",
        collecteurs=[],
        notifier=[],
        repo_id="compte/abrip-data",
        token="jeton",
    )

    assert len(appels) == 1
    assert appels[0]["allow_patterns"] == ["analytics/stable_pairs/**"]
    assert appels[0]["repo_id"] == "compte/abrip-data"
    assert not (tmp_path / ".cache").exists()
    # Journée complète : on préchauffe le cache pour la détection de demain.
    assert lances == [
        ("detect", "run", "--from", "2026-11-20", "--to", "2026-11-20", "--warm-stable-pairs")
    ]


def test_detection_ne_prechauffe_pas_un_cache_partiel(module, tmp_path, monkeypatch):
    lances: list[tuple[str, ...]] = []
    monkeypatch.setattr(module, "telecharger_cache_stable_pairs", lambda *a, **k: None)
    monkeypatch.setattr(module, "run", lambda *args: lances.append(args))

    module.etape_detect(
        data_dir=tmp_path,
        jour="2026-11-20",
        collecteurs=["--collectors", "rrc19"],
        notifier=[],
        repo_id="compte/abrip-data",
        token="jeton",
    )

    assert lances == [("detect", "run", "--from", "2026-11-20", "--to", "2026-11-20")]


def test_detection_survit_a_un_cache_indisponible(module, tmp_path, monkeypatch):
    appels: list[tuple[str, ...]] = []

    def echec(**_kwargs):
        raise RuntimeError("dépôt injoignable")

    faux_module = types.ModuleType("huggingface_hub")
    faux_module.snapshot_download = echec  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "huggingface_hub", faux_module)
    monkeypatch.setattr(module, "run", lambda *args: appels.append(args))

    module.etape_detect(
        data_dir=tmp_path,
        jour="2026-11-20",
        collecteurs=[],
        notifier=[],
        repo_id="compte/abrip-data",
        token="jeton",
    )

    assert appels  # la détection a bien été lancée malgré l'échec du cache


def test_curation_passe_les_collecteurs_au_cli(module, tmp_path, monkeypatch):
    appels: list[tuple[str, ...]] = []
    monkeypatch.setattr(module, "run", lambda *args: appels.append(args))
    partition = tmp_path / "curated" / "rib_snapshots" / "date=2026-11-20" / "collector=rrc00"
    partition.mkdir(parents=True)
    (partition / "part-00000.parquet").touch()

    module.etape_curate(
        data_dir=tmp_path,
        jour="2026-11-20",
        collecteurs=["--collectors", "rrc00"],
    )

    assert appels == [
        ("etl", "curate", "--from", "2026-11-20", "--to", "2026-11-20", "--collectors", "rrc00")
    ]


def test_manifest_final_depuis_fichiers_distants():
    if str(RACINE) not in sys.path:
        sys.path.insert(0, str(RACINE))
    spec = importlib.util.spec_from_file_location(
        "finalize_dataset", RACINE / "scripts" / "deploy" / "finalize_dataset.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fichiers = [
        "curated/bgp_elements/date=2026-11-20/part-00000.parquet",
        "analytics/events/date=2026-11-20/part-00000.parquet",
        "README.md",
        "manifest.json",
    ]
    assert module.build_manifest(fichiers) == {
        "bgp_elements": ["curated/bgp_elements/date=2026-11-20/part-00000.parquet"],
        "events": ["analytics/events/date=2026-11-20/part-00000.parquet"],
    }


def test_fenetre_par_defaut_et_cle_api_generee():
    workflow = (RACINE / ".github" / "workflows" / "pipeline.yml").read_text(encoding="utf-8")
    blueprint = yaml.safe_load((RACINE / "render.yaml").read_text(encoding="utf-8"))
    variables = {item["key"]: item for item in blueprint["services"][0]["envVars"] if "key" in item}
    assert variables["ABRIP_API__API_KEY"]["generateValue"] is True
    assert "PIPELINE_DAYS" in workflow
    assert "1 day ago" in workflow  # le jour courant est exclu


def test_auto_ne_retombe_pas_sur_le_synthetique(monkeypatch):
    from abrip.etl import mrt_parser

    for name in ("bgpkit", "mrtparse"):
        monkeypatch.setattr(mrt_parser._IMPLEMENTATIONS[name], "available", lambda self: False)
    with pytest.raises(RuntimeError, match="bgpkit"):
        mrt_parser.get_parser("auto")
    assert isinstance(mrt_parser.get_parser("synthetic"), mrt_parser.SyntheticParser)
