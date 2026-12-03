"""Exécute deux révisions de détection sur une même révision du dataset HF."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
from pathlib import Path

from huggingface_hub import HfApi, snapshot_download


def _clone_tree(source: Path, destination: Path) -> None:
    """Clone par liens physiques : peu d'espace, écritures atomiques isolées."""
    shutil.copytree(source, destination, copy_function=os.link)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--base-project", type=Path, required=True)
    parser.add_argument("--candidate-project", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    args = parser.parse_args()
    token = os.environ["HF_TOKEN"]
    work = args.work_dir.resolve()
    shared = work / "snapshot"
    base_data = work / "base-data"
    candidate_data = work / "candidate-data"
    work.mkdir(parents=True, exist_ok=True)

    revision = HfApi(token=token).dataset_info(args.repo).sha
    print(f"Snapshot Hugging Face figé : {revision}", flush=True)
    snapshot_download(
        repo_id=args.repo,
        repo_type="dataset",
        revision=revision,
        local_dir=str(shared),
        allow_patterns=[
            f"curated/bgp_elements/date={args.day}/collector=*/**",
            f"curated/rib_snapshots/date={args.day}/collector=*/**",
            "reference/**",
            "analytics/metric_coverage/**",
            "analytics/stable_pairs/**",
            "analytics/events/*.parquet",
            "analytics/incidents/*.parquet",
        ],
        token=token,
    )
    shutil.rmtree(shared / ".cache", ignore_errors=True)
    _clone_tree(shared, base_data)
    _clone_tree(shared, candidate_data)

    for label, project, data in (
        ("base", args.base_project.resolve(), base_data),
        ("candidate", args.candidate_project.resolve(), candidate_data),
    ):
        env = os.environ.copy()
        env["ABRIP_DATA_DIR"] = str(data)
        env["POLARS_OOC_MEMORY_BUDGET_MB"] = "1024"
        env["POLARS_MAX_THREADS"] = "4"
        env["POLARS_OOMKILL_THRESHOLD_FRACTION"] = "0.6"
        env["POLARS_OOC_LOG_METRICS"] = "1"
        env.pop("ABRIP_ALERTS__WEBHOOK_URL", None)
        print(f"Détection {label} ({project})", flush=True)
        subprocess.run(
            ["uv", "run", "--project", str(project), "--locked", "abrip", "detect", "run",
             "--from", args.day, "--to", args.day,
             "--detectors",
             "moas,subprefix,rpki_invalid,valley_free,churn_spike,visibility_drop,bogon"],
            check=True,
            env=env,
        )

    subprocess.run(
        ["uv", "run", "--project", str(args.candidate_project.resolve()), "--locked",
         "python", "scripts/deploy/compare_detection_outputs.py",
         "--reference", str(base_data), "--candidate", str(candidate_data)],
        check=True,
        cwd=args.candidate_project.resolve(),
    )


if __name__ == "__main__":
    main()
