"""Moteur de détection : assemblage du contexte, exécution, corrélation.

La corrélation est ce qui distingue une liste d'alertes d'un outil utilisable :
cinq détecteurs qui signalent le même préfixe sur la même heure décrivent un seul
incident, pas cinq.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import time
import uuid
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

import polars as pl

from abrip.analytics.metrics import _load_reference
from abrip.anomaly.base import DetectionContext, Detector, severity_from_score
from abrip.anomaly.detectors import (
    BogonDetector,
    ChurnSpikeDetector,
    MoasDetector,
    RpkiInvalidDetector,
    SubprefixDetector,
    ValleyFreeDetector,
    VisibilityDropDetector,
)
from abrip.anomaly.subhour import SubHourWithdrawalDetector
from abrip.config import Settings
from abrip.logging_conf import get_logger, log_http_error
from abrip.models import EVENTS_SCHEMA, INCIDENTS_SCHEMA, Event, Incident, Severity
from abrip.reference.irr import IrrValidator
from abrip.reference.relationships import RelationshipIndex
from abrip.reference.rpki import RpkiValidator
from abrip.storage.catalog import Catalog, RunContext
from abrip.storage.parquet import ParquetBatchWriter, read_partitions, write_frame

log = get_logger(__name__)

# O9 : colonnes de bgp_elements réellement lues par les détecteurs (vérifiées
# sur leurs usages). La projection explicite fige ce contrat : un détecteur qui
# lirait une nouvelle colonne doit l'ajouter ici, sinon le test le signale.
DETECTION_ELEMENT_COLUMNS: tuple[str, ...] = (
    "ts",
    "collector",
    "peer_asn",
    "elem_type",
    "prefix",
    "origin_asn",
    "as_path_dedup",
    "as_path_len",
)

DETECTORS: dict[str, type[Detector]] = {
    MoasDetector.name: MoasDetector,
    SubprefixDetector.name: SubprefixDetector,
    RpkiInvalidDetector.name: RpkiInvalidDetector,
    ValleyFreeDetector.name: ValleyFreeDetector,
    ChurnSpikeDetector.name: ChurnSpikeDetector,
    VisibilityDropDetector.name: VisibilityDropDetector,
    BogonDetector.name: BogonDetector,
    SubHourWithdrawalDetector.name: SubHourWithdrawalDetector,
}


def build_context(
    settings: Settings,
    start: date,
    end: date,
    run_id: str = "",
    collectors: list[str] | None = None,
) -> DetectionContext:
    elements = read_partitions(
        settings.curated_dir,
        "bgp_elements",
        date_from=start.isoformat(),
        date_to=end.isoformat(),
        collectors=collectors,
    ).select(DETECTION_ELEMENT_COLUMNS)
    try:
        rib = read_partitions(
            settings.curated_dir,
            "rib_snapshots",
            date_from=start.isoformat(),
            date_to=end.isoformat(),
            collectors=collectors,
        )
    except FileNotFoundError:
        rib = None
        log.warning("rib_snapshots absent : le détecteur de visibilité sera inactif")

    ref_asn = _load_reference(settings, "ref_asn")
    ref_roa = _load_reference(settings, "ref_roa")
    ref_rel = _load_reference(settings, "ref_as_rel")
    ref_org = _load_reference(settings, "ref_as_org")
    ref_rel_evidence = _load_reference(settings, "ref_as_rel_evidence")
    ref_irr = _load_reference(settings, "ref_irr_route")
    ref_anycast = _load_reference(settings, "ref_anycast")
    anycast_prefixes: frozenset[str] = (
        frozenset(ref_anycast.get_column("prefix").to_list())
        if not ref_anycast.is_empty()
        else frozenset()
    )

    asn_country: dict[int, str] = {}
    african: set[int] = set()
    if not ref_asn.is_empty():
        for row in ref_asn.iter_rows(named=True):
            asn = int(row["asn"])
            if row.get("country_iso2"):
                asn_country[asn] = row["country_iso2"]
            if row.get("is_african"):
                african.add(asn)

    asn_org: dict[int, str] = {}
    if not ref_org.is_empty():
        asn_org = {int(r["asn"]): str(r["org_id"]) for r in ref_org.iter_rows(named=True)}

    moas_config = settings.detection.get("detectors", {}).get("moas", {})
    stable_pairs = _compute_stable_pairs(settings, start, moas_config, collectors)
    coverage = _load_coverage(settings)

    return DetectionContext(
        start=start,
        end=end,
        elements=elements,
        rib=rib,
        rpki=RpkiValidator.from_frame(ref_roa) if not ref_roa.is_empty() else None,
        irr=IrrValidator.from_frame(ref_irr) if not ref_irr.is_empty() else None,
        relationships=(
            RelationshipIndex(
                ref_rel, ref_rel_evidence if not ref_rel_evidence.is_empty() else None
            )
            if not ref_rel.is_empty()
            else None
        ),
        asn_country=asn_country,
        asn_org=asn_org,
        african_asns=african,
        stable_pairs=stable_pairs,
        coverage=coverage,
        anycast_prefixes=anycast_prefixes,
        config=settings.detection,
        run_id=run_id,
    )


def _load_coverage(settings: Settings) -> dict[str, float]:
    """Dernière couverture connue par pays (``metric_coverage``), pour L2.

    Absente tant que ``abrip analytics compute`` n'a pas tourné : le
    plafonnement de confiance ne s'applique alors simplement pas, ce qui
    revient au comportement précédent plutôt que de bloquer la détection.
    """
    path = settings.analytics_dir / "metric_coverage"
    if not path.exists():
        return {}
    files = sorted(path.glob("**/*.parquet"))
    if not files:
        return {}
    frame = (
        pl.read_parquet(files)
        .sort("window_start")
        .group_by("country_iso2")
        .agg(pl.col("coverage_ratio").last())
    )
    return {
        row["country_iso2"]: float(row["coverage_ratio"]) for row in frame.iter_rows(named=True)
    }


def _stable_pairs_partition(settings: Settings, day: date) -> Path:
    """Partition journalière du cache ``stable_pairs``."""
    return settings.analytics_dir / "stable_pairs" / f"date={day.isoformat()}"


def _cache_stable_pair_day(settings: Settings, day: date) -> pl.LazyFrame | None:
    """Calcule et persiste les couples (préfixe, origine) d'une journée.

    Le cache est toujours calculé sur **tous** les collecteurs de la journée :
    le filtre de collecteurs reste appliqué à la lecture, sinon une partition
    calculée pour un sous-ensemble serait réutilisée à tort par une autre
    requête. Les colonnes stockées sont celles qui définissent la stabilité
    (jour, préfixe, origine, collecteur) ; les doublons intra-journaliers sont
    éliminés, ils ne changent pas le nombre de jours distincts.

    La colonne ``day`` est la **date de l'enregistrement** (``ts``), pas celle
    du partitionnement : un enregistrement daté de minuit peut être rangé dans
    la partition de la veille par l'ingestion, et le calcul historique le
    comptait déjà avec sa propre date. Utiliser le nom de la partition
    déplacerait ce jour et pourrait rendre « stable » un couple qui ne l'est
    pas.
    """
    try:
        history = read_partitions(
            settings.curated_dir,
            "bgp_elements",
            date_from=day.isoformat(),
            date_to=day.isoformat(),
        )
    except FileNotFoundError:
        return None

    frame = (
        history.filter((pl.col("elem_type") == "A") & pl.col("origin_asn").is_not_null())
        .select(
            pl.col("ts").dt.date().alias("day"),
            pl.col("prefix"),
            pl.col("origin_asn"),
            pl.col("collector"),
        )
        .unique()
        .collect(engine="streaming")
    )
    if frame.is_empty():
        return None
    try:
        write_frame(frame, _stable_pairs_partition(settings, day))
    except OSError as exc:
        # Le cache est une optimisation : un conflit d'écriture entre deux jobs
        # de la matrice ne doit pas faire échouer la détection, qui dispose
        # déjà du cadre calculé en mémoire pour cette exécution.
        log.warning(
            "cache stable_pairs non écrit: date=%s erreur=%s",
            day.isoformat(),
            exc,
            extra={"date": day.isoformat(), "error": str(exc)},
        )
    return frame.lazy()


def warm_stable_pairs_day(settings: Settings, day: date) -> bool:
    """Mémorise la stabilité d'une journée pour les détections suivantes.

    Utile quand les runners sont éphémères : la détection du jour ``D`` mémorise
    aussi ``D``, afin que la fenêtre de rétrospective du run ``D + 1`` soit
    complète. Sans cela, la veille ne serait jamais disponible localement — le
    run ``D + 1`` ne cure que ``D + 1`` — et la fenêtre perdrait un jour.
    """
    return _cache_stable_pair_day(settings, day) is not None


def _cached_stable_pairs(
    settings: Settings, days: list[date]
) -> tuple[set[date], pl.LazyFrame | None]:
    """Lit les partitions de cache présentes pour la fenêtre demandée."""
    present: set[date] = set()
    frames: list[pl.LazyFrame] = []
    for day in days:
        files = sorted(_stable_pairs_partition(settings, day).glob("*.parquet"))
        if not files:
            continue
        present.add(day)
        frames.append(pl.scan_parquet([str(f) for f in files]))
    if not frames:
        return present, None
    return present, pl.concat(frames, how="vertical_relaxed")


def _compute_stable_pairs(
    settings: Settings,
    start: date,
    moas_config: dict[str, Any],
    collectors: list[str] | None,
) -> frozenset[tuple[str, int]]:
    """Couples (préfixe, origine) stables sur la période précédant ``start`` (L6).

    Lit une fenêtre d'historique *avant* le début de la détection — ce que
    ``context.elements`` (borné à ``[start, end]``) ne couvre jamais. En
    production, où la détection tourne au jour le jour, cet historique est
    simplement « hier » et les jours précédents ; sur un tout premier
    déploiement sans historique, cette fonction rend un ensemble vide et le
    filtre n'a alors aucun effet — ce qui est le comportement correct : on ne
    peut pas juger « stable » ce qu'on n'a jamais observé.

    Le résultat est mémoïsé par journée dans ``analytics/stable_pairs``. En
    régime permanent, la détection ne relit donc plus quatorze jours de
    ``bgp_elements`` à chaque exécution : elle agrège de petites partitions
    (une ligne par jour, préfixe, origine et collecteur). Une journée absente
    du cache — premier déploiement, reprise après un trou — est recalculée à la
    demande à partir de la couche curée, sans changer la sémantique : seuls les
    jours effectivement observés comptent.
    """
    if not moas_config.get("ignore_stable_origins", True):
        return frozenset()
    # Neutralisation explicite (tests d'équivalence déterministes) : aucune
    # paire « stable », donc le filtre L6 est inactif. `ignore_stable_origins`
    # reste vrai dans la configuration, `is_stable_origin` rend simplement faux.
    if os.environ.get("ABRIP_MOAS_DISABLE_STABLE_ORIGINS", "").lower() in {"1", "true", "yes"}:
        return frozenset()
    lookback_days = int(moas_config.get("stability_lookback_days", 14))
    min_days = int(moas_config.get("stability_min_days_seen", 3))
    lookback_end = start - timedelta(days=1)
    lookback_start = start - timedelta(days=lookback_days)
    if lookback_end < lookback_start:
        return frozenset()

    days = [
        lookback_start + timedelta(days=offset)
        for offset in range((lookback_end - lookback_start).days + 1)
    ]
    present, cached = _cached_stable_pairs(settings, days)
    frames: list[pl.LazyFrame] = [] if cached is None else [cached]
    for day in days:
        if day in present:
            continue
        computed = _cache_stable_pair_day(settings, day)
        if computed is not None:
            frames.append(computed)
    if not frames:
        return frozenset()

    combined = pl.concat(frames, how="vertical_relaxed")
    if collectors:
        combined = combined.filter(pl.col("collector").is_in(collectors))
    pairs = (
        combined.group_by(["prefix", "origin_asn"])
        .agg(days_seen=pl.col("day").n_unique())
        .filter(pl.col("days_seen") >= min_days)
        .select("prefix", "origin_asn")
        .collect(engine="streaming")
    )
    return frozenset((row["prefix"], int(row["origin_asn"])) for row in pairs.iter_rows(named=True))


@dataclass(slots=True)
class _CorrelationEvent:
    event_id: str
    detector: str
    score: float
    prefix: str | None
    first_seen: datetime
    last_seen: datetime


def _correlation_event(event: Event) -> _CorrelationEvent:
    return _CorrelationEvent(
        event_id=event.event_id,
        detector=event.detector,
        score=event.score,
        prefix=event.prefix,
        first_seen=event.first_seen,
        last_seen=event.last_seen,
    )


class _EnrichmentSelector:
    """Garde seulement les événements que ``enrich_events`` traiterait.

    Avec deux millions d'événements, conserver la liste complète pour ensuite
    n'en confirmer que ``dataplane_max_events`` gaspille plusieurs gigaoctets.
    La sélection reproduit exactement la règle de ``enrich_events`` : gravité
    décroissante, puis ordre d'origine à gravité égale.
    """

    _ORDER: ClassVar[dict[Severity, int]] = {
        Severity.INFO: 0,
        Severity.WATCH: 1,
        Severity.CRITICAL: 2,
    }

    def __init__(self, min_severity: str, max_events: int) -> None:
        try:
            self._floor = self._ORDER[Severity(min_severity)]
        except ValueError as exc:
            raise ValueError(f"gravité minimale inconnue : {min_severity}") from exc
        self._max_events = max_events
        self._sequence = 0
        self._eligible = 0
        self._buckets: dict[int, list[tuple[int, Event]]] = {}

    def add(self, events: Iterable[Event]) -> None:
        for event in events:
            rank = self._ORDER[event.severity]
            if rank < self._floor:
                continue
            self._eligible += 1
            if self._max_events <= 0 or len(self._buckets.get(rank, ())) < self._max_events:
                self._buckets.setdefault(rank, []).append((self._sequence, event))
            self._sequence += 1

    def selected(self) -> tuple[list[Event], int]:
        """Rend les événements à enrichir, dans l'ordre d'origine."""
        chosen: list[tuple[int, Event]] = []
        if self._max_events <= 0:
            for rank in sorted(self._buckets):
                chosen.extend(self._buckets[rank])
        else:
            for rank in sorted(self._buckets, reverse=True):
                room = self._max_events - len(chosen)
                if room <= 0:
                    break
                chosen.extend(self._buckets[rank][:room])
        chosen.sort(key=lambda item: item[0])
        return [event for _, event in chosen], self._eligible - len(chosen)


def _event_row(event: Event) -> dict[str, Any]:
    """Convertit un événement en ligne conforme à ``EVENTS_SCHEMA``."""
    return {
        "event_id": event.event_id,
        "detector": event.detector,
        "severity": event.severity.value,
        "score": event.score,
        "confidence": event.confidence.value,
        "first_seen": event.first_seen,
        "last_seen": event.last_seen,
        "prefix": event.prefix,
        "asns_involved": [int(a) for a in event.asns_involved],
        "country_iso2": event.country_iso2,
        "collectors": event.collectors,
        "evidence": json.dumps(event.evidence, default=str, ensure_ascii=False),
        "explanation": event.explanation,
        "run_id": event.run_id,
        "dataplane_verdict": event.dataplane_verdict.value,
        "dataplane_evidence": json.dumps(event.dataplane_evidence, default=str, ensure_ascii=False),
    }


def write_event_frames(
    directory: Path,
    events: Iterable[Event],
    *,
    chunk_rows: int = 100_000,
) -> Path:
    """Écrit des événements par fragments, sans liste de dictionnaires géante."""
    directory.mkdir(parents=True, exist_ok=True)
    with ParquetBatchWriter(
        directory, EVENTS_SCHEMA, batch_rows=chunk_rows, prefix="events"
    ) as writer:
        for event in events:
            writer.add(_event_row(event))
    return directory


def run_detection(
    settings: Settings,
    catalog: Catalog,
    start: date,
    end: date,
    detectors: list[str] | None = None,
    collectors: list[str] | None = None,
    african_only: bool = True,
) -> dict[str, Any]:
    configs = settings.detection.get("detectors", {})
    names = detectors or list(DETECTORS)

    with RunContext(catalog, "detect.run", start=str(start), end=str(end), detectors=names) as run:
        debut_contexte = time.monotonic()
        log.info("détection: contexte démarré", extra={"event": "detection_context_started"})
        context = build_context(settings, start, end, run.run_id, collectors)
        log.info(
            "détection: contexte terminé",
            extra={
                "event": "detection_context_finished",
                "duration_seconds": round(time.monotonic() - debut_contexte, 3),
            },
        )
        event_frame_paths: list[Path] = []
        overlay_frame_paths: list[Path] = []
        correlation_events: list[_CorrelationEvent] = []
        per_detector: dict[str, int] = {}
        total_events = 0
        dataplane_enabled = settings.enrichment.dataplane_enabled
        enrichment = (
            _EnrichmentSelector(
                settings.enrichment.dataplane_min_severity,
                settings.enrichment.dataplane_max_events,
            )
            if dataplane_enabled
            else None
        )
        frames_dir = Path(tempfile.mkdtemp(prefix="abrip-detect-frames-"))
        try:
            free_bytes = shutil.disk_usage(frames_dir).free
            log.info(
                "espace disque disponible pour les trames: %.1f Gio",
                free_bytes / 1024**3,
                extra={"event": "detection_disk_space", "free_bytes": free_bytes},
            )
        except OSError:
            pass

        for name in names:
            if name not in DETECTORS:
                log.warning("détecteur inconnu ignoré", extra={"detector": name})
                continue
            detector = DETECTORS[name](configs.get(name, {}))
            if not detector.enabled:
                log.info(
                    "détecteur ignoré (désactivé): %s",
                    name,
                    extra={"detector": name, "event": "detector_skipped"},
                )
                continue
            debut_detecteur = time.monotonic()
            log.info(
                "détecteur démarré: %s",
                name,
                extra={"detector": name, "event": "detector_started"},
            )
            try:
                events = detector.detect(context)
            except Exception as exc:
                log.error(
                    "détecteur en échec: %s",
                    name,
                    extra={"detector": name, "error": str(exc)},
                )
                log.info(
                    "détecteur terminé: %s (status=error)",
                    name,
                    extra={
                        "detector": name,
                        "status": "error",
                        "duration_seconds": round(time.monotonic() - debut_detecteur, 3),
                        "event": "detector_finished",
                    },
                )
                continue
            if african_only and context.african_asns:
                events = [e for e in events if _touches_africa(e, context)]

            per_detector[name] = len(events)
            total_events += len(events)
            correlation_events.extend(_correlation_event(e) for e in events)
            if enrichment is not None:
                enrichment.add(events)
            if events:
                event_frame_paths.append(
                    write_event_frames(frames_dir / f"{len(event_frame_paths):04d}-{name}", events)
                )
            del events
            log.info(
                "détecteur terminé: %s (status=ok)",
                name,
                extra={
                    "detector": name,
                    "status": "ok",
                    "duration_seconds": round(time.monotonic() - debut_detecteur, 3),
                    "events": per_detector[name],
                    "event": "detector_finished",
                },
            )

        if enrichment is not None:
            candidats, ignores = enrichment.selected()
            if ignores:
                log.info(
                    "enrichissement plan de données: %d événements au-delà du plafond "
                    "laissés sans verdict",
                    ignores,
                    extra={
                        "skipped": ignores,
                        "max_events": settings.enrichment.dataplane_max_events,
                    },
                )
            if candidats:
                debut_enrichissement = time.monotonic()
                log.info(
                    "enrichissement dataplane démarré",
                    extra={"event": "detection_enrichment_started"},
                )
                enrichis = _enrich_dataplane(settings, candidats)
                overlay_frame_paths.append(write_event_frames(frames_dir / "enrichment", enrichis))
                log.info(
                    "enrichissement dataplane terminé",
                    extra={
                        "event": "detection_enrichment_finished",
                        "duration_seconds": round(time.monotonic() - debut_enrichissement, 3),
                    },
                )
                del candidats, enrichis

        debut_correlation = time.monotonic()
        log.info("corrélation démarrée", extra={"event": "detection_correlation_started"})
        incidents = correlate_iter(correlation_events, settings.detection)
        log.info(
            "corrélation terminée",
            extra={
                "event": "detection_correlation_finished",
                "duration_seconds": round(time.monotonic() - debut_correlation, 3),
            },
        )
        debut_persistance = time.monotonic()
        log.info("persistance démarrée", extra={"event": "detection_persistence_started"})
        try:
            rows = persist_event_frames(
                settings,
                catalog,
                event_frame_paths,
                run.run_id,
                overlay_frames=overlay_frame_paths,
            )
            incident_count = persist_incidents(settings, catalog, incidents, run.run_id)
            run.rows_out = rows
            log.info(
                "persistance terminée",
                extra={
                    "event": "detection_persistence_finished",
                    "duration_seconds": round(time.monotonic() - debut_persistance, 3),
                    "event_rows": rows,
                    "incidents": incident_count,
                },
            )
        finally:
            del correlation_events
            shutil.rmtree(frames_dir, ignore_errors=True)

    log.info(
        "détection terminée",
        extra={"events": total_events, "incidents": incident_count, **per_detector},
    )
    return {
        "events": total_events,
        "incidents": incident_count,
        "per_detector": per_detector,
        "run_id": context.run_id,
    }


def _enrich_dataplane(settings: Settings, events: list[Event]) -> list[Event]:
    """Confirme les événements ``watch``/``critical`` par IODA et RIPE Atlas (L1).

    Ne lève jamais : une source injoignable (réseau restreint, domaine bloqué)
    laisse simplement les événements concernés en ``inconclusive`` — voir
    ``enrichment.dataplane``. C'est pourquoi cette étape reste activée par
    défaut plutôt que traitée comme une option à activer manuellement.
    """
    from abrip.enrichment.dataplane import (
        CloudflareRadarClient,
        IodaClient,
        RipeAtlasClient,
        enrich_events,
    )

    cfg = settings.enrichment
    try:
        with (
            IodaClient(cfg.ioda_base_url, cfg.request_timeout) as ioda,
            RipeAtlasClient(cfg.ripe_atlas_base_url, cfg.request_timeout) as atlas,
            CloudflareRadarClient(
                cfg.cloudflare_radar_token, cfg.cloudflare_radar_base_url, cfg.request_timeout
            ) as radar,
        ):
            return enrich_events(
                events,
                ioda,
                atlas,
                radar,
                min_severity=cfg.dataplane_min_severity,
                outage_threshold=cfg.ioda_outage_threshold,
                connected_floor=cfg.atlas_connected_floor,
                concurrency=cfg.dataplane_concurrency,
                max_events=cfg.dataplane_max_events,
            )
    except Exception as exc:
        log_http_error(log, "enrichissement plan de données indisponible", exc)
        return events


def _touches_africa(event: Event, context: DetectionContext) -> bool:
    """Ne garde que les événements concernant un AS africain ou un pays identifié."""
    if event.country_iso2:
        return True
    return any(asn in context.african_asns for asn in event.asns_involved)


def _group_correlated(
    events: Sequence[Event | _CorrelationEvent], config: dict[str, Any]
) -> list[tuple[str, list[Event | _CorrelationEvent]]]:
    """Regroupe sans parcourir tous les buckets pour chaque événement.

    L'ancienne boucle testait tous les buckets à chaque événement, ce qui devient
    quadratique avec les deux millions d'événements de ``churn_spike``. On garde
    un index par préfixe : seuls les buckets du préfixe courant sont examinés.
    L'ordre d'insertion global reste celui de l'ancienne implémentation.
    """
    minutes = int((config.get("correlation", {}) or {}).get("incident_window_minutes", 60))
    span = timedelta(minutes=minutes)

    buckets: list[tuple[str, list[Event | _CorrelationEvent]]] = []
    par_prefixe: dict[str, list[list[Event | _CorrelationEvent]]] = {}
    for event in sorted(events, key=lambda e: (e.prefix or "", e.first_seen)):
        prefixe = event.prefix or "-"
        groupes = par_prefixe.setdefault(prefixe, [])
        for group in groupes:
            if abs(group[0].first_seen - event.first_seen) <= span:
                group.append(event)
                break
        else:
            group = [event]
            buckets.append((f"{prefixe}|{event.first_seen.isoformat()}", group))
            groupes.append(group)
    return buckets


def _incident_from_group(
    key: str,
    group: Sequence[Event | _CorrelationEvent],
    config: dict[str, Any],
) -> Incident:
    detectors = sorted({e.detector for e in group})
    base = max(e.score for e in group)
    bonus = min(0.25, 0.08 * (len(detectors) - 1))
    score = min(1.0, base + bonus)
    return Incident(
        incident_id=hashlib.sha1(key.encode()).hexdigest()[:16],
        prefix=group[0].prefix,
        severity=severity_from_score(score, config),
        score=round(score, 3),
        first_seen=min(e.first_seen for e in group),
        last_seen=max(e.last_seen for e in group),
        event_ids=[e.event_id for e in group],
        detectors=detectors,
        summary=_summarise(group, detectors),
    )


def _group_sort_key(
    group: Sequence[Event | _CorrelationEvent], config: dict[str, Any]
) -> tuple[float, datetime]:
    """Tri identique à l'ancienne liste d'incidents, sans les construire."""
    detectors = {e.detector for e in group}
    base = max(e.score for e in group)
    bonus = min(0.25, 0.08 * (len(detectors) - 1))
    score = round(min(1.0, base + bonus), 3)
    return (-score, min(e.first_seen for e in group))


def correlate_iter(
    events: Sequence[Event | _CorrelationEvent], config: dict[str, Any]
) -> Iterator[Incident]:
    """Prépare le regroupement puis itère les incidents un à un.

    Le regroupement et le tri sont exécutés immédiatement : la journalisation de
    fin de corrélation mesure donc bien le travail réel, pas le démarrage d'un
    générateur paresseux.
    """
    if not events:
        return iter(())
    buckets = sorted(
        _group_correlated(events, config),
        key=lambda item: _group_sort_key(item[1], config),
    )
    return (_incident_from_group(key, group, config) for key, group in buckets)


def correlate(
    events: Sequence[Event | _CorrelationEvent], config: dict[str, Any]
) -> list[Incident]:
    """Regroupe les événements par préfixe et fenêtre temporelle.

    Le score de l'incident combine les scores pondérés des détecteurs qui l'ont
    signalé : la concordance de plusieurs signaux indépendants pèse plus lourd
    qu'un signal unique, même fort.
    """
    return list(correlate_iter(events, config))


def _summarise(group: Sequence[Event | _CorrelationEvent], detectors: list[str]) -> str:
    prefix = group[0].prefix or "plusieurs préfixes"
    if len(detectors) == 1:
        return f"{prefix} : signalé par le détecteur {detectors[0]}."
    return (
        f"{prefix} : {len(detectors)} détecteurs concordants "
        f"({', '.join(detectors)}), ce qui renforce la vraisemblance du signal."
    )


def events_to_frame(events: list[Event]) -> pl.DataFrame:
    if not events:
        return pl.DataFrame(schema=EVENTS_SCHEMA)
    return pl.DataFrame(
        [_event_row(event) for event in events],
        schema=EVENTS_SCHEMA,
        strict=False,
    )


def _source_paths(sources: Sequence[pl.DataFrame | str | Path]) -> list[Path]:
    """Développe fichiers, répertoires de fragments et DataFrames déjà chargés."""
    paths: list[Path] = []
    for item in sources:
        if isinstance(item, pl.DataFrame):
            # Chemin de compatibilité pour les appelants qui fournissent encore
            # une trame en mémoire : on l'écrit dans un fichier temporaire.
            fd, name = tempfile.mkstemp(suffix=".parquet")
            os.close(fd)
            tmp = Path(name)
            item.write_parquet(tmp)
            paths.append(tmp)
            continue
        path = Path(item)
        if path.is_dir():
            paths.extend(sorted(path.glob("*.parquet")))
        elif path.exists():
            paths.append(path)
    return paths


def _scan_paths(paths: Sequence[Path]) -> pl.LazyFrame | None:
    if not paths:
        return None
    return pl.scan_parquet([str(path) for path in paths])


def persist_event_frames(
    settings: Settings,
    catalog: Catalog,
    frames: Sequence[pl.DataFrame | str | Path],
    run_id: str,
    *,
    overlay_frames: Sequence[pl.DataFrame | str | Path] = (),
) -> int:
    """Fusionne les événements par ``event_id`` en flux, sans DataFrame global.

    Priorité : événement enrichi (overlay) > nouvel événement > événement déjà
    publié. L'écriture passe par ``sink_parquet`` streaming puis remplace
    atomiquement la partition ``part-00000.parquet``.
    """
    target = settings.analytics_dir / "events"
    existing = target / "part-00000.parquet"

    frame_paths = _source_paths(frames)
    overlay_paths = _source_paths(overlay_frames)
    if not frame_paths and not overlay_paths:
        if existing.exists():
            return int(pl.scan_parquet(str(existing)).select(pl.len()).collect().item())
        return 0

    base = _scan_paths(frame_paths)
    overlay = _scan_paths(overlay_paths)
    new: pl.LazyFrame | None
    if base is not None and overlay is not None:
        base = base.join(overlay.select("event_id"), on="event_id", how="anti")
        new = pl.concat([base, overlay], how="vertical_relaxed")
    else:
        new = base if base is not None else overlay
    assert new is not None

    if existing.exists():
        old = pl.scan_parquet(str(existing)).join(new.select("event_id"), on="event_id", how="anti")
        combined = pl.concat([old, new], how="vertical_relaxed")
    else:
        combined = new
    combined = combined.unique(subset=["event_id"], keep="last").sort("first_seen", descending=True)

    target.mkdir(parents=True, exist_ok=True)
    tmp = target / f".part-00000.{uuid.uuid4().hex}.tmp"
    try:
        combined.sink_parquet(
            tmp,
            compression="zstd",
            row_group_size=100_000,
            engine="streaming",
        )
        rows = int(pl.scan_parquet(tmp).select(pl.len()).collect().item())
        destination = target / "part-00000.parquet"
        tmp.replace(destination)
        for stale in target.glob("*.parquet"):
            if stale != destination:
                stale.unlink()
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    catalog.register_partition(
        "events",
        str(target),
        rows,
        sum(f.stat().st_size for f in target.glob("*.parquet")),
        run_id,
    )
    return rows


def persist_events(settings: Settings, catalog: Catalog, events: list[Event], run_id: str) -> int:
    """Écrit les événements en fusionnant avec l'existant sur ``event_id``.

    L'identifiant étant déterministe, rejouer une fenêtre met à jour les
    événements au lieu de les dupliquer.
    """
    directory = Path(tempfile.mkdtemp(prefix="abrip-persist-events-"))
    try:
        write_event_frames(directory, events)
        return persist_event_frames(settings, catalog, [directory], run_id)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def _incident_row(incident: Incident) -> dict[str, Any]:
    return {
        "incident_id": incident.incident_id,
        "prefix": incident.prefix,
        "severity": incident.severity.value,
        "score": incident.score,
        "first_seen": incident.first_seen,
        "last_seen": incident.last_seen,
        "event_ids": list(incident.event_ids),
        "detectors": list(incident.detectors),
        "summary": incident.summary,
    }


def persist_incidents(
    settings: Settings,
    catalog: Catalog,
    incidents: Iterable[Incident],
    run_id: str,
    *,
    chunk_rows: int = 50_000,
) -> int:
    """Écrit les incidents par lots, sans liste de dictionnaires globale."""
    target = settings.analytics_dir / "incidents"
    target.mkdir(parents=True, exist_ok=True)
    rows = 0
    tmp_dir = target / f".batch-{uuid.uuid4().hex}"
    try:
        with ParquetBatchWriter(
            tmp_dir, INCIDENTS_SCHEMA, batch_rows=chunk_rows, prefix="incidents"
        ) as writer:
            for incident in incidents:
                writer.add(_incident_row(incident))
                rows += 1
        if rows == 0:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return 0
        token = uuid.uuid4().hex
        moved: list[Path] = []
        try:
            for fragment in sorted(tmp_dir.glob("*.parquet")):
                destination = target / f"incidents-{token}-{fragment.name}"
                fragment.replace(destination)
                moved.append(destination)
            for stale in target.glob("*.parquet"):
                if stale not in moved:
                    stale.unlink()
        except Exception:
            for destination in moved:
                destination.unlink(missing_ok=True)
            raise
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    catalog.register_partition(
        "incidents",
        str(target),
        rows,
        sum(f.stat().st_size for f in target.glob("*.parquet")),
        run_id,
    )
    return rows
