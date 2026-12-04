"""Télécharge, sans la modifier, la référence curée HF d'un collecteur.

Usage en mesure contrôlée :
    python scripts/deploy/telecharger_reference_curation.py \
        --repo owner/dataset --date 2026-11-20 --collector rrc19 \
        --destination "$RUNNER_TEMP/curation-reference" --max-gib 5

Seuls les Parquet des tables ``bgp_elements`` et ``rib_snapshots`` pour la
partition date/collecteur demandée sont téléchargés. Le jeton n'est jamais
affiché et la révision du dataset est figée dans le manifeste.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Any

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_COLLECTOR = re.compile(r"[A-Za-z0-9._-]+")
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_TABLES = ("bgp_elements", "rib_snapshots")


def _validate_date(value: str) -> str:
    if not _DATE.fullmatch(value):
        raise ValueError(f"date invalide : {value!r} (attendu AAAA-MM-JJ)")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"date invalide : {value!r}") from exc
    return value


def _validate_collector(value: str) -> str:
    if not _COLLECTOR.fullmatch(value) or value in {".", ".."}:
        raise ValueError(f"collecteur invalide : {value!r}")
    return value


def _safe_parquet_files(entries: list[Any], prefix: str) -> list[dict[str, Any]]:
    files = []
    for entry in entries:
        path = str(getattr(entry, "path", "") or "")
        relative = PurePosixPath(path)
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or not path.startswith(prefix)
            or relative.suffix != ".parquet"
            or any(part.startswith(".") for part in relative.parts)
        ):
            continue
        files.append({"path": path, "size_bytes": int(getattr(entry, "size", 0) or 0)})
    return sorted(files, key=lambda item: item["path"])


def download_reference(
    repo: str,
    day: str,
    collector: str,
    destination: Path,
    token: str,
    max_gib: float = 5,
) -> dict[str, Any]:
    """Télécharge les partitions sélectionnées depuis une révision HF figée."""
    if not _REPO.fullmatch(repo):
        raise ValueError("--repo doit être un identifiant owner/dataset")
    day = _validate_date(day)
    collector = _validate_collector(collector)
    if not 0 < max_gib <= 5:
        raise ValueError("--max-gib doit être supérieur à 0 et inférieur ou égal à 5")
    if not token:
        raise ValueError("HF_TOKEN doit être défini")

    from huggingface_hub import HfApi, hf_hub_download
    from huggingface_hub.errors import EntryNotFoundError

    api = HfApi(token=token)
    info = api.repo_info(repo_id=repo, repo_type="dataset")
    revision = info.sha
    files: list[dict[str, Any]] = []
    for table in _TABLES:
        prefix = f"curated/{table}/date={day}/collector={collector}/"
        try:
            # list_repo_tree renvoie un itérateur paresseux : la requête HF
            # peut échouer pendant son évaluation, pas lors de sa création.
            entries = list(
                api.list_repo_tree(
                    repo_id=repo,
                    repo_type="dataset",
                    path_in_repo=prefix.rstrip("/"),
                    recursive=True,
                    revision=revision,
                )
            )
        except EntryNotFoundError:
            # Une partition absente est valide pour un collecteur sans RIB ni
            # mises à jour ce jour-là ; la comparaison la traitera comme vide.
            entries = []
        files.extend(_safe_parquet_files(entries, prefix))

    total_bytes = sum(item["size_bytes"] for item in files)
    if total_bytes > int(max_gib * 1024**3):
        raise ValueError(
            f"Référence trop volumineuse : {total_bytes / 1024**3:.2f} Gio "
            f"(limite {max_gib:.2f} Gio)"
        )

    destination = destination.resolve()
    destination.mkdir(parents=True, exist_ok=True)
    for item in files:
        downloaded = Path(
            hf_hub_download(
                repo_id=repo,
                filename=item["path"],
                repo_type="dataset",
                revision=revision,
                local_dir=str(destination),
                token=token,
            )
        )
        if not downloaded.is_file() or downloaded.stat().st_size != item["size_bytes"]:
            raise ValueError(f"téléchargement incomplet pour {Path(item['path']).name}")

    manifest = {
        "repo_id": repo,
        "revision": revision,
        "date": day,
        "collector": collector,
        "files": files,
        "total_bytes": total_bytes,
    }
    (destination / "reference-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        f"Référence figée : {len(files)} fichiers, {total_bytes} octets, "
        f"révision {revision}",
        flush=True,
    )
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--date", required=True)
    parser.add_argument("--collector", required=True)
    parser.add_argument("--destination", required=True, type=Path)
    parser.add_argument("--max-gib", type=float, default=5)
    args = parser.parse_args()
    token = os.environ.get("HF_TOKEN")
    try:
        download_reference(
            args.repo, args.date, args.collector, args.destination, token or "", args.max_gib
        )
    except Exception as exc:
        # Les exceptions du client réseau peuvent incorporer des détails de
        # requête : ne pas les imprimer près du jeton d'authentification.
        print(f"Échec de récupération de la référence : {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
