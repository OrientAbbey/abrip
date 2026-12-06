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

        # Extraction par colonnes : ~3 fois plus rapide que `iter_rows(named=True)`
        # sur les lignes retenues (profil O2).
        colonnes = frame.select(
            "prefix",
            "origin_asn",
            "baseline",
            "duration_us",
            "bucket",
            "following_bucket",
            "peers",
            "withdrawals",
        ).to_dict(as_series=False)

        events: list[Event] = []
        for prefix, asn, baseline, duration_us, start, following, peers, withdrawals in zip(
            colonnes["prefix"],
            colonnes["origin_asn"],
            colonnes["baseline"],
            colonnes["duration_us"],
            colonnes["bucket"],
            colonnes["following_bucket"],
            colonnes["peers"],
            colonnes["withdrawals"],
            strict=True,
        ):
            baseline = int(baseline)
            duration = duration_us / 60_000_000
            end = min(following, start + timedelta(minutes=max_duration))
            score = min(1.0, 0.35 + 0.5 * peers / min_peers)
            events.append(
                self.build_event(
                    context=context,
                    prefix=prefix,
                    asns=[int(asn)] if asn is not None else [],
                    first_seen=start,
                    last_seen=end,
                    score=score,
                    confidence=confidence_from_peers(peers),
                    evidence={
                        "window_minutes": window,
                        "withdrawals": withdrawals,
                        "baseline_withdrawals": baseline,
                        "peers": peers,
                        "duration_minutes": round(duration, 1),
                    },
                    explanation=(
                        f"Retraits massifs sur {prefix or 'un préfixe'} en {window} min "
                        f"({withdrawals} retraits, {peers} peers, "
                        f"contre {baseline} juste avant), puis retour à la normale "
                        f"en {duration:.0f} min."
                    ),
                )
            )
        return events
