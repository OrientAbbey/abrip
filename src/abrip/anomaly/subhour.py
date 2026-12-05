"""Détecteur d'incidents courts : retrait massif puis retour rapide à la normale.

Les détecteurs historiques raisonnent par jour ; un incident de quelques
minutes peut disparaître dans un agrégat quotidien. Celui-ci travaille sur des
fenêtres glissantes de 15 minutes par défaut, avec comparaison à la fenêtre
précédente et exigence de rétablissement dans l'heure qui suit.
"""

from __future__ import annotations

from datetime import timedelta

import polars as pl

from abrip.anomaly.base import DetectionContext, Detector, confidence_from_peers
from abrip.models import Event


class SubHourWithdrawalDetector(Detector):
    name = "subhour_withdrawal"
    default_weight = 0.1

    def detect(self, context: DetectionContext) -> list[Event]:
        window = max(1, int(self.config.get("window_minutes", 15)))
        min_peers = max(2, int(self.config.get("min_peers", 6)))
        ratio = max(1.5, float(self.config.get("ratio", 3.0)))
        max_duration = max(window, int(self.config.get("max_duration_minutes", 60)))
        groupe = ["prefix", "origin_asn"]

        # La règle est une comparaison à la fenêtre précédente puis à la
        # suivante : deux décalages suffisent, et le filtre vectoriel ne garde
        # que les rares incidents. Le parcours Python ne sert plus qu'à
        # construire les événements retenus.
        frame = (
            context.elements.filter(pl.col("elem_type") == "W")
            .with_columns(pl.col("ts").dt.truncate(f"{window}m").alias("bucket"))
            .group_by([*groupe, "bucket"])
            .agg(
                pl.len().alias("withdrawals"),
                pl.col("peer_asn").n_unique().alias("peers"),
            )
            .sort([*groupe, "bucket"])
            .with_columns(pl.col("withdrawals").cast(pl.Int64))
            .with_columns(
                pl.col("withdrawals").shift(1).over(groupe).fill_null(0).alias("baseline"),
                pl.col("bucket").shift(-1).over(groupe).alias("following_bucket"),
                pl.col("withdrawals").shift(-1).over(groupe).alias("following_withdrawals"),
            )
            .with_columns(
                (pl.col("following_bucket") - pl.col("bucket"))
                .dt.total_microseconds()
                .alias("duration_us"),
            )
            .filter(
                (pl.col("peers") >= min_peers)
                & pl.col("following_bucket").is_not_null()
                & (
                    pl.col("withdrawals")
                    >= pl.max_horizontal(
                        pl.lit(min_peers, dtype=pl.Int64),
                        (pl.col("baseline") * ratio).cast(pl.Int64),
                    )
                )
                & (pl.col("duration_us") <= max_duration * 60_000_000)
                & (
                    pl.col("following_withdrawals")
                    <= pl.max_horizontal(pl.col("baseline"), pl.col("withdrawals") // 4)
                )
            )
            .collect(engine="streaming")
        )

        events: list[Event] = []
        for row in frame.iter_rows(named=True):
            prefix, asn = row["prefix"], row["origin_asn"]
            baseline = int(row["baseline"])
            duration = row["duration_us"] / 60_000_000
            start = row["bucket"]
            end = min(row["following_bucket"], start + timedelta(minutes=max_duration))
            score = min(1.0, 0.35 + 0.5 * row["peers"] / min_peers)
            events.append(
                self.build_event(
                    context=context,
                    prefix=prefix,
                    asns=[int(asn)] if asn is not None else [],
                    first_seen=start,
                    last_seen=end,
                    score=score,
                    confidence=confidence_from_peers(row["peers"]),
                    evidence={
                        "window_minutes": window,
                        "withdrawals": row["withdrawals"],
                        "baseline_withdrawals": baseline,
                        "peers": row["peers"],
                        "duration_minutes": round(duration, 1),
                    },
                    explanation=(
                        f"Retraits massifs sur {prefix or 'un préfixe'} en {window} min "
                        f"({row['withdrawals']} retraits, {row['peers']} peers, "
                        f"contre {baseline} juste avant), puis retour à la normale "
                        f"en {duration:.0f} min."
                    ),
                )
            )
        return events
