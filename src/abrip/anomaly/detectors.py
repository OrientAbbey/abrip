"""Les sept détecteurs de la V1.

Principe commun, répété volontairement : aucun détecteur n'affirme qu'un
détournement a eu lieu. Chacun produit un **candidat** assorti des éléments qui
l'ont déclenché, pour qu'un ingénieur puisse trancher lui-même.
"""

from __future__ import annotations

import ipaddress
import os
import shutil
import tempfile
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import polars as pl

from abrip.anomaly.base import (
    DetectionContext,
    Detector,
    confidence_from_peers,
)
from abrip.etl.normalize import is_bogon_prefix, is_private_asn
from abrip.logging_conf import get_logger
from abrip.models import Confidence, Event, IrrStatus, RpkiStatus
from abrip.reference.anycast import is_anycast_candidate
from abrip.reference.relationships import valley_free_violation

log = get_logger(__name__)

_CHURN_INPUT_BATCH_ROWS = 500_000

# Cible de groupes (instantané, préfixe) par lot du détecteur de visibilité.
# Un lot trop gros fait dépasser le seuil d'abandon mémoire de Polars ; trop de
# lots multiplient les lectures du fichier projeté. 5 millions de groupes tient
# largement sous le seuil du runner tout en gardant un nombre de lots raisonnable.
_VISIBILITY_BUCKET_TARGET_GROUPS = 5_000_000
_VISIBILITY_MIN_BUCKETS = 4
_VISIBILITY_MAX_BUCKETS = 256


def _sql_path(path: Path) -> str:
    """Échappe un chemin pour une chaîne SQL DuckDB (les chemins Windows sont normalisés)."""
    return path.as_posix().replace("'", "''")


def _visibility_bucket_count(projected: pl.LazyFrame) -> int:
    """Dimensionne les lots à partir du nombre approximatif de groupes.

    ``approx_n_unique`` tient dans une mémoire constante : compter exactement les
    couples (instantané, préfixe) demanderait précisément la mémoire qu'on cherche
    à éviter.
    """
    counts = projected.select(
        pl.col("prefix").approx_n_unique().alias("prefixes"),
        pl.col("snapshot_ts").approx_n_unique().alias("snapshots"),
    ).collect(engine="streaming")
    prefixes = int(counts["prefixes"][0] or 0)
    snapshots = int(counts["snapshots"][0] or 0)
    groups = prefixes * snapshots
    if groups <= 0:
        return _VISIBILITY_MIN_BUCKETS
    buckets = (groups + _VISIBILITY_BUCKET_TARGET_GROUPS - 1) // _VISIBILITY_BUCKET_TARGET_GROUPS
    n_buckets = max(_VISIBILITY_MIN_BUCKETS, min(_VISIBILITY_MAX_BUCKETS, buckets))
    log.info(
        "visibilité: partitionnement par préfixe",
        extra={
            "event": "visibility_drop_partition",
            "prefixes": prefixes,
            "snapshots": snapshots,
            "estimated_groups": groups,
            "buckets": n_buckets,
        },
    )
    return n_buckets


def _partition_prefixes(source: Path, dest: Path, buckets: int) -> None:
    """Répartit la projection RIB en ``buckets`` fichiers par hash de préfixe.

    DuckDB écrit en flux et déborde sur disque : ce passage ne charge jamais la
    trame complète. Toutes les lignes d'un préfixe atterrissent dans le même lot,
    ce qui rend le calcul par lot exactement équivalent au calcul global.
    """
    import duckdb

    con = duckdb.connect()
    try:
        temp_dir = dest.parent / "duckdb-tmp"
        temp_dir.mkdir(parents=True, exist_ok=True)
        con.execute("SET memory_limit='2GB'")
        con.execute("SET threads=4")
        con.execute(f"SET temp_directory='{_sql_path(temp_dir)}'")
        con.execute(
            f"COPY (SELECT *, hash(prefix) % {buckets} AS bucket "
            f"FROM read_parquet('{_sql_path(source)}')) "
            f"TO '{_sql_path(dest)}' "
            "(FORMAT parquet, PARTITION_BY (bucket), OVERWRITE_OR_IGNORE)"
        )
    finally:
        con.close()


def _visibility_candidates(
    rib: pl.LazyFrame,
    per_snapshot_total: pl.DataFrame,
    gap_snapshots: set[Any],
    *,
    relative_drop: float,
    min_collectors: int,
    min_baseline: float,
) -> pl.DataFrame:
    """Calcule les candidats d'un lot de préfixes (code identique au calcul global)."""
    # Un même ASN peut alimenter plusieurs collecteurs : l'unité de comptage est
    # le couple (collecteur, peer), sinon le ratio est structurellement faux.
    seen = (
        rib.with_columns(
            (pl.col("collector").cast(pl.Utf8) + "/" + pl.col("peer_asn").cast(pl.Utf8)).alias(
                "vantage"
            )
        )
        .group_by(["snapshot_ts", "prefix"])
        .agg(
            peers_seeing=pl.col("vantage").n_unique(),
            collectors_seeing=pl.col("collector").n_unique(),
            origin_asn=pl.col("origin_asn").mode().first(),
        )
    )
    base = seen.join(per_snapshot_total.lazy(), on="snapshot_ts", how="left").with_columns(
        (pl.col("peers_seeing") / pl.col("peers_total")).alias("ratio")
    )
    total_rows = base.group_by("prefix").agg(total_rows=pl.len())
    usable = base.filter(~pl.col("snapshot_ts").is_in(gap_snapshots))
    stats = (
        usable.group_by("prefix")
        .agg(
            usable_rows=pl.len(),
            baseline=pl.col("ratio").median(),
        )
        .join(total_rows, on="prefix", how="inner")
        .filter((pl.col("usable_rows") >= 3) & (pl.col("baseline") >= min_baseline))
    )

    return (
        usable.join(stats, on="prefix", how="inner")
        .with_columns(pl.col("ratio").fill_null(0.0).alias("ratio_effective"))
        .filter(
            (pl.col("ratio_effective") < pl.col("baseline") * (1 - relative_drop))
            & ((pl.col("collectors_seeing") == 0) | (pl.col("collectors_seeing") >= min_collectors))
        )
        .with_columns(
            (1 - (pl.col("ratio_effective") / pl.col("baseline"))).alias("drop"),
            (pl.col("total_rows") - pl.col("usable_rows"))
            .cast(pl.Int64)
            .alias("excluded_gap_snapshots"),
        )
        .select(
            "prefix",
            "snapshot_ts",
            "peers_seeing",
            "collectors_seeing",
            "origin_asn",
            "ratio_effective",
            "baseline",
            "drop",
            "excluded_gap_snapshots",
        )
        .collect(engine="streaming")
    )


