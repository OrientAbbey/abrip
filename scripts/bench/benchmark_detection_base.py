"""Benchmark reproductible de la base d'annonces partagée (O1).

Sur des éléments BGP synthétiques déterministes, compare deux voies qui
produisent les mêmes agrégats par ``(préfixe, origine)`` :

- ``old`` : chaque détecteur refait sa propre agrégation (MOAS avec chemins,
  sous-préfixe, RPKI invalide, bogon) ;
- ``new`` : une base partagée construite une seule fois, plus l'échantillon de
  chemins de MOAS limité aux préfixes multi-origines.

Chaque variante tourne dans un sous-processus isolé : le pic RSS mesuré est
celui de la variante seule. Le script ne prétend pas mesurer la détection
complète (le churn horaire domine) mais le gain de l'agrégation d'annonces.

Usage :
    uv run --locked python scripts/bench/benchmark_detection_base.py --rows 2000000
"""

from __future__ import annotations

import argparse
import ctypes
import json
import platform
import statistics
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import polars as pl

from abrip.anomaly.base import DetectionContext

DAY = datetime(2026, 11, 20)
_BASE = datetime(2026, 11, 20)


def elements_synthetiques(rows: int) -> pl.DataFrame:
    """Éléments déterministes : préfixes répétés, 3 origines, 5 pairs, 4 collecteurs."""
    prefixes = max(1, rows // 20)
    index = [i % prefixes for i in range(rows)]
    return pl.DataFrame(
        {
            "ts": [_BASE + timedelta(seconds=i) for i in range(rows)],
            "collector": [f"rrc{19 + i % 4}" for i in range(rows)],
            "peer_asn": [174 + i % 5 for i in range(rows)],
            "elem_type": ["A"] * rows,
            "prefix": [f"10.{j // 256}.{j % 256}.0/24" for j in index],
            "origin_asn": [37100 + (i % 3 if index[i] % 7 == 0 else 0) for i in range(rows)],
            "as_path_dedup": [[3356, 174, 37100 + i % 3] for i in range(rows)],
            "as_path_len": [3] * rows,
        }
    )


def _ancienne_voie(context: DetectionContext) -> dict[str, float]:
    elements = context.elements.filter(
        (pl.col("elem_type") == "A") & pl.col("origin_asn").is_not_null()
    )
    durees: dict[str, float] = {}

    debut = time.perf_counter()
    multi = (
        elements.group_by("prefix")
        .agg(origin_count=pl.col("origin_asn").n_unique())
        .filter(pl.col("origin_count") > 1)
        .collect(engine="streaming")
    )
    frame = (
        elements.join(multi.lazy().select("prefix"), on="prefix", how="semi")
        .group_by(["prefix", "origin_asn"])
        .agg(
            peers=pl.col("peer_asn").n_unique(),
            collectors=pl.col("collector").unique(),
            first_seen=pl.col("ts").min(),
            last_seen=pl.col("ts").max(),
            announcements=pl.len(),
            paths=pl.col("as_path_dedup").unique().head(5),
        )
        .collect(engine="streaming")
    )
    durees["moas"] = time.perf_counter() - debut
    assert frame.height >= 0

    debut = time.perf_counter()
    frame = (
        context.elements.filter((pl.col("elem_type") == "A") & pl.col("origin_asn").is_not_null())
        .group_by(["prefix", "origin_asn"])
        .agg(
            peers=pl.col("peer_asn").n_unique(),
            collectors=pl.col("collector").unique(),
            first_seen=pl.col("ts").min(),
            last_seen=pl.col("ts").max(),
            announcements=pl.len(),
        )
        .collect(engine="streaming")
    )
    durees["subprefix"] = time.perf_counter() - debut
    assert frame.height >= 0

    debut = time.perf_counter()
    frame = (
        context.elements.filter((pl.col("elem_type") == "A") & pl.col("origin_asn").is_not_null())
        .group_by(["prefix", "origin_asn"])
        .agg(
            peers=pl.col("peer_asn").n_unique(),
            collectors=pl.col("collector").unique(),
            first_seen=pl.col("ts").min(),
            last_seen=pl.col("ts").max(),
        )
        .filter(pl.col("peers") >= 3)
        .collect(engine="streaming")
    )
    durees["rpki_invalid"] = time.perf_counter() - debut
    assert frame.height >= 0

    debut = time.perf_counter()
    frame = (
        context.elements.filter(pl.col("elem_type") == "A")
        .group_by(["prefix", "origin_asn"])
        .agg(
            peers=pl.col("peer_asn").n_unique(),
            first_seen=pl.col("ts").min(),
            last_seen=pl.col("ts").max(),
        )
        .collect(engine="streaming")
    )
    durees["bogon"] = time.perf_counter() - debut
    assert frame.height >= 0
    return durees


def _nouvelle_voie(context: DetectionContext) -> dict[str, float]:
    durees: dict[str, float] = {}
    debut = time.perf_counter()
    base = context.announcement_base()
    durees["base"] = time.perf_counter() - debut

    debut = time.perf_counter()
    multi = (
        base.filter(pl.col("origin_asn").is_not_null())
        .group_by("prefix")
        .agg(origin_count=pl.col("origin_asn").n_unique())
        .filter(pl.col("origin_count") > 1)
    )
    paths = (
        context.elements.filter((pl.col("elem_type") == "A") & (pl.col("origin_asn").is_not_null()))
        .join(multi.lazy().select("prefix"), on="prefix", how="semi")
        .group_by(["prefix", "origin_asn"])
        .agg(paths=pl.col("as_path_dedup").unique().head(5))
        .collect(engine="streaming")
    )
    durees["moas_chemins"] = time.perf_counter() - debut
    assert paths.height >= 0
    return durees


def _pic_rss() -> int:
    """Pic RSS du processus courant, en octets."""
    if sys.platform == "win32":

        class Compteur(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_ulong),
                ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        compteur = Compteur()
        compteur.cb = ctypes.sizeof(Compteur)
        kernel32 = ctypes.windll.kernel32
        # Sans `restype`, le pseudo-handle 64 bits serait tronqué en entier 32 bits.
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        handle = kernel32.GetCurrentProcess()
        kernel32.K32GetProcessMemoryInfo.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(Compteur),
            ctypes.c_ulong,
        ]
        kernel32.K32GetProcessMemoryInfo(handle, ctypes.byref(compteur), compteur.cb)
        return int(compteur.PeakWorkingSetSize)
    import resource

    facteur = 1024 if sys.platform.startswith("linux") else 1
    return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * facteur


