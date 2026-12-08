"""Pipeline ABRIP exécuté dans GitHub Actions, sans machine locale.

Enchaîne ingestion, curation, analytics, détection, précalcul, puis publie les
Parquet et un `manifest.json` dans un dataset Hugging Face. Les fichiers bruts
sont supprimés jour par jour pour rester sous la limite de 14 Go du runner.

Chaque phase peut être lancée séparément avec ``--stage`` : le workflow GitHub
en fait une étape visible (durée, logs) au lieu d'un bloc unique opaque.

    uv run --with huggingface_hub python scripts/deploy/run_pipeline.py \
        --from 2026-11-01 --to 2026-11-07 --hf-repo <compte>/abrip-data

    # Une seule phase, pour la matrice journalière du workflow :
    uv run --with huggingface_hub python scripts/deploy/run_pipeline.py \
        --from 2026-11-21 --to 2026-11-21 --hf-repo <compte>/abrip-data \
        --stage curate --no-manifest
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from datetime import date, timedelta
from pathlib import Path

STAGES: tuple[str, ...] = ("ingest", "curate", "analytics", "detect", "precompute", "publish")
_CURATED_PARTITION_PREFIX = re.compile(
    r"curated/(?:bgp_elements|rib_snapshots)/date=(\d{4}-\d{2}-\d{2})/"
    r"collector=([A-Za-z0-9._-]+)/"
)


def run(*arguments: str) -> None:
    subprocess.run([sys.executable, "-m", "abrip.cli", *arguments], check=True)


def jours(start: date, end: date):
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


def ecrire_manifest(data_dir: Path) -> dict[str, list[str]]:
    tables: dict[str, list[str]] = {}
    for path in sorted(data_dir.rglob("*.parquet")):
        if "raw" in path.parts:
            continue
        relative = path.relative_to(data_dir).as_posix()
        parts = relative.split("/")
        if len(parts) < 2:
            continue
        table = parts[1] if parts[0] in {"curated", "analytics", "reference"} else parts[0]
        tables.setdefault(table, []).append(relative)
    (data_dir / "manifest.json").write_text(
        json.dumps({"tables": tables}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return tables


try:
    _dataset_card = importlib.import_module("scripts.deploy.dataset_card")
except ModuleNotFoundError:  # exécution directe : scripts/deploy est dans sys.path
    _dataset_card = importlib.import_module("dataset_card")

ecrire_carte_dataset = _dataset_card.ecrire_carte_dataset


def _validate_replacement_prefix(prefix: str) -> None:
    match = _CURATED_PARTITION_PREFIX.fullmatch(prefix)
    if match is None or match.group(2) in {".", ".."}:
        raise ValueError(f"préfixe de remplacement de partition invalide : {prefix!r}")
    date.fromisoformat(match.group(1))


def _publier_avec_remplacement(
    api: object,
    data_dir: Path,
    repo_id: str,
    replacement_prefixes: Sequence[str],
    commit_operations: tuple[type, type],
) -> None:
    """Ajoute les fichiers locaux et retire les anciens Parquet dans les seuls préfixes ciblés."""
    from huggingface_hub.errors import EntryNotFoundError

    operation_add, operation_delete = commit_operations
    root = data_dir.resolve()
    parent_commit = api.repo_info(  # type: ignore[attr-defined]
        repo_id=repo_id, repo_type="dataset"
    ).sha
    # Le brut n'est jamais publié : il est volumineux, re-téléchargeable, et
    # aucun consommateur ne le lit depuis HF (l'ingestion repart des miroirs).
    local_files = [
        path
        for path in sorted(root.rglob("*"))
        if path.is_file()
        and not path.is_symlink()
        and not any(part in {".cache", ".git", "raw"} for part in path.relative_to(root).parts)
    ]
    local_paths = {path.relative_to(root).as_posix() for path in local_files}

    # Lister et supprimer dans le même commit : aucune version intermédiaire ne
    # peut publier simultanément les anciens fragments et le nouveau fichier trié.
    remote_paths: set[str] = set()
    for prefix in replacement_prefixes:
        _validate_replacement_prefix(prefix)
        try:
            entries = list(
                api.list_repo_tree(  # type: ignore[attr-defined]
                    repo_id=repo_id,
                    repo_type="dataset",
                    path_in_repo=prefix.rstrip("/"),
                    recursive=True,
                    revision=parent_commit,
                )
            )
        except EntryNotFoundError:
            entries = []
        remote_paths.update(
            entry.path
            for entry in entries
            if isinstance(getattr(entry, "path", None), str)
            and entry.path.startswith(prefix)
            and entry.path.endswith(".parquet")
        )

    stale_paths = remote_paths - local_paths
    operations = [operation_delete(path_in_repo=path) for path in sorted(stale_paths)]
    operations.extend(
        operation_add(
            path_in_repo=path.relative_to(root).as_posix(),
            path_or_fileobj=str(path),
        )
        for path in local_files
    )
    if operations:
        api.create_commit(  # type: ignore[attr-defined]
            repo_id=repo_id,
            repo_type="dataset",
            operations=operations,
            commit_message="Publication et remplacement des partitions curées ciblées",
            parent_commit=parent_commit,
        )


def publier(
    data_dir: Path,
    repo_id: str,
    token: str,
    prive: bool,
    *,
    replacement_prefixes: Sequence[str] = (),
) -> None:
    """Téléverse le dossier de travail, en réessayant les conflits de commit.

    Les jobs de la matrice publient en parallèle dans le même dépôt : deux
    commits simultanés peuvent se disputer la référence. Les publications de
    curation remplacent aussi les anciens Parquet des partitions explicitement
    ciblées, dans le même commit que l'ajout des nouveaux fichiers.
    """
    from huggingface_hub import CommitOperationAdd, CommitOperationDelete, HfApi
    from huggingface_hub.errors import HfHubHTTPError

    for prefix in replacement_prefixes:
        _validate_replacement_prefix(prefix)
    api = HfApi(token=token)
    api.create_repo(repo_id=repo_id, repo_type="dataset", private=prive, exist_ok=True)
    for tentative in range(1, 4):
        try:
            if replacement_prefixes:
                _publier_avec_remplacement(
                    api,
                    data_dir,
                    repo_id,
                    replacement_prefixes,
                    (CommitOperationAdd, CommitOperationDelete),
                )
            else:
                api.upload_folder(
                    folder_path=str(data_dir),
                    repo_id=repo_id,
                    repo_type="dataset",
                    ignore_patterns=["raw/**"],
                    commit_message="Mise à jour automatique du pipeline ABRIP",
                )
            return
        except HfHubHTTPError as exc:
            status = getattr(exc.response, "status_code", None)
            # 412 = référence parente périmée : un autre job de la matrice a
            # commité entre notre lecture et notre écriture. Nouvel essai après
            # relecture de la tête.
            if status not in {409, 412, 429, 500, 502, 503, 504} or tentative == 3:
                raise
            print(
                f"publication: conflit HTTP {status}, nouvelle tentative {tentative + 1}/3",
                flush=True,
            )
            time.sleep(5 * tentative)


# --- phases ---------------------------------------------------------------
def etape_ingest(data_dir: Path, jour: str, collecteurs: list[str], **_contexte: object) -> None:
    """Télécharge les MRT du jour : mises à jour BGP et tables de routage."""
    for file_type in ("updates", "rib"):
        run(
            "ingest",
            "broker",
            "--from",
            jour,
            "--to",
            jour,
            "--type",
            file_type,
            *collecteurs,
        )


def etape_curate(data_dir: Path, jour: str, collecteurs: list[str], **_contexte: object) -> None:
    """Normalise les MRT en Parquet, puis libère les fichiers bruts du jour."""
    run("etl", "curate", "--from", jour, "--to", jour, *collecteurs)
    partition_rib = data_dir / "curated" / "rib_snapshots" / f"date={jour}"
    if not any(partition_rib.glob("collector=*/*.parquet")):
        # Un job de curation par collecteur peut cibler un collecteur qui n'a
        # publishé aucune table de routage ce jour-là (ex. route-views.jinx).
        # Ce n'est pas une erreur : la journée est tout de même curée pour ses
        # mises à jour, et la garde garde tout son sens sur un run complet.
        un_collecteur = (
            len(collecteurs) == 2 and collecteurs[0] == "--collectors" and "," not in collecteurs[1]
        )
        if un_collecteur:
            print(f"[Aucune RIB pour {collecteurs[1]} : mises à jour seules]", flush=True)
        else:
            raise SystemExit(
                f"Aucune partition rib_snapshots pour {jour} : vérifier l'ingestion RIB "
                "et le parseur MRT (l'extra bgpkit doit être installé)."
            )
    # Le runner n'a que 14 Go : on ne garde pas les MRT du jour curé.
    for brut in (data_dir / "raw").glob(f"*/date={jour}"):
        shutil.rmtree(brut, ignore_errors=True)


def etape_analytics(data_dir: Path, jour: str, collecteurs: list[str], **_contexte: object) -> None:
    run("analytics", "compute", "--from", jour, "--to", jour)


def telecharger_cache_stable_pairs(
    data_dir: Path, repo_id: str, token: str, revision: str | None = None
) -> None:
    """Récupère les petits caches journaliers avant la détection.

    Les runners GitHub sont éphémères : sans ce téléchargement, la fenêtre
    d'historique de 14 jours serait vide et le filtre de stabilité MOAS serait
    inactif. Le cache ``analytics/stable_pairs`` ne contient qu'une ligne par
    (jour, préfixe, origine, collecteur), soit quelques dizaines de mégaoctets
    par jour — sans commune mesure avec les ``bgp_elements`` qu'il remplace. Un
    échec réseau ne doit jamais bloquer la détection.

    ``revision`` épingle le cache à un commit HF explicite : sans cela on
    téléchargerait la **tête** du dataset, qui bouge entre deux runs et rendrait
    la détection non reproductible. Les appelants de comparaison épinglent la
    révision de référence.
    """
    try:
        from huggingface_hub import snapshot_download

        snapshot_download(
            repo_id=repo_id,
            repo_type="dataset",
            local_dir=str(data_dir),
            allow_patterns=["analytics/stable_pairs/**"],
            token=token,
            revision=revision,
        )
    except Exception as exc:  # réseau, jeton, dépôt vide : la détection continue
        print(f"cache stable_pairs indisponible: {exc}", flush=True)
    finally:
        # Métadonnées de téléchargement : ne pas les publier dans le dataset.
        shutil.rmtree(data_dir / ".cache", ignore_errors=True)
        cache_root = data_dir / "analytics" / "stable_pairs"
        if not any(cache_root.glob("date=*")):
            # Un cache absent n'arrête pas la détection, mais le filtre de
            # stabilité MOAS serait silencieusement inactif : le dire fort.
            print(
                "attention: cache stable_pairs absent, filtre MOAS non alimenté",
                flush=True,
            )


def etape_detect(
    data_dir: Path,
    jour: str,
    collecteurs: list[str],
    notifier: list[str],
    repo_id: str,
    token: str,
    **_contexte: object,
) -> None:
    telecharger_cache_stable_pairs(
        data_dir,
        repo_id,
        token,
        revision=(os.environ.get("DETECTION_REFERENCE_REVISION") or None)
        if os.environ.get("COMPARE_DETECTION_REFERENCE") == "true"
        else None,
    )
    # La fenêtre de 14 jours du run suivant doit contenir la veille : on
    # mémorise la journée qui vient d'être curée. Réservé aux journées complètes,
    # sinon le cache partiel serait réutilisé à tort par un run sans filtre.
    chauffer = [] if collecteurs else ["--warm-stable-pairs"]
    if os.environ.get("COMPARE_DETECTION_REFERENCE") == "true":
        # Mode comparaison : neutraliser le filtre stable-pairs des deux côtés.
        # La référence a été produite sans cache `stable_pairs`, filtre inactif ;
        # le candidat ne doit pas, lui, filtrer sur son cache local ou HF.
        os.environ["ABRIP_MOAS_DISABLE_STABLE_ORIGINS"] = "true"
        chauffer = []
    run("detect", "run", "--from", jour, "--to", jour, *notifier, *chauffer)


def etape_precompute(
    data_dir: Path, jour: str, collecteurs: list[str], **_contexte: object
) -> None:
    run("analytics", "precompute", "--day", jour)
    # Après la détection (les événements du jour existent) : la synthèse de
    # l'accueil est préparée ici pour que l'API n'ait plus à relire les grosses
    # tables distantes à chaque appel.
    run("analytics", "overview-summary", "--day", jour)


def etape_publish(
    data_dir: Path,
    jour: str,
    collecteurs: list[str],
    repo_id: str,
    token: str,
    prive: bool,
    manifest: bool,
    replace_curated_partitions: bool = False,
    **_contexte: object,
) -> None:
    tables: dict[str, list[str]] = {}
    if manifest:
        tables = ecrire_manifest(data_dir)
        ecrire_carte_dataset(data_dir)
    replacement_prefixes: list[str] = []
    if replace_curated_partitions:
        if len(collecteurs) != 2 or collecteurs[0] != "--collectors":
            raise ValueError("le remplacement ciblé exige --collectors avec un collecteur")
        names = collecteurs[1].split(",")
        for collector in names:
            if not re.fullmatch(r"[A-Za-z0-9._-]+", collector) or collector in {".", ".."}:
                raise ValueError(f"collecteur invalide pour le remplacement : {collector!r}")
            replacement_prefixes.extend(
                f"curated/{table}/date={jour}/collector={collector}/"
                for table in ("bgp_elements", "rib_snapshots")
            )
    publier(
        data_dir,
        repo_id,
        token,
        prive=prive,
        replacement_prefixes=replacement_prefixes,
    )
    if tables:
        resume = ", ".join(f"{nom}={len(fichiers)}" for nom, fichiers in sorted(tables.items()))
        print(f"[{jour}] publication terminée : fichiers Parquet par table — {resume}", flush=True)


PHASES: dict[str, Callable[..., None]] = {
    "ingest": etape_ingest,
    "curate": etape_curate,
    "analytics": etape_analytics,
    "detect": etape_detect,
    "precompute": etape_precompute,
    "publish": etape_publish,
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from", dest="start", required=True)
    parser.add_argument("--to", dest="end", required=True)
    parser.add_argument("--collectors")
    parser.add_argument("--hf-repo", required=True)
    parser.add_argument("--public", action="store_true", help="dataset public au lieu de privé")
    parser.add_argument(
        "--stage",
        choices=(*STAGES, "all"),
        default="all",
        help="phase à exécuter (par défaut : toutes, dans l'ordre)",
    )
    parser.add_argument(
        "--no-manifest",
        action="store_true",
        help="ne pas écrire manifest.json/README : un job final s'en charge (matrix journalière)",
    )
    parser.add_argument(
        "--replace-curated-partitions",
        action="store_true",
        help="supprimer les anciens Parquet des partitions curées de ce jour/collecteur",
    )
    args = parser.parse_args()

    if args.collectors and not re.fullmatch(
        r"[A-Za-z0-9._-]+(?:,[A-Za-z0-9._-]+)*", args.collectors
    ):
        parser.error("--collectors doit être une liste de noms séparés par des virgules")

    token = os.environ.get("HF_TOKEN")
    if not token:
        parser.error("HF_TOKEN doit être défini dans les secrets GitHub")

    data_dir = Path(os.environ.get("ABRIP_DATA_DIR", "data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end)
    collecteurs = ["--collectors", args.collectors] if args.collectors else []
    notifier = ["--notify"] if os.environ.get("ABRIP_ALERTS__WEBHOOK_URL") else []
    phases = STAGES if args.stage == "all" else (args.stage,)
    replace_curated_partitions = args.replace_curated_partitions or (
        "curate" in phases and "publish" in phases
    )

    for jour in jours(start, end):
        jour_str = jour.isoformat()
        for phase in phases:
            fonction = PHASES[phase]
            debut = time.perf_counter()
            print(f"[{jour_str}] étape {phase} démarrée", flush=True)
            fonction(
                data_dir=data_dir,
                jour=jour_str,
                collecteurs=collecteurs,
                notifier=notifier,
                repo_id=args.hf_repo,
                token=token,
                prive=not args.public,
                manifest=not args.no_manifest,
                replace_curated_partitions=replace_curated_partitions,
            )
            duree = time.perf_counter() - debut
            print(f"[{jour_str}] étape {phase} terminée en {duree:.0f}s", flush=True)


if __name__ == "__main__":
    main()
