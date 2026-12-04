"""Inventorie les sorties de détection publiées dans le dataset Hugging Face.

Outil de diagnostic en lecture seule, exécuté manuellement en CI (le jeton local
n'a pas accès au dataset privé). Il liste l'historique des commits HF puis, pour
chaque révision inspectée, les fichiers Parquet de ``analytics/events`` et
``analytics/incidents``.

Ces deux tables sont stockées **à plat** (``analytics/events/*.parquet``) et non
partitionnées par date : les événements sont fusionnés par ``event_id`` et les
incidents sont réécrits à chaque exécution. La journée demandée sert donc à
rattacher l'inventaire à un run, pas à filtrer des chemins.

Usage :
    python scripts/deploy/inventorier_reference_detection.py \
        --repo owner/dataset --date 2026-11-20 --scan-commits 30 \
        --report inventaire.json

Le jeton n'est jamais affiché ; les erreurs réseau ne sont rapportées que par
leur type.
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
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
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


def _est_absent(exc: Exception) -> bool:
    """Un répertoire absent est un résultat valide, pas une erreur d'accès."""
    return type(exc).__name__.endswith("EntryNotFoundError")


def resumer_partition(entries: list[Any], prefix: str) -> dict[str, Any]:
    """Résume les Parquet d'un répertoire sans conserver les chemins sensibles."""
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
    return {
        "files": len(fichiers),
        "bytes": sum(item["size_bytes"] for item in fichiers),
        "sample": [item["path"] for item in fichiers[:3]],
    }


def inventorier(
    api: Any,
    repo: str,
    day: str,
    revisions: list[str],
    token: str,
) -> dict[str, Any]:
    """Construit le rapport d'inventaire pour les révisions demandées."""
    rapport: dict[str, Any] = {"repo": repo, "date": day, "revisions": []}
    for revision in revisions:
        entree: dict[str, Any] = {"revision": revision}
        for table in _TABLES:
            prefix = f"{table}/"
            try:
                entries = list(
                    api.list_repo_tree(
                        repo_id=repo,
                        repo_type="dataset",
                        path_in_repo=table,
                        recursive=True,
                        revision=revision,
                        token=token,
                    )
                )
            except Exception as exc:
                entree[table] = (
                    {"files": 0, "bytes": 0, "absent": True}
                    if _est_absent(exc)
                    else {"error": type(exc).__name__}
                )
                continue
            entree[table] = resumer_partition(entries, prefix)
        rapport["revisions"].append(entree)
    return rapport


def _revisions_a_inspecter(
    head: str, explicites: list[str], commits: list[Any], scan_commits: int
) -> list[str]:
    revisions: list[str] = []
    for revision in [head, *explicites, *(c.commit_id for c in commits[:scan_commits])]:
        if revision and revision not in revisions:
            revisions.append(revision)
    return revisions


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--date", required=True)
    parser.add_argument(
        "--revision", default="", help="révisions explicites, séparées par des virgules"
    )
    parser.add_argument("--scan-commits", type=int, default=30)
    parser.add_argument("--report", required=True, type=Path)
    args = parser.parse_args()

    token = os.environ.get("HF_TOKEN") or ""
    try:
        repo = _validate_repo(args.repo)
        day = _validate_date(args.date)
        if not token:
            raise ValueError("HF_TOKEN doit être défini")
        if args.scan_commits < 1:
            raise ValueError("--scan-commits doit être supérieur ou égal à 1")

        from huggingface_hub import HfApi

        api = HfApi(token=token)
        info = api.repo_info(repo_id=repo, repo_type="dataset", token=token)
        head = info.sha
        commits = list(api.list_repo_commits(repo_id=repo, repo_type="dataset", token=token))
        explicites = [item.strip() for item in args.revision.split(",") if item.strip()]
        revisions = _revisions_a_inspecter(head, explicites, commits, args.scan_commits)

        rapport = inventorier(api, repo, day, revisions, token)
        rapport["head"] = head
        rapport["commits"] = [
            {
                "revision": commit.commit_id,
                "created_at": commit.created_at.isoformat(),
                "title": commit.title,
            }
            for commit in commits
        ]
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(
            json.dumps(rapport, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        print(f"repo={repo} head={head} commits={len(commits)} date={day}")
        for commit in rapport["commits"][: args.scan_commits]:
            print(
                f"commit {commit['revision'][:12]} {commit['created_at']} {commit['title'][:70]!r}"
            )
        for entree in rapport["revisions"]:
            events = entree["analytics/events"]
            incidents = entree["analytics/incidents"]
            print(f"revision {entree['revision'][:12]} events={events} incidents={incidents}")
    except Exception as exc:
        print(f"Échec de l'inventaire : {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
