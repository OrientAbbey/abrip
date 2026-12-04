"""Télécharge, sans la modifier, la référence de détection (événements/incidents).

Les sorties de détection sont stockées à plat dans le dataset HF :

* ``analytics/events/*.parquet`` (cumulatif, fusionné par ``event_id``) ;
* ``analytics/incidents/*.parquet`` (réécrit à chaque exécution).

Le script fige une révision, valide les chemins, borne le volume puis télécharge
les Parquet dans un répertoire de référence. Il écrit un manifeste avec la
révision, la taille et l'empreinte SHA-256 de chaque fichier. Aucun jeton n'est
affiché.

Usage :
    python scripts/deploy/telecharger_reference_detection.py \
        --repo owner/dataset --revision <sha> \
        --destination "$RUNNER_TEMP/detection-reference" --max-gib 5
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Any

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_REVISION = re.compile(r"[A-Za-z0-9._-]+")
_TABLES = ("analytics/events", "analytics/incidents")


def _validate_date(value: str) -> str:
    if not _DATE.fullmatch(value):
        raise ValueError(f"date invalide : {value!r} (attendu AAAA-MM-JJ)")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"date invalide : {value!r}") from exc
    return value


def _validate_repo(value: str) -> str:
    if not _REPO.fullmatch(value):
        raise ValueError("--repo doit être un identifiant owner/dataset")
    return value


def _validate_revision(value: str) -> str:
    if not _REVISION.fullmatch(value):
        raise ValueError("--revision doit être un identifiant de commit HF")
    return value


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _safe_parquet_files(entries: list[Any], prefix: str) -> list[dict[str, Any]]:
    """Filtre les entrées HF : Parquet uniquement, sous le préfixe attendu."""
    fichiers: list[dict[str, Any]] = []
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
        fichiers.append(
            {
                "path": path,
                "size_bytes": int(getattr(entry, "size", 0) or 0),
            }
        )
    fichiers.sort(key=lambda item: item["path"])
    return fichiers


def download_reference(
    repo_id: str,
    revision: str,
    destination: Path,
    token: str,
    *,
    day: str,
    max_gib: float = 5.0,
) -> dict[str, Any]:
    """Télécharge les Parquet de détection d'une révision et renvoie le manifeste."""
    if max_gib <= 0:
        raise ValueError("--max-gib doit être positif")
    _validate_repo(repo_id)
    _validate_revision(revision)
    _validate_date(day)

    from huggingface_hub import HfApi, hf_hub_download

    api = HfApi(token=token)
    tables: dict[str, list[dict[str, Any]]] = {}
    total_bytes = 0
    for table in _TABLES:
        prefix = f"{table}/"
        try:
            entries = list(
                api.list_repo_tree(
                    repo_id=repo_id,
                    repo_type="dataset",
                    path_in_repo=table,
                    recursive=True,
                    revision=revision,
                    token=token,
                )
            )
        except Exception as exc:
            if type(exc).__name__.endswith("EntryNotFoundError"):
                tables[table] = []
                continue
            raise
        fichiers = _safe_parquet_files(entries, prefix)
        tables[table] = fichiers
        total_bytes += sum(item["size_bytes"] for item in fichiers)

    limit = int(max_gib * 1024**3)
    if total_bytes > limit:
        raise ValueError(
            f"référence de détection trop volumineuse : {total_bytes} octets (limite {limit})"
        )

    destination.mkdir(parents=True, exist_ok=True)
    manifest_files: list[dict[str, Any]] = []
    for fichiers in tables.values():
        for item in fichiers:
            relative = item["path"]
            local = hf_hub_download(
                repo_id=repo_id,
                filename=relative,
                repo_type="dataset",
                revision=revision,
                token=token,
                local_dir=str(destination),
            )
            path = Path(local)
            manifest_files.append(
                {
                    "path": relative,
                    "size_bytes": path.stat().st_size,
                    "sha256": _sha256(path),
                }
            )

    manifest = {
        "repo_id": repo_id,
        "revision": revision,
        "date": day,
        "tables": {table: len(fichiers) for table, fichiers in tables.items()},
        "files": manifest_files,
        "total_bytes": sum(item["size_bytes"] for item in manifest_files),
    }
    (destination / "reference-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--date", required=True)
    parser.add_argument("--destination", required=True, type=Path)
    parser.add_argument("--max-gib", type=float, default=5.0)
    args = parser.parse_args()

    token = os.environ.get("HF_TOKEN") or ""
    try:
        if not token:
            raise ValueError("HF_TOKEN doit être défini")
        manifest = download_reference(
            args.repo,
            args.revision,
            args.destination.resolve(),
            token,
            day=args.date,
            max_gib=args.max_gib,
        )
        print(
            f"Référence de détection {manifest['revision'][:12]} : "
            f"{manifest['tables']} ({manifest['total_bytes']} octets)",
            flush=True,
        )
    except Exception as exc:
        print(f"Échec du téléchargement : {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