class MoasDetector(Detector):
    """Un même préfixe annoncé avec plusieurs AS d'origine sur la même fenêtre.

    Tous les MOAS ne sont pas suspects : l'anycast, le multihoming entre entités
    d'un même groupe et les relations client-fournisseur directes en produisent
    légitimement. Ces cas sont écartés avant de lever un candidat.
    """

    name = "moas"
    default_weight = 0.30

    def detect(self, context: DetectionContext) -> list[Event]:
        min_peers = int(self.config.get("min_peers_per_origin", 2))
        elements = context.elements.filter(
            (pl.col("elem_type") == "A") & pl.col("origin_asn").is_not_null()
        )

        # Première passe volontairement étroite : seuls les préfixes annoncés
        # par plusieurs origines peuvent produire un MOAS. Elle ne matérialise
        # ni chemins ni listes de collecteurs, alors que l'agrégation complète
        # sur toute la journée le faisait pour chaque couple (préfixe, origine),
        # y compris ceux qui seront écartés juste après.
        log.info(
            "moas: préfixes multi-origines démarré",
            extra={"event": "moas_multi_prefixes_started"},
        )
        multi = (
            elements.group_by("prefix")
            .agg(origin_count=pl.col("origin_asn").n_unique())
            .filter(pl.col("origin_count") > 1)
            .collect(engine="streaming")
        )
        log.info(
            "moas: préfixes multi-origines terminé (%d préfixes)",
            multi.height,
            extra={"event": "moas_multi_prefixes_finished", "prefixes": multi.height},
        )
        if multi.is_empty():
            return []

        # Seconde passe limitée aux préfixes retenus : les agrégations de
        # listes (chemins, collecteurs) ne portent plus que sur les couples qui
        # peuvent réellement devenir candidats. Le semi-joint filtre avant le
        # group_by, donc aucune ligne écartée n'est agrégée en mémoire.
        log.info(
            "moas: détail des couples démarré",
            extra={"event": "moas_details_started", "prefixes": multi.height},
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
                # Chemins distincts, pour le filtre anycast (L6, filtre 3) :
                # limité à quelques valeurs, la divergence se juge sur un
                # échantillon, pas sur l'exhaustivité.
                # L'ordre de `unique()` est celui de la référence : le trier
                # changeait l'échantillon, donc le verdict anycast, et faisait
                # disparaître deux détections (comparaison 2026-11-20).
                paths=pl.col("as_path_dedup").unique().head(5),
            )
            .collect(engine="streaming")
        )
        log.info(
            "moas: détail des couples terminé (%d couples)",
            frame.height,
            extra={"event": "moas_details_finished", "pairs": frame.height},
        )
        if frame.is_empty():
            return []

        events: list[Event] = []
        candidates = frame.join(multi, on="prefix", how="inner")
        # Diagnostic ciblé (comparaison de référence) : pour ces préfixes,
        # journaliser les origines agrégées et la décision prise pour chaque
        # challenger. Inactif par défaut.
        debug_prefixes = {
            item.strip()
            for item in os.environ.get("ABRIP_MOAS_DEBUG_PREFIXES", "").split(",")
            if item.strip()
        }

        for prefix, group in candidates.group_by("prefix"):
            prefix_str = prefix[0] if isinstance(prefix, tuple) else prefix
            # Départage déterministe : à nombre d'annonces égal, l'ordre de
            # `group_by`/`sort` n'est pas garanti et ferait changer l'origine
            # « habituelle » (donc l'`event_id`) d'un run à l'autre.
            rows = group.sort(
                ["announcements", "peers", "origin_asn"],
                descending=[True, True, False],
            ).to_dicts()
            incumbent = rows[0]
            if debug_prefixes and prefix_str in debug_prefixes:
                log.info(
                    "moas debug: %s origines=%s",
                    prefix_str,
                    sorted(
                        (int(r["origin_asn"]), int(r["announcements"]), int(r["peers"]))
                        for r in rows
                    ),
                    extra={"event": "moas_debug_rows", "prefix": prefix_str},
                )
            challengers = []
            for r in rows[1:]:
                if r["peers"] < min_peers:
                    if debug_prefixes and prefix_str in debug_prefixes:
                        log.info(
                            "moas debug: %s challenger AS%d écarté (pairs %d < %d)",
                            prefix_str,
                            int(r["origin_asn"]),
                            int(r["peers"]),
                            min_peers,
                            extra={"event": "moas_debug_reject", "prefix": prefix_str},
                        )
                    continue
                if self._legitimate(context, prefix_str, incumbent, r):
                    if debug_prefixes and prefix_str in debug_prefixes:
                        incumbent_origin = int(incumbent["origin_asn"])
                        challenger_origin = int(r["origin_asn"])
                        relation = (
                            context.relationships.get(incumbent_origin, challenger_origin).value
                            if context.relationships
                            else None
                        )
                        log.info(
                            "moas debug: %s challenger AS%d écarté (légitime: "
                            "même org=%s, relation=%s, anycast=%s, chemins inc=%s chal=%s)",
                            prefix_str,
                            challenger_origin,
                            context.same_organisation(incumbent_origin, challenger_origin),
                            relation,
                            is_anycast_candidate(
                                prefix_str,
                                incumbent.get("paths"),
                                r.get("paths"),
                                context.anycast_prefixes,
                                float(self.config.get("anycast_overlap_ceiling", 0.5)),
                            ),
                            incumbent.get("paths"),
                            r.get("paths"),
                            extra={"event": "moas_debug_reject", "prefix": prefix_str},
                        )
                    continue
                challengers.append(r)
            if not challengers:
                continue

            for challenger in challengers:
                origins = [int(incumbent["origin_asn"]), int(challenger["origin_asn"])]
                rpki_status = self._rpki(context, prefix_str, int(challenger["origin_asn"]))
                score = self._score(challenger, incumbent, rpki_status)
                collectors = sorted(set(challenger["collectors"]))
                events.append(
                    self.build_event(
                        context=context,
                        prefix=prefix_str,
                        asns=origins,
                        first_seen=challenger["first_seen"],
                        last_seen=challenger["last_seen"],
                        score=score,
                        confidence=confidence_from_peers(int(challenger["peers"]), len(collectors)),
                        collectors=collectors,
                        evidence={
                            "incumbent_origin": int(incumbent["origin_asn"]),
                            "incumbent_peers": int(incumbent["peers"]),
                            "incumbent_announcements": int(incumbent["announcements"]),
                            "competing_origin": int(challenger["origin_asn"]),
                            "competing_peers": int(challenger["peers"]),
                            "competing_announcements": int(challenger["announcements"]),
                            "rpki_status": rpki_status,
                            "collectors": collectors,
                        },
                        explanation=(
                            f"Le préfixe {prefix_str} est annoncé par AS{challenger['origin_asn']} "
                            f"alors que l'origine habituelle sur la fenêtre est "
                            f"AS{incumbent['origin_asn']}. Statut RPKI de l'origine concurrente : "
                            f"{rpki_status}. Candidat à investiguer, pas un détournement confirmé."
                        ),
                    )
                )
        return events

    def _legitimate(
        self, context: DetectionContext, prefix: str, incumbent: dict, challenger: dict
    ) -> bool:
        a, b = int(incumbent["origin_asn"]), int(challenger["origin_asn"])
        if self.config.get("ignore_same_organisation", True) and context.same_organisation(a, b):
            return True
        if self.config.get("ignore_direct_relationship", True) and context.relationships:
            from abrip.models import Relationship

            if context.relationships.get(a, b) is not Relationship.UNKNOWN:
                return True
        # L6 — une origine « concurrente » déjà présente de façon stable avant
        # la fenêtre de détection n'est pas nouvelle : c'est un multihoming
        # ancien que l'absence de donnée AS2Org ne permettait pas de distinguer
        # d'un détournement récent.
        if self.config.get("ignore_stable_origins", True) and context.is_stable_origin(prefix, b):
            return True
        # L4a — même logique que le détecteur de sous-préfixe : une origine
        # explicitement autorisée (ROA multi-origine, ou à défaut objet route
        # IRR cohérent) n'est pas un détournement, qu'un ROA existe ou non.
        if self.config.get("ignore_authorised_origins", True):
            if context.rpki is not None and context.rpki.validate(prefix, b) is RpkiStatus.VALID:
                return True
            if (
                (context.rpki is None or context.rpki.validate(prefix, b) is RpkiStatus.NOT_FOUND)
                and context.irr is not None
                and context.irr.validate(prefix, b) is IrrStatus.CONSISTENT
            ):
                return True
        # L6 — anycast : deux origines aux chemins très divergents, dont le
        # préfixe figure dans un catalogue public d'anycast connu, décrivent
        # une architecture multi-site normale, pas un détournement.
        return bool(
            self.config.get("ignore_known_anycast", True)
            and context.anycast_prefixes
            and is_anycast_candidate(
                prefix,
                incumbent.get("paths"),
                challenger.get("paths"),
                context.anycast_prefixes,
                float(self.config.get("anycast_overlap_ceiling", 0.5)),
            )
        )

    @staticmethod
    def _rpki(context: DetectionContext, prefix: str, asn: int) -> str:
        if context.rpki is None:
            return RpkiStatus.NOT_FOUND.value
        return context.rpki.validate(prefix, asn).value

    @staticmethod
    def _score(challenger: dict, incumbent: dict, rpki_status: str) -> float:
        base = 0.45
        if rpki_status == RpkiStatus.INVALID.value:
            base += 0.35
        elif rpki_status == RpkiStatus.VALID.value:
            base -= 0.25
        base += min(0.15, int(challenger["peers"]) * 0.03)
        if int(challenger["announcements"]) < int(incumbent["announcements"]) * 0.1:
            base += 0.05  # origine marginale et soudaine
        return base