def _une_variante(variante: str, rows: int) -> dict[str, Any]:
    context = DetectionContext(
        start=DAY.date(),
        end=DAY.date(),
        elements=elements_synthetiques(rows).lazy(),
    )
    durees = _ancienne_voie(context) if variante == "old" else _nouvelle_voie(context)
    return {
        "variante": variante,
        "rows": rows,
        "durees": durees,
        "total_secondes": round(sum(durees.values()), 3),
        "pic_rss_octets": _pic_rss(),
        "plateforme": platform.platform(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=2_000_000)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--variant", choices=("old", "new"), help="interne : sous-processus")
    parser.add_argument("--out", type=Path, default=Path("bench-o1.json"))
    args = parser.parse_args()

    if args.variant:
        print(json.dumps(_une_variante(args.variant, args.rows)))
        return 0

    mesures: dict[str, list[dict[str, Any]]] = {"old": [], "new": []}
    script = Path(__file__).resolve()
    for _ in range(args.repeats):
        for variante in ("old", "new"):
            sortie = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--variant",
                    variante,
                    "--rows",
                    str(args.rows),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            mesures[variante].append(json.loads(sortie.stdout.strip().splitlines()[-1]))

    rapport: dict[str, Any] = {"rows": args.rows, "repeats": args.repeats, "variantes": {}}
    for variante, lots in mesures.items():
        totaux = [lot["total_secondes"] for lot in lots]
        pics = [lot["pic_rss_octets"] for lot in lots]
        rapport["variantes"][variante] = {
            "total_secondes_median": round(statistics.median(totaux), 3),
            "pic_rss_median_octets": int(statistics.median(pics)),
            "detail": lots[0]["durees"],
        }
    ancien = rapport["variantes"]["old"]["total_secondes_median"]
    nouveau = rapport["variantes"]["new"]["total_secondes_median"]
    rapport["gain_temps"] = round(ancien / nouveau, 2) if nouveau else None
    ancien_rss = rapport["variantes"]["old"]["pic_rss_median_octets"]
    nouveau_rss = rapport["variantes"]["new"]["pic_rss_median_octets"]
    rapport["variation_rss"] = round(nouveau_rss / ancien_rss, 2) if ancien_rss else None

    args.out.write_text(json.dumps(rapport, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(rapport, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