class SubprefixDetector(Detector):
    """Annonce d'un préfixe plus spécifique par un AS non autorisé par le ROA couvrant.

    C'est la forme de détournement la plus efficace, puisque la route la plus
    spécifique l'emporte toujours sur la route couvrante.
    """

    name = "subprefix"
    default_weight = 0.25

    def detect(self, context: DetectionContext) -> list[Event]:
        if context.rpki is None:
            return []
        min_extra = int(self.config.get("min_extra_specificity", 1))
        use_irr = bool(self.config.get("use_irr_fallback", True))

        frame = (
            context.elements.filter(
                (pl.col("elem_type") == "A") & pl.col("origin_asn").is_not_null()
            )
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

        events: list[Event] = []
        for row in frame.iter_rows(named=True):
            prefix, origin = row["prefix"], int(row["origin_asn"])
            covering = context.rpki.covering_roas(prefix)

            if not covering:
                # L4a — RPKI muet (`not-found`, majoritaire en zone AFRINIC) :
                # on consulte le référentiel IRR de repli avant de renoncer.
                # C'est un second avis déclaratif, pas une preuve, d'où un
                # score sensiblement plus prudent que la branche RPKI ci-dessous.
                if use_irr and context.irr is not None:
                    event = self._irr_fallback(context, prefix, origin, row)
                    if event:
                        events.append(event)
                continue

            try:
                length = ipaddress.ip_network(prefix, strict=False).prefixlen
            except ValueError:
                continue

            # Une annonce validee par un ROA n'est jamais un detournement de sous-prefixe.
            if context.rpki.validate(prefix, origin) is RpkiStatus.VALID:
                continue
            violating = [
                (roa_prefix, roa_asn, max_len)
                for roa_prefix, roa_asn, max_len in covering
                if length > max_len
                and length - ipaddress.ip_network(roa_prefix).prefixlen >= min_extra
            ]
            if not violating:
                continue

            roa_prefix, roa_asn, max_len = violating[0]
            collectors = sorted(set(row["collectors"]))
            events.append(
                self.build_event(
                    context=context,
                    prefix=prefix,
                    asns=[origin, roa_asn],
                    first_seen=row["first_seen"],
                    last_seen=row["last_seen"],
                    score=0.6 + min(0.25, int(row["peers"]) * 0.05),
                    confidence=confidence_from_peers(int(row["peers"]), len(collectors)),
                    collectors=collectors,
                    evidence={
                        "covering_prefix": roa_prefix,
                        "roa_asn": roa_asn,
                        "roa_max_len": max_len,
                        "observed_prefix_len": length,
                        "announcing_asn": origin,
                        "peers": int(row["peers"]),
                        "source": "rpki",
                    },
                    explanation=(
                        f"{prefix} est plus spécifique que le ROA couvrant {roa_prefix} "
                        f"(maxLength {max_len}, AS autorisé {roa_asn}) et est annoncé par "
                        f"AS{origin}. Un préfixe plus spécifique attire le trafic : à vérifier "
                        f"en priorité."
                    ),
                )
            )
        return events

    def _irr_fallback(
        self, context: DetectionContext, prefix: str, origin: int, row: dict[str, Any]
    ) -> Event | None:
        from abrip.models import IrrStatus

        covering = context.irr.covering_routes(prefix)
        if not covering:
            return None
        try:
            length = ipaddress.ip_network(prefix, strict=False).prefixlen
        except ValueError:
            return None
        min_extra = int(self.config.get("min_extra_specificity", 1))
        violating = [
            (route, asn, source)
            for route, asn, source in covering
            if length > ipaddress.ip_network(route, strict=False).prefixlen
            and origin != asn
            and length - ipaddress.ip_network(route, strict=False).prefixlen >= min_extra
        ]
        if not violating:
            return None
        route, declared_asn, source = violating[0]
        collectors = sorted(set(row["collectors"]))
        return self.build_event(
            context=context,
            prefix=prefix,
            asns=[origin, declared_asn],
            first_seen=row["first_seen"],
            last_seen=row["last_seen"],
            # Score plus prudent qu'en présence d'un ROA : l'IRR est déclaratif,
            # non signé, parfois périmé — un accord de confiance moindre.
            score=0.4 + min(0.15, int(row["peers"]) * 0.03),
            confidence=confidence_from_peers(int(row["peers"]), len(collectors)),
            collectors=collectors,
            evidence={
                "covering_route": route,
                "irr_asn": declared_asn,
                "irr_source": source,
                "observed_prefix_len": length,
                "announcing_asn": origin,
                "peers": int(row["peers"]),
                "source": "irr",
                "irr_status": IrrStatus.INCONSISTENT.value,
            },
            explanation=(
                f"{prefix} est plus spécifique qu'un objet route IRR ({route}, AS{declared_asn}, "
                f"source {source}) et est annoncé par AS{origin}. Aucun ROA ne couvre ce "
                f"préfixe : ce signal s'appuie sur l'IRR, déclaratif et non signé — "
                f"une confirmation directe auprès de l'opérateur reste nécessaire."
            ),
        )


class RpkiInvalidDetector(Detector):
    """Annonces dont la validation d'origine est ``invalid``, vues par plusieurs peers."""

    name = "rpki_invalid"
    default_weight = 0.20

    def detect(self, context: DetectionContext) -> list[Event]:
        if context.rpki is None:
            return []
        min_peers = int(self.config.get("min_peers", 3))

        frame = (
            context.elements.filter(
                (pl.col("elem_type") == "A") & pl.col("origin_asn").is_not_null()
            )
            .group_by(["prefix", "origin_asn"])
            .agg(
                peers=pl.col("peer_asn").n_unique(),
                collectors=pl.col("collector").unique(),
                first_seen=pl.col("ts").min(),
                last_seen=pl.col("ts").max(),
            )
            .filter(pl.col("peers") >= min_peers)
            .collect(engine="streaming")
        )

        events: list[Event] = []
        for row in frame.iter_rows(named=True):
            origin = int(row["origin_asn"])
            if context.rpki.validate(row["prefix"], origin) is not RpkiStatus.INVALID:
                continue
            authorised = sorted(context.rpki.authorised_asns(row["prefix"]))
            collectors = sorted(set(row["collectors"]))
            events.append(
                self.build_event(
                    context=context,
                    prefix=row["prefix"],
                    asns=[origin, *authorised[:3]],
                    first_seen=row["first_seen"],
                    last_seen=row["last_seen"],
                    score=0.45 + min(0.2, int(row["peers"]) * 0.02),
                    confidence=confidence_from_peers(int(row["peers"]), len(collectors)),
                    collectors=collectors,
                    evidence={
                        "authorised_asns": authorised,
                        "observed_origin": origin,
                        "peers": int(row["peers"]),
                    },
                    explanation=(
                        f"{row['prefix']} est annoncé par AS{origin} alors que le ROA autorise "
                        f"{', '.join('AS' + str(a) for a in authorised) or 'aucun de ces AS'}. "
                        f"Peut aussi résulter d'un ROA obsolète : à confronter au détenteur."
                    ),
                )
            )
        return events


class ValleyFreeDetector(Detector):
    """Chemins violant le modèle valley-free — signature d'une fuite de routes."""

    name = "valley_free"
    default_weight = 0.15

    def detect(self, context: DetectionContext) -> list[Event]:
        if context.relationships is None or len(context.relationships) == 0:
            return []
        min_peers = int(self.config.get("min_peers", 2))
        relations = context.relationships

        base = context.elements.filter(
            (pl.col("elem_type") == "A") & (pl.col("as_path_len") >= 3)
        ).select(["prefix", "as_path_dedup", "peer_asn", "collector", "ts"])

        # Première passe : classifier chaque chemin **distinct** (quelques
        # dizaines de milliers), pas chaque couple (préfixe, chemin) (des
        # millions). L'agrégation complète ne porte ensuite que sur les rares
        # chemins fautifs, ce qui évite le dépassement mémoire observé en
        # production une fois les relations AS disponibles.
        chemins = (
            base.select(pl.col("as_path_dedup").alias("chemin"))
            .unique()
            .collect(engine="streaming")
            .get_column("chemin")
            .to_list()
        )
        positions: dict[tuple[int, ...], int] = {}
        for chemin in chemins:
            position = valley_free_violation(list(chemin), relations)
            if position is not None:
                positions[tuple(chemin)] = position
        log.info(
            "valley_free: chemins distincts=%d fautifs=%d",
            len(chemins),
            len(positions),
            extra={
                "event": "valley_free_paths_classified",
                "distinct_paths": len(chemins),
                "violating_paths": len(positions),
            },
        )
        if not positions:
            return []

        fautifs = pl.DataFrame(
            {"as_path_dedup": [list(chemin) for chemin in positions]},
            schema={"as_path_dedup": base.collect_schema()["as_path_dedup"]},
        )
        frame = (
            base.join(fautifs.lazy(), on="as_path_dedup", how="semi")
            .with_columns(
                pl.col("as_path_dedup").cast(pl.List(pl.Utf8)).list.join(" ").alias("path_str")
            )
            .group_by(["prefix", "path_str"])
            .agg(
                peers=pl.col("peer_asn").n_unique(),
                collectors=pl.col("collector").unique(),
                first_seen=pl.col("ts").min(),
                last_seen=pl.col("ts").max(),
                announcements=pl.len(),
            )
            .collect(engine="streaming")
        )

        # Chaque peer voit un chemin different (son propre ASN en tete) : regrouper
        # par chemin ferait compter 1 peer par violation. On agrege donc par
        # (prefixe, AS fuiteur presume), ce qui reflete l'incident reel.
        grouped: dict[tuple[str, int], dict[str, Any]] = {}
        for row in frame.iter_rows(named=True):
            path = [int(a) for a in row["path_str"].split() if a.isdigit()]
            position = positions[tuple(path)]
            key = (row["prefix"], path[position])
            bucket = grouped.setdefault(
                key,
                {
                    "paths": [],
                    "peers": 0,
                    "collectors": set(),
                    "first_seen": row["first_seen"],
                    "last_seen": row["last_seen"],
                    "violation_index": position,
                },
            )
            bucket["paths"].append(path)
            bucket["peers"] += int(row["peers"])
            bucket["collectors"].update(row["collectors"])
            bucket["first_seen"] = min(bucket["first_seen"], row["first_seen"])
            bucket["last_seen"] = max(bucket["last_seen"], row["last_seen"])

        events: list[Event] = []
        min_sources_critical = int(self.config.get("min_sources_for_critical", 2))
        for (prefix_str, leaker), bucket in grouped.items():
            if bucket["peers"] < min_peers:
                continue
            row = {
                "prefix": prefix_str,
                "peers": bucket["peers"],
                "collectors": bucket["collectors"],
                "first_seen": bucket["first_seen"],
                "last_seen": bucket["last_seen"],
            }
            path = bucket["paths"][0]
            position = bucket["violation_index"]
            collectors = sorted(bucket["collectors"])

            # L3 — une relation CAIDA seule (inférée) ne doit pas à elle seule
            # justifier une alerte critique. Confirmée par PeeringDB ou l'IRR,
            # elle le peut. Voir ADR 0003 et docs/limites-et-remediations.md.
            link_sources: frozenset[str] = frozenset({"caida"})
            if position + 1 < len(path):
                link_sources = context.relationships.sources(path[position], path[position + 1])
            score = 0.4 + min(0.2, int(row["peers"]) * 0.04)
            capped = len(link_sources) < min_sources_critical
            if capped:
                score = min(score, 0.55)
            events.append(
                self.build_event(
                    context=context,
                    prefix=row["prefix"],
                    asns=[leaker],
                    first_seen=row["first_seen"],
                    last_seen=row["last_seen"],
                    score=score,
                    confidence=confidence_from_peers(int(row["peers"]), len(collectors)),
                    collectors=collectors,
                    evidence={
                        "as_path": path,
                        "violation_index": position,
                        "suspected_leaker": leaker,
                        "peers": int(row["peers"]),
                        "relationship_source": "caida-inferred",
                        "corroborating_sources": sorted(link_sources),
                        "severity_capped": capped,
                    },
                    explanation=(
                        f"Le chemin {' '.join(str(a) for a in path)} pour {row['prefix']} viole "
                        f"le modèle valley-free au niveau d'AS{leaker}, qui semble réannoncer une "
                        f"route apprise d'un transitaire ou d'un pair. "
                        + (
                            f"Relation corroborée par {', '.join(sorted(link_sources))} : "
                            f"lecture jugée fiable."
                            if not capped
                            else "Relation connue de CAIDA seul (inférée, non déclarée) : "
                            "cette lecture peut être erronée, sévérité plafonnée en conséquence."
                        )
                    ),
                )
            )
        return events


class ChurnSpikeDetector(Detector):
    """Pic de churn au-delà d'un seuil de score z robuste (médiane + MAD)."""

    name = "churn_spike"
    default_weight = 0.05

    def detect(self, context: DetectionContext) -> list[Event]:
        threshold = float(self.config.get("mad_threshold", 6.0))
        minimum = int(self.config.get("min_absolute_updates", 50))

        with tempfile.TemporaryDirectory(prefix="abrip-churn-") as temporary:
            merged = self._merge_by_window(context, Path(temporary))
            if merged is None:
                return []

            # Le score z robuste est calculé par préfixe sans matérialiser les
            # dizaines de millions de fenêtres : deux agrégations bornées
            # produisent médiane, MAD, écart-type et nombre de fenêtres par
            # préfixe, puis un scan filtré ne conserve que les rares fenêtres
            # au-dessus du seuil. Les formules reproduisent exactement
            # ``robust_zscore`` : médiane + 1,4826 x MAD, repli sur l'écart-type
            # quand le MAD est nul, et 0 pour une série vide ou constante.
            scored = self._score_windows(merged, threshold=threshold, minimum=minimum)
            scored_path = Path(temporary) / "scored.parquet"
            scored.write_parquet(scored_path)
            del scored

            events: list[Event] = []
            for batch in pl.scan_parquet(str(scored_path)).collect_batches(engine="streaming"):
                for row in batch.iter_rows(named=True):
                    z = float(row["_z"])
                    median = float(cast(Any, row["_median"]) or 0.0)
                    collectors = sorted(set(row["collectors"]))
                    origin = int(row["origin_asn"]) if row["origin_asn"] is not None else None
                    events.append(
                        self.build_event(
                            context=context,
                            prefix=row["prefix"],
                            asns=[origin] if origin else [],
                            first_seen=row["window_start"],
                            last_seen=row["window_start"] + timedelta(hours=1),
                            score=min(0.75, 0.25 + z / 40),
                            confidence=confidence_from_peers(int(row["peers"]), len(collectors)),
                            collectors=collectors,
                            evidence={
                                "updates_observed": int(row["updates"]),
                                "withdrawals": int(row["withdrawals"]),
                                "baseline_median": median,
                                "robust_zscore": round(z, 2),
                                "threshold": threshold,
                                "window": "1h",
                            },
                            explanation=(
                                f"{row['prefix']} a généré {row['updates']} messages sur une heure, "
                                f"contre une médiane de {median:.0f} sur la fenêtre analysée "
                                f"(score z robuste {z:.1f}). Instabilité à corréler avec un "
                                f"événement réseau."
                            ),
                        )
                    )
            return events

    @staticmethod
    def _aggregate_by_collector(context: DetectionContext) -> pl.DataFrame:
        """Recompose les fenêtres (préfixe, heure) à partir des agrégats par lot.

        Point d'entrée conservé pour les tests d'équivalence. La détection
        utilise directement ``_merge_by_window`` afin de scorer sans
        matérialiser la trame complète.
        """
        with tempfile.TemporaryDirectory(prefix="abrip-churn-") as temporary:
            merged = ChurnSpikeDetector._merge_by_window(context, Path(temporary))
            if merged is None:
                return pl.DataFrame()
            return pl.read_parquet(merged)

    @staticmethod
    def _merge_by_window(context: DetectionContext, root: Path) -> str | None:
        """Agrège le churn par lots puis fusionne fenêtre par fenêtre.

        Les lots d'entrée sont écrits dans des répertoires ``window=...`` : une
        fenêtre horaire ne contient qu'une fraction bornée des couples
        (préfixe, heure). La fusion finale ne maintient donc jamais l'état des
        dizaines de millions de lignes intermédiaires en mémoire. Les valeurs
        restent additives ; les pairs sont dédoublonnés après union des listes
        par collecteur et le mode d'origine est recomposé à partir des comptes
        par origine.

        Retourne le motif des fichiers fusionnés, ou ``None`` si aucune
        fenêtre n'a été produite.
        """
        base = context.elements.filter(pl.col("elem_type") != "R").with_columns(
            pl.col("ts").dt.truncate("1h").alias("window_start")
        )
        collectors = (
            base.select("collector")
            .unique()
            .collect(engine="streaming")
            .get_column("collector")
            .to_list()
        )
        log.info(
            "churn: collecteurs identifiés (%d)",
            len(collectors),
            extra={"event": "churn_collectors_identified", "collectors": len(collectors)},
        )
        if not collectors:
            return None

        main_root = root / "main"
        origin_root = root / "origin"
        merged_root = root / "merged"
        for directory in (main_root, origin_root, merged_root):
            directory.mkdir(parents=True, exist_ok=True)

        for collector in collectors:
            log.info(
                "churn: agrégation principale démarrée: %s",
                collector,
                extra={
                    "event": "churn_collector_aggregation_started",
                    "collector": collector,
                },
            )
            collector_main_rows = 0
            collector_origin_rows = 0
            log.info(
                "churn: comptes d'origines démarrés: %s",
                collector,
                extra={
                    "event": "churn_origin_counts_started",
                    "collector": collector,
                },
            )
            collector_base = base.filter(pl.col("collector") == collector).select(
                ["prefix", "window_start", "peer_asn", "elem_type", "origin_asn"]
            )
            for batch_number, batch in enumerate(
                collector_base.collect_batches(
                    chunk_size=_CHURN_INPUT_BATCH_ROWS,
                    maintain_order=False,
                    engine="streaming",
                )
            ):
                log.info(
                    "churn: lot démarré: %s/%d",
                    collector,
                    batch_number,
                    extra={
                        "event": "churn_collector_bucket_started",
                        "collector": collector,
                        "bucket": batch_number,
                    },
                )
                partial = (
                    batch.lazy()
                    .group_by(["prefix", "window_start"])
                    .agg(
                        updates=pl.len(),
                        _peer_asns=pl.col("peer_asn").drop_nulls().unique(),
                        withdrawals=(pl.col("elem_type") == "W").sum(),
                    )
                    .collect(engine="streaming")
                    .with_columns(pl.lit(collector).alias("collector"))
                )
                if not partial.is_empty():
                    ChurnSpikeDetector._write_window_partitions(
                        partial, main_root, f"{collector}-{batch_number:05d}"
                    )
                    collector_main_rows += partial.height
                del partial

                origin_partial = (
                    batch.lazy()
                    .filter(pl.col("origin_asn").is_not_null())
                    .group_by(["prefix", "window_start", "origin_asn"])
                    .agg(_origin_count=pl.len())
                    .collect(engine="streaming")
                )
                if not origin_partial.is_empty():
                    ChurnSpikeDetector._write_window_partitions(
                        origin_partial, origin_root, f"{collector}-{batch_number:05d}"
                    )
                    collector_origin_rows += origin_partial.height
                del origin_partial
                log.info(
                    "churn: lot terminé: %s/%d (%d fenêtres, %d origines)",
                    collector,
                    batch_number,
                    collector_main_rows,
                    collector_origin_rows,
                    extra={
                        "event": "churn_collector_bucket_finished",
                        "collector": collector,
                        "bucket": batch_number,
                        "windows": collector_main_rows,
                        "origins": collector_origin_rows,
                    },
                )
            log.info(
                "churn: agrégation principale terminée: %s (%d fenêtres)",
                collector,
                collector_main_rows,
                extra={
                    "event": "churn_collector_aggregation_finished",
                    "collector": collector,
                    "windows": collector_main_rows,
                },
            )
            log.info(
                "churn: comptes d'origines terminés: %s (%d lignes)",
                collector,
                collector_origin_rows,
                extra={
                    "event": "churn_origin_counts_finished",
                    "collector": collector,
                    "rows": collector_origin_rows,
                },
            )

        log.info(
            "churn: fusion des agrégations démarrée",
            extra={"event": "churn_partial_merge_started"},
        )
        merged_windows = 0
        window_directories = sorted(main_root.glob("window=*"))
        for index, window_directory in enumerate(window_directories):
            partial_files = len(list(window_directory.glob("*.parquet")))
            log.info(
                "churn: fusion fenêtre démarrée: %d/%d %s (%d fichiers)",
                index + 1,
                len(window_directories),
                window_directory.name,
                partial_files,
                extra={
                    "event": "churn_window_merge_started",
                    "window": window_directory.name,
                    "index": index + 1,
                    "windows": len(window_directories),
                    "files": partial_files,
                },
            )
            frame = (
                pl.scan_parquet(str(window_directory / "*.parquet"))
                .group_by(["prefix", "window_start"])
                .agg(
                    updates=pl.col("updates").sum(),
                    peers=pl.col("_peer_asns").explode().explode().n_unique(),
                    collectors=pl.col("collector").unique(),
                    withdrawals=pl.col("withdrawals").sum(),
                )
                .collect(engine="streaming")
            )
            origin_directory = origin_root / window_directory.name
            if origin_directory.exists():
                origins = (
                    pl.scan_parquet(str(origin_directory / "*.parquet"))
                    .group_by(["prefix", "window_start", "origin_asn"])
                    .agg(_origin_count=pl.col("_origin_count").sum())
                    .sort(
                        ["prefix", "window_start", "_origin_count", "origin_asn"],
                        descending=[False, False, True, False],
                    )
                    .group_by(["prefix", "window_start"], maintain_order=True)
                    .agg(origin_asn=pl.col("origin_asn").first())
                    .collect(engine="streaming")
                    .with_columns(pl.col("origin_asn").cast(pl.Int64))
                )
            else:
                origins = (
                    frame.select(["prefix", "window_start"])
                    .head(0)
                    .with_columns(pl.lit(None, dtype=pl.Int64).alias("origin_asn"))
                )
            result = frame.join(origins, on=["prefix", "window_start"], how="left")
            result.write_parquet(merged_root / f"{window_directory.name}.parquet")
            merged_windows += result.height
            log.info(
                "churn: fusion fenêtre terminée: %d/%d %s (%d fenêtres)",
                index + 1,
                len(window_directories),
                window_directory.name,
                result.height,
                extra={
                    "event": "churn_window_merge_finished",
                    "window": window_directory.name,
                    "index": index + 1,
                    "windows": len(window_directories),
                    "rows": result.height,
                },
            )
            del frame, origins, result
            # Les agrégats de la fenêtre sont désormais fusionnés : libérer le
            # disque avant de traiter la fenêtre suivante.
            shutil.rmtree(window_directory, ignore_errors=True)
            shutil.rmtree(origin_directory, ignore_errors=True)

        log.info(
            "churn: fusion des agrégations terminée (%d fenêtres)",
            merged_windows,
            extra={"event": "churn_partial_merge_finished", "windows": merged_windows},
        )
        if merged_windows == 0:
            return None
        return str(merged_root / "*.parquet")

    @staticmethod
    def _write_window_partitions(frame: pl.DataFrame, root: Path, name: str) -> None:
        """Écrit chaque fenêtre horaire dans son propre répertoire."""
        for key, part in frame.partition_by(
            "window_start", as_dict=True, maintain_order=True
        ).items():
            window = key[0]
            label = "null" if window is None else f"{window:%Y%m%dT%H%M%S}"
            directory = root / f"window={label}"
            directory.mkdir(parents=True, exist_ok=True)
            part.write_parquet(directory / f"{name}.parquet")

    @staticmethod
    def _score_windows(pattern: str, *, threshold: float, minimum: int) -> pl.DataFrame:
        """Applique le score z robuste sans matérialiser toutes les fenêtres.

        Deux agrégations par préfixe produisent la médiane, le MAD et l'écart
        type ; le scan final joint ces statistiques et filtre au fil de l'eau,
        donc seules les fenêtres retenues sont conservées en mémoire.
        """
        windows = pl.scan_parquet(pattern)
        log.info(
            "churn: statistiques par préfixe démarrées",
            extra={"event": "churn_score_stats_started"},
        )
        stats = (
            windows.group_by("prefix")
            .agg(
                _median=pl.col("updates").cast(pl.Float64).median(),
                _std=pl.col("updates").cast(pl.Float64).std(),
                _windows=pl.len(),
            )
            .collect(engine="streaming")
        )
        log.info(
            "churn: statistiques par préfixe terminées (%d préfixes)",
            stats.height,
            extra={"event": "churn_score_stats_finished", "prefixes": stats.height},
        )
        log.info(
            "churn: MAD par préfixe démarré",
            extra={"event": "churn_score_mad_started"},
        )
        deviations = (
            windows.select(["prefix", "updates"])
            .join(stats.lazy().select(["prefix", "_median"]), on="prefix", how="left")
            .with_columns(
                (pl.col("updates").cast(pl.Float64) - pl.col("_median")).abs().alias("_deviation")
            )
            .group_by("prefix")
            .agg(_mad=pl.col("_deviation").median())
            .collect(engine="streaming")
        )
        log.info(
            "churn: MAD par préfixe terminé",
            extra={"event": "churn_score_mad_finished"},
        )
        stats = stats.join(deviations, on="prefix", how="left")
        log.info(
            "churn: filtre des scores démarré",
            extra={"event": "churn_score_filter_started"},
        )
        scored = (
            windows.join(stats.lazy(), on="prefix", how="left")
            .with_columns(pl.col("updates").cast(pl.Float64).alias("_updates"))
            .with_columns(
                pl.when(pl.col("_mad").is_not_null() & (pl.col("_mad") != 0))
                .then((pl.col("_updates") - pl.col("_median")) / (1.4826 * pl.col("_mad")))
                .when(pl.col("_std").is_not_null() & (pl.col("_std") != 0))
                .then((pl.col("_updates") - pl.col("_median")) / pl.col("_std"))
                .otherwise(0.0)
                .alias("_z")
            )
            .filter(
                (pl.col("_windows") >= 6)
                & (pl.col("_z") >= threshold)
                & (pl.col("updates") >= minimum)
            )
            .collect(engine="streaming")
        )
        log.info(
            "churn: filtre des scores terminé (%d fenêtres retenues)",
            scored.height,
            extra={"event": "churn_score_filter_finished", "windows": scored.height},
        )
        return scored


class VisibilityDropDetector(Detector):
    """Chute de la proportion de peers voyant un préfixe, corroborée par plusieurs collecteurs."""

    name = "visibility_drop"
    default_weight = 0.05

    def detect(self, context: DetectionContext) -> list[Event]:
        if context.rib is None:
            return []
        relative_drop = float(self.config.get("relative_drop", 0.40))
        min_collectors = int(self.config.get("min_collectors", 2))
        min_baseline = float(self.config.get("min_baseline_ratio", 0.30))

        # L7 — un collecteur qui cesse de rapporter (panne de collecte, écart
        # d'ingestion) ne doit pas être confondu avec une vraie perte de
        # visibilité du préfixe : on l'exclut du dénominateur plutôt que de
        # laisser son absence faire chuter artificiellement le ratio.
        rib = self._active_rib(context)

        totals = rib.group_by(["snapshot_ts", "collector"]).agg(
            peers_total=pl.col("peer_asn").n_unique()
        )
        per_snapshot_total = (
            totals.group_by("snapshot_ts")
            .agg(
                peers_total=pl.col("peers_total").sum(),
                collectors_active=pl.col("collector").n_unique(),
            )
            .collect(engine="streaming")
        )

        if per_snapshot_total.is_empty():
            return []
        # Nombre de collecteurs attendus : le maximum observé sur la fenêtre.
        # Un instantané qui en réunit moins a un dénominateur structurellement
        # réduit — il ne doit ni fonder la référence, ni être jugé en baisse.
        expected_collectors = int(cast(Any, per_snapshot_total["collectors_active"].max()) or 0)
        gap_snapshots = set(
            per_snapshot_total.filter(pl.col("collectors_active") < expected_collectors)
            .get_column("snapshot_ts")
            .to_list()
        )

        # Le produit (instantané x préfixe) atteint des centaines de millions de
        # lignes sur une journée réelle. Un group_by unique de cette taille
        # dépasse la mémoire du runner même avec le moteur streaming de Polars.
        # On matérialise donc une projection compacte, puis on la partitionne par
        # préfixe : chaque préfixe reste entièrement dans un seul lot, donc les
        # agrégats par préfixe (comptes, médiane, mode) sont identiques au calcul
        # global. On ne matérialise que les lignes candidates de chaque lot.
        workdir = Path(tempfile.mkdtemp(prefix="abrip-visibility-"))
        try:
            projected_path = workdir / "rib.parquet"
            rib.select("snapshot_ts", "collector", "peer_asn", "prefix", "origin_asn").sink_parquet(
                projected_path
            )
            projected = pl.scan_parquet(projected_path)
            n_buckets = _visibility_bucket_count(projected)
            buckets_dir = workdir / "buckets"
            _partition_prefixes(projected_path, buckets_dir, n_buckets)

            candidate_parts: list[pl.DataFrame] = []
            collectors_by_key: dict[tuple[Any, Any], list[str]] = {}
            for bucket in range(n_buckets):
                files = sorted((buckets_dir / f"bucket={bucket}").glob("*.parquet"))
                if not files:
                    continue
                bucket_rib = pl.scan_parquet([str(path) for path in files])
                part = _visibility_candidates(
                    bucket_rib,
                    per_snapshot_total,
                    gap_snapshots,
                    relative_drop=relative_drop,
                    min_collectors=min_collectors,
                    min_baseline=min_baseline,
                )
                if part.is_empty():
                    continue
                candidate_parts.append(part)

                # Récupérer les collecteurs seulement pour les clés candidates :
                # une jointure semi évite de construire des listes ``is_in``
                # gigantesques.
                keys = part.select("snapshot_ts", "prefix").unique()
                collector_rows = (
                    bucket_rib.join(keys.lazy(), on=["snapshot_ts", "prefix"], how="semi")
                    .group_by(["snapshot_ts", "prefix"])
                    .agg(collectors=pl.col("collector").unique())
                    .collect(engine="streaming")
                )
                for row in collector_rows.iter_rows(named=True):
                    collectors_by_key[(row["snapshot_ts"], row["prefix"])] = sorted(
                        set(row["collectors"])
                    )

            if not candidate_parts:
                return []
            candidates = pl.concat(candidate_parts).sort(["prefix", "snapshot_ts"])
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

        events: list[Event] = []
        for row in candidates.iter_rows(named=True):
            origin = int(row["origin_asn"]) if row["origin_asn"] is not None else None
            collectors = collectors_by_key.get((row["snapshot_ts"], row["prefix"]), [])
            ratio = float(row["ratio_effective"] or 0.0)
            baseline = float(row["baseline"])
            drop = float(row["drop"])
            events.append(
                self.build_event(
                    context=context,
                    prefix=row["prefix"],
                    asns=[origin] if origin else [],
                    first_seen=row["snapshot_ts"],
                    last_seen=row["snapshot_ts"] + timedelta(hours=8),
                    score=min(0.7, 0.3 + drop * 0.5),
                    confidence=(
                        Confidence.MEDIUM
                        if int(row["collectors_seeing"]) >= min_collectors
                        else Confidence.LOW
                    ),
                    collectors=collectors,
                    evidence={
                        "visibility_ratio": round(ratio, 3),
                        "baseline_ratio": round(baseline, 3),
                        "relative_drop": round(drop, 3),
                        "collectors_seeing": int(row["collectors_seeing"]),
                        "collectors_expected": expected_collectors,
                        "excluded_gap_snapshots": int(row["excluded_gap_snapshots"]),
                    },
                    explanation=(
                        f"{row['prefix']} n'est plus vu que par {ratio:.0%} des peers contre "
                        f"{baseline:.0%} habituellement (calculé sur les seuls instantanés où "
                        f"tous les collecteurs attendus ont rapporté). Perte de visibilité "
                        f"possible : retrait volontaire, panne, ou simple changement de "
                        f"politique."
                    ),
                )
            )
        return events

    @staticmethod
    def _active_rib(context: DetectionContext) -> pl.LazyFrame:
        """Écarte les lignes RIB d'un collecteur sans aucun trafic réel sur la fenêtre.

        Croise avec le flux de mises à jour (``context.elements``), indépendant
        du canal RIB : un collecteur peut apparaître dans un instantané RIB par
        artefact (résidu d'ingestion, cache) tout en étant réellement silencieux
        sur les annonces/retraits. Ce croisement écarte ce cas plutôt que de
        laisser un dénominateur gonflé par une donnée qui ne reflète aucune
        activité réelle.
        """
        active = (
            context.elements.select("collector").drop_nulls().unique().collect(engine="streaming")
        )
        rib = context.rib
        assert rib is not None  # ce détecteur n'est exécuté qu'après calcul de context.rib
        # Matérialiser l'ensemble actif évite de relancer l'agrégation sur tout le
        # flux d'éléments à chaque lecture de la RIB (totaux puis projection).
        return rib.filter(pl.col("collector").is_in(active.get_column("collector").to_list()))


class BogonDetector(Detector):
    """Annonce d'un préfixe non routable ou origine d'un AS privé ou réservé."""

    name = "bogon"
    default_weight = 0.10

    def detect(self, context: DetectionContext) -> list[Event]:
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

        candidates: list[dict[str, Any]] = []
        for row in frame.iter_rows(named=True):
            origin = int(row["origin_asn"]) if row["origin_asn"] is not None else None
            reasons: list[str] = []
            if is_bogon_prefix(row["prefix"]):
                reasons.append("préfixe non routable sur l'Internet public")
            if origin is not None and is_private_asn(origin):
                reasons.append(f"AS d'origine réservé ou privé (AS{origin})")
            if not reasons:
                continue
            candidates.append(
                {
                    "prefix": row["prefix"],
                    "origin": origin,
                    "peers": int(row["peers"]),
                    "first_seen": row["first_seen"],
                    "last_seen": row["last_seen"],
                    "reasons": reasons,
                }
            )
        if not candidates:
            return []

        # Les collecteurs ne sont récupérés que pour les candidats : les
        # agrégats de tous les préfixes n'ont plus à porter une liste de
        # collecteurs, qui gonflait inutilement la trame.
        origin_key = pl.col("origin_asn").cast(pl.Utf8).fill_null("__null__")
        keys = pl.DataFrame(
            {
                "prefix": [candidate["prefix"] for candidate in candidates],
                "origin_key": [
                    str(candidate["origin"]) if candidate["origin"] is not None else "__null__"
                    for candidate in candidates
                ],
            }
        )
        collector_rows = (
            context.elements.filter(pl.col("elem_type") == "A")
            .with_columns(origin_key.alias("origin_key"))
            .join(keys.lazy(), on=["prefix", "origin_key"], how="semi")
            .group_by(["prefix", "origin_key"])
            .agg(collectors=pl.col("collector").unique())
            .collect(engine="streaming")
        )
        collectors_by_key = {
            (row["prefix"], row["origin_key"]): sorted(set(row["collectors"]))
            for row in collector_rows.iter_rows(named=True)
        }

        events: list[Event] = []
        for candidate in candidates:
            key = (
                candidate["prefix"],
                str(candidate["origin"]) if candidate["origin"] is not None else "__null__",
            )
            collectors = collectors_by_key.get(key, [])
            events.append(
                self.build_event(
                    context=context,
                    prefix=candidate["prefix"],
                    asns=[candidate["origin"]] if candidate["origin"] else [],
                    first_seen=candidate["first_seen"],
                    last_seen=candidate["last_seen"],
                    score=0.5,
                    confidence=confidence_from_peers(candidate["peers"], len(collectors)),
                    collectors=collectors,
                    evidence={"reasons": candidate["reasons"], "peers": candidate["peers"]},
                    explanation=(
                        f"{candidate['prefix']} apparaît dans la table de routage publique alors que "
                        f"{' et '.join(candidate['reasons'])}. Signale généralement une erreur de "
                        f"filtrage chez un opérateur."
                    ),
                )
            )
        return events
