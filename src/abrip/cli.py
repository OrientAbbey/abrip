"""Point d'entrée unique de la plateforme.

Une seule commande ``abrip`` pour tout le cycle de vie : ingérer, curer,
calculer, détecter, servir. Chaque sous-commande est journalisée dans le
catalogue, donc reproductible et traçable.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import typer
from rich.console import Console
from rich.table import Table

from abrip.config import get_settings
from abrip.logging_conf import setup_logging

app = typer.Typer(help="African BGP Routing Intelligence Platform", no_args_is_help=True)
ingest_app = typer.Typer(help="Ingestion des archives BGP")
reference_app = typer.Typer(help="Référentiels ASN, RPKI, relations")
etl_app = typer.Typer(help="Transformation vers la couche curée")
analytics_app = typer.Typer(help="Calcul des indicateurs")
detect_app = typer.Typer(help="Détection d'anomalies")
demo_app = typer.Typer(help="Jeu de démonstration")
api_app = typer.Typer(help="Service web")

app.add_typer(ingest_app, name="ingest")
app.add_typer(reference_app, name="reference")
app.add_typer(etl_app, name="etl")
app.add_typer(analytics_app, name="analytics")
app.add_typer(detect_app, name="detect")
app.add_typer(demo_app, name="demo")
app.add_typer(api_app, name="api")

console = Console()


def _bootstrap_runtime():
    settings = get_settings()
    settings.ensure_dirs()
    setup_logging(
        settings.log_level,
        json_output=False,
        log_path=str(settings.log_path),
        max_bytes=settings.log_max_bytes,
        backup_count=settings.log_backup_count,
    )
    from abrip.storage.catalog import Catalog

    return settings, Catalog(settings.catalog_path)


def _parse_date(value: str) -> date:
    return datetime.strptime(value, "%Y-%m-%d").date()


def _split(value: str | None) -> list[str] | None:
    return [item.strip() for item in value.split(",") if item.strip()] if value else None


# ---------------------------------------------------------------------------
@app.command()
def status() -> None:
    """Affiche l'état des données : couverture, dernière exécution, volumétrie."""
    settings, catalog = _bootstrap_runtime()
    coverage = catalog.coverage()

    table = Table(title="Ingestion", show_lines=False)
    for column in ("Collecteur", "Type", "Du", "Au", "Fichiers"):
        table.add_column(column)
    for row in coverage["ingestion"]:
        table.add_row(
            row["collector"], row["file_type"], str(row["from"]), str(row["to"]), str(row["files"])
        )
    console.print(table)

    layers = Table(title="Couches")
    layers.add_column("Couche")
    layers.add_column("Chemin")
    layers.add_column("Présente")
    for name, path in (
        ("brute", settings.raw_dir),
        ("curée", settings.curated_dir),
        ("analytique", settings.analytics_dir),
        ("référentiel", settings.reference_dir),
    ):
        has_data = path.exists() and any(path.rglob("*"))
        layers.add_row(name, str(path), "oui" if has_data else "non")
    console.print(layers)

    if coverage["last_run"]:
        console.print(f"Dernière exécution : {coverage['last_run']}")


# --- ingestion -------------------------------------------------------------
@ingest_app.command("broker")
def ingest_broker(
    from_: str = typer.Option(..., "--from", help="Date de début AAAA-MM-JJ"),
    to: str = typer.Option(..., "--to", help="Date de fin AAAA-MM-JJ"),
    collectors: str | None = typer.Option(None, help="Liste séparée par des virgules"),
    file_type: str = typer.Option("updates", "--type", help="updates | rib"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Estime le volume sans télécharger"),
) -> None:
    """Découvre et télécharge les fichiers MRT d'une plage de dates."""
    settings, catalog = _bootstrap_runtime()
    from abrip.ingestion.broker import BrokerClient
    from abrip.ingestion.downloader import Downloader
    from abrip.storage.catalog import RunContext

    names = _split(collectors)
    selected = [c for c in settings.enabled_collectors() if names is None or c.name in names]
    if not selected:
        console.print("[red]Aucun collecteur actif. Vérifier configs/collectors.yaml.[/red]")
        raise typer.Exit(1)

    start = datetime.combine(_parse_date(from_), datetime.min.time())
    end = datetime.combine(_parse_date(to), datetime.max.time())

    with RunContext(catalog, "ingest.broker", start=from_, end=to, type=file_type) as run:
        files = BrokerClient(settings).search(selected, start, end, file_type)  # type: ignore[arg-type]
        report = Downloader(settings, catalog).run(files, dry_run=dry_run)
        run.rows_in = len(files)
        run.rows_out = report.downloaded

    console.print(f"Fichiers identifiés : {len(files)}")
    console.print(
        "Téléchargement : "
        f"réussis={report.downloaded}, ignorés={report.skipped}, "
        f"échecs={report.failed}, volume={report.bytes_total} octets"
    )
    if not dry_run and report.failed and not report.downloaded:
        typer.secho(
            f"Aucun fichier téléchargé ({report.failed} échecs) : vérifier l'accès réseau — "
            "détails dans le journal (data/logs/abrip.log).",
            err=True,
            fg=typer.colors.YELLOW,
        )
        raise typer.Exit(code=1)


@ingest_app.command("purge")
def ingest_purge(days: int | None = typer.Option(None, help="Rétention en jours")) -> None:
    """Purge la couche brute au-delà de la rétention configurée."""
    settings, catalog = _bootstrap_runtime()
    from abrip.ingestion.downloader import Downloader

    removed = Downloader(settings, catalog).purge_raw(days)
    console.print(f"Fichiers supprimés : {removed}")


@ingest_app.command("ris-live")
def ingest_ris_live(
    duration: int = typer.Option(300, help="Durée d'écoute en secondes"),
    prefixes: str | None = typer.Option(None, help="Filtre de préfixes"),
) -> None:
    """Capture le flux RIS Live pendant une durée donnée."""
    import asyncio

    settings, _ = _bootstrap_runtime()
    from abrip.ingestion.ris_live import capture

    written = asyncio.run(capture(settings, duration=duration, prefixes=_split(prefixes)))
    console.print(f"Messages capturés : {written}")


# --- référentiels ----------------------------------------------------------
@reference_app.command("sync")
def reference_sync(
    sources: str = typer.Option("afrinic,rpki,caida", help="Sources à rafraîchir"),
) -> None:
    """Télécharge et met à jour les référentiels datés."""
    settings, catalog = _bootstrap_runtime()
    from abrip.reference.sync import sync_references

    result = sync_references(settings, catalog, _split(sources) or [])
    console.print(json.dumps(result, indent=2, default=str))
    rows = result.get("rows") or {}
    if rows and not any(rows.values()):
        # Toutes les sources ont rendu 0 ligne : réseau coupé ou sources bloquées.
        # Sortir en « succès » ferait croire à un référentiel à jour (cron, CI).
        typer.secho(
            "Aucun référentiel synchronisé (0 ligne) : vérifier l'accès réseau — "
            "détails dans le journal (data/logs/abrip.log).",
            err=True,
            fg=typer.colors.YELLOW,
        )
        raise typer.Exit(code=1)


# --- ETL -------------------------------------------------------------------
@etl_app.command("curate")
def etl_curate(
    from_: str = typer.Option(..., "--from"),
    to: str = typer.Option(..., "--to"),
    collectors: str | None = typer.Option(None),
    synthetic: bool = typer.Option(False, help="Utilise le générateur au lieu des fichiers MRT"),
) -> None:
    """Transforme la couche brute en tables curées Parquet."""
    settings, catalog = _bootstrap_runtime()
    from abrip.etl.curate import curate_range

    totals = curate_range(
        settings, catalog, _parse_date(from_), _parse_date(to), _split(collectors), synthetic
    )
    console.print(
        "Curation terminée : "
        f"éléments={totals.get('elements', 0)}, lignes RIB={totals.get('rib_rows', 0)}"
    )


@etl_app.command("compact")
def etl_compact() -> None:
    """Trie les partitions bgp_elements existantes par (prefix, ts).

    À lancer une fois après une mise à jour : les nouvelles partitions sont
    triées à l'écriture, pas les anciennes. Idempotent.
    """
    settings, _catalog = _bootstrap_runtime()
    from abrip.etl.curate import compact_bgp_elements

    console.print(json.dumps(compact_bgp_elements(settings), indent=2))


@etl_app.command("purge")
def etl_purge(
    days: int | None = typer.Option(None, help="Jours conservés (défaut : etl.retention_days)"),
    apply: bool = typer.Option(False, "--apply", help="Supprimer réellement (défaut : simulation)"),
) -> None:
    """Purge les partitions curées et analytiques au-delà de la rétention.

    Sans `--apply`, la commande ne fait que simuler et affiche ce qu'elle
    supprimerait. `--days` permet de choisir une fenêtre plus courte pour un
    nettoyage ponctuel, sans modifier la configuration.
    """
    settings, catalog = _bootstrap_runtime()
    if days is not None and days < 1:
        raise typer.BadParameter("--days doit être au moins 1")
    from abrip.storage.retention import execute, plan

    targets, cutoff = plan(settings, days=days)
    counters = execute(targets, catalog, dry_run=not apply)
    bilan: dict[str, object] = {**counters}
    bilan["applied"] = apply
    bilan["days"] = settings.etl.retention_days if days is None else days
    bilan["cutoff"] = cutoff.isoformat()
    console.print(json.dumps(bilan, indent=2))


# --- analytics -------------------------------------------------------------
@analytics_app.command("compute")
def analytics_compute(
    from_: str = typer.Option(..., "--from"),
    to: str = typer.Option(..., "--to"),
    window: str | None = typer.Option(None, help="5m | 1h | 24h"),
    collectors: str | None = typer.Option(None),
) -> None:
    """Calcule les indicateurs et les écrit dans la couche analytique."""
    settings, catalog = _bootstrap_runtime()
    from abrip.analytics.metrics import compute_all

    written = compute_all(
        settings, catalog, _parse_date(from_), _parse_date(to), window, _split(collectors)
    )
    bilan = ", ".join(f"{nom}={nombre}" for nom, nombre in sorted(written.items()))
    console.print(f"Indicateurs calculés : {bilan or 'aucune table écrite'}")


@analytics_app.command("precompute")
def analytics_precompute(
    day: str | None = typer.Option(
        None, "--day", help="Journée AAAA-MM-JJ à recalculer (défaut : toutes)"
    ),
) -> None:
    """Prépare la table des préfixes par AS utilisée par les fiches AS.

    La table est partitionnée par date : le pipeline cloud ne recalcule que la
    journée en cours, sans relire les partitions des autres jours.
    """
    settings, catalog = _bootstrap_runtime()
    from abrip.analytics.precompute import build_asn_prefix_stats

    result = build_asn_prefix_stats(settings, catalog, _parse_date(day) if day else None)
    console.print(f"Précalcul des préfixes par AS terminé : {result['rows']} lignes")


@analytics_app.command("overview-summary")
def analytics_overview_summary(
    day: str = typer.Option(..., "--day", help="Dernière journée de la fenêtre"),
    days: int = typer.Option(7, help="Profondeur de la fenêtre"),
) -> None:
    """Précalcule la synthèse de la vue d'ensemble pour une fenêtre."""
    settings, catalog = _bootstrap_runtime()
    from abrip.analytics.overview_summary import compute_overview_summary

    rows = compute_overview_summary(settings, catalog, _parse_date(day), days)
    console.print(f"Synthèse de la vue d'ensemble précalculée : {rows} lignes")


# --- détection -------------------------------------------------------------
@detect_app.command("run")
def detect_run(
    from_: str = typer.Option(..., "--from"),
    to: str = typer.Option(..., "--to"),
    detectors: str | None = typer.Option(None, help="Sous-ensemble de détecteurs"),
    all_regions: bool = typer.Option(False, help="Ne pas restreindre aux AS africains"),
    notify: bool = typer.Option(False, help="Alerter les incidents critiques détectés"),
    warm_stable_pairs: bool = typer.Option(
        False,
        "--warm-stable-pairs",
        help="Mémoriser aussi la stabilité du dernier jour, pour la détection suivante",
    ),
) -> None:
    """Exécute les détecteurs et produit la table des candidats d'anomalie."""
    settings, catalog = _bootstrap_runtime()
    from abrip.anomaly.engine import run_detection, warm_stable_pairs_day

    result = run_detection(
        settings,
        catalog,
        _parse_date(from_),
        _parse_date(to),
        _split(detectors),
        african_only=not all_regions,
    )
    if warm_stable_pairs:
        warm_stable_pairs_day(settings, _parse_date(to))
    if notify:
        from abrip.alerting import load_recent_incidents, notify_incidents

        fenetre = (_parse_date(to) - _parse_date(from_)).days + 2
        incidents = load_recent_incidents(settings, fenetre)
        result["alerting"] = notify_incidents(settings, catalog, incidents)
    evenements = ", ".join(
        f"{nom}={nombre}"
        for nom, nombre in sorted(result.items())
        if isinstance(nombre, int) and nom != "alerting"
    )
    console.print(f"Détection terminée : {evenements or 'aucun événement'}")
    if "alerting" in result:
        alerte = result["alerting"]
        if isinstance(alerte, dict):
            details = ", ".join(f"{nom}={nombre}" for nom, nombre in sorted(alerte.items()))
            console.print(f"Alertes : {details}")
        else:
            console.print(f"Alertes : {alerte}")


@detect_app.command("alert")
def detect_alert(
    days: int = typer.Option(2, min=1, help="Fenêtre d'incidents à considérer"),
) -> None:
    """Envoie les alertes d'incidents pas encore notifiés."""
    settings, catalog = _bootstrap_runtime()
    from abrip.alerting import load_recent_incidents, notify_incidents

    incidents = load_recent_incidents(settings, days)
    console.print(json.dumps(notify_incidents(settings, catalog, incidents), indent=2))


@detect_app.command("list")
def detect_list() -> None:
    """Liste les détecteurs disponibles et leur état."""
    settings, _ = _bootstrap_runtime()
    from abrip.anomaly.engine import DETECTORS

    configs = settings.detection.get("detectors", {})
    table = Table(title="Détecteurs")
    for column in ("Nom", "Actif", "Poids", "Rôle"):
        table.add_column(column)
    for name, klass in DETECTORS.items():
        config = configs.get(name, {})
        doc = (klass.__doc__ or "").strip().split("\n")[0]
        table.add_row(
            name,
            "oui" if config.get("enabled", True) else "non",
            str(config.get("score_weight", klass.default_weight)),
            doc,
        )
    console.print(table)


@detect_app.command("label")
def detect_label(
    event_id: str,
    verdict: str = typer.Option(..., help="legitimate | misconfiguration | malicious | unknown"),
    note: str = typer.Option("", help="Note libre"),
    author: str | None = typer.Option(None, help="Auteur du verdict"),
) -> None:
    """Qualifie un événement pour rendre la précision mesurable (L5)."""
    import getpass

    from abrip.qualification import VERDICTS

    if verdict not in VERDICTS:
        raise typer.BadParameter(f"verdict attendu : {', '.join(VERDICTS)}")
    _settings, catalog = _bootstrap_runtime()
    who = author or getpass.getuser()
    catalog.record_feedback(event_id=event_id, verdict=verdict, author=who, note=note or None)
    console.print(json.dumps({"event_id": event_id, "verdict": verdict, "author": who}, indent=2))


@detect_app.command("precision")
def detect_precision() -> None:
    """Précision par détecteur, calculée sur les événements qualifiés."""
    from abrip.api.deps import DataAccess
    from abrip.qualification import precision_by_detector

    settings, catalog = _bootstrap_runtime()
    data = DataAccess(settings)
    events: list[dict] = []
    if data.exists("events"):
        events = data.query(f"SELECT event_id, detector FROM {data.table('events')}")
    console.print(json.dumps(precision_by_detector(events, catalog.all_feedback()), indent=2))


@detect_app.command("allowlist")
def detect_allowlist() -> None:
    """Affiche les exemptions versionnées (configs/allowlist.yaml)."""
    from abrip.qualification import load_allowlist

    entries = [entry.model_dump() for entry in load_allowlist().entries]
    console.print(json.dumps(entries, indent=2))


@detect_app.command("watch")
def detect_watch(
    minutes: int = typer.Option(5, help="Durée d'une fenêtre de capture, en minutes"),
    iterations: int = typer.Option(1, help="Nombre de fenêtres à traiter avant de s'arrêter"),
    prefixes: str | None = typer.Option(None, help="Filtre de préfixes RIS Live"),
) -> None:
    """Détection en continu sur le flux RIS Live (L7 — granularité).

    Les archives MRT sont publiées avec 5 à 15 minutes de retard minimum : un
    incident bref peut être lissé, ou simplement pas encore visible, avant
    même la publication de l'archive qui le contiendrait. RIS Live pousse les
    messages en direct ; cette commande capture une fenêtre, la cure aussitôt
    (``curate_ris_live_window``, fusion idempotente dans la même couche
    curée que les archives) puis relance la détection — ce qui réduit le délai
    entre l'incident réel et sa détection au temps de capture, plus quelques
    secondes, au lieu d'attendre la prochaine publication d'archive.

    Précision assumée : la détection elle-même continue de s'exécuter à la
    granularité du jour calendaire (comme ``detect run``), pas de la fenêtre
    de 5 minutes — c'est le délai de *disponibilité* de la donnée qui est
    réduit, pas la granularité d'analyse des détecteurs eux-mêmes. Rejouer
    plusieurs fenêtres du même jour est sans risque : la curation est
    idempotente et les identifiants d'événements sont déterministes.
    """
    import asyncio

    settings, catalog = _bootstrap_runtime()
    from abrip.anomaly.engine import run_detection
    from abrip.etl.curate import curate_ris_live_window
    from abrip.ingestion.ris_live import capture

    for i in range(iterations):
        console.print(f"[cyan]Fenêtre {i + 1}/{iterations} — capture {minutes} min…[/cyan]")
        window_start = datetime.now(UTC)
        messages = asyncio.run(capture(settings, duration=minutes * 60, prefixes=_split(prefixes)))
        console.print(f"  messages capturés : {messages}")

        stream_dir = settings.raw_dir / "ris-live" / "stream"
        cutoff = window_start - timedelta(seconds=5)
        jsonl_files = [
            p
            for p in stream_dir.glob("date=*/*.jsonl")
            if datetime.fromtimestamp(p.stat().st_mtime, tz=UTC) >= cutoff
        ]
        curated = {"elements": 0}
        for jsonl_path in jsonl_files:
            report = curate_ris_live_window(settings, catalog, jsonl_path)
            curated["elements"] += report["elements"]
        console.print(f"  éléments curés : {curated['elements']}")

        window_end = datetime.now(UTC)
        result = run_detection(
            settings,
            catalog,
            window_start.date(),
            window_end.date(),
        )
        console.print(
            f"  [green]événements : {result['events']}, incidents : {result['incidents']}[/green]"
        )


# --- démonstration ---------------------------------------------------------
@demo_app.command("bootstrap")
def demo_bootstrap(
    days: int = typer.Option(7, help="Nombre de jours à générer"),
    force: bool = typer.Option(
        False, "--force", help="Écraser un répertoire de données qui n'est pas (que) la démo"
    ),
) -> None:
    """Génère un jeu complet et exécute tout le pipeline dessus."""
    settings, _ = _bootstrap_runtime()
    from abrip.demo.bootstrap import DatasetNotDemoError, bootstrap

    try:
        result = bootstrap(settings, days, force=force)
    except DatasetNotDemoError as error:
        typer.secho(str(error), err=True, fg=typer.colors.RED)
        raise typer.Exit(code=2) from error
    console.print(json.dumps(result, indent=2, default=str))
    console.print("\n[green]Prêt.[/green] Lancer ensuite : abrip api serve")


@demo_app.command("check")
def demo_check() -> None:
    """Dit si le répertoire de données est exactement le jeu de démonstration.

    Code de sortie 0 seulement si c'est le cas. Sinon, liste les fichiers étrangers
    (une vraie synchronisation, un ancien bootstrap…) qui feraient échouer les tests
    de l'API écrits contre les valeurs de la démonstration.
    """
    settings, _ = _bootstrap_runtime()
    from abrip.demo.bootstrap import dataset_state

    state = dataset_state(settings)
    console.print(json.dumps({"data_dir": str(settings.data_dir), **state}, indent=2))
    if state["state"] != "demo":
        raise typer.Exit(code=1)


@demo_app.command("verify")
def demo_verify() -> None:
    """Vérifie que les anomalies plantées ont bien été détectées."""
    settings, _ = _bootstrap_runtime()
    from abrip.demo.bootstrap import verify

    result = verify(settings)
    console.print(json.dumps(result, indent=2, default=str))


# --- API -------------------------------------------------------------------
@api_app.command("serve")
def api_serve(
    host: str | None = typer.Option(None),
    port: int | None = typer.Option(None),
    reload: bool = typer.Option(False, help="Rechargement automatique en développement"),
    workers: int | None = typer.Option(
        None, min=1, help="Processus uvicorn (défaut : api.workers)"
    ),
) -> None:
    """Démarre le service FastAPI."""
    import uvicorn

    settings = get_settings()
    count = settings.api.workers if workers is None else workers
    if count < 1:
        raise typer.BadParameter("--workers doit être au moins 1")
    if reload and count > 1:
        raise typer.BadParameter("--reload et --workers>1 sont incompatibles")
    uvicorn.run(
        "abrip.api.main:create_app",
        factory=True,
        host=host or settings.api.host,
        port=port or settings.api.port,
        reload=reload,
        workers=count,
    )


# --- pipeline --------------------------------------------------------------
@app.command()
def pipeline(
    day: str | None = typer.Option(None, help="Journée à traiter, par défaut hier"),
    synthetic: bool = typer.Option(False),
) -> None:
    """Enchaîne ingestion, curation, indicateurs et détection pour une journée."""
    settings, catalog = _bootstrap_runtime()
    from abrip.analytics.metrics import compute_all
    from abrip.anomaly.engine import run_detection
    from abrip.etl.curate import curate_range

    target = _parse_date(day) if day else date.today() - timedelta(days=1)
    if not synthetic:
        ingest_broker(
            from_=target.isoformat(),
            to=target.isoformat(),
            collectors=None,
            file_type="updates",
            dry_run=False,
        )
    curate_range(settings, catalog, target, target, None, synthetic)
    compute_all(settings, catalog, target, target)
    result = run_detection(settings, catalog, target, target)
    console.print(json.dumps(result, indent=2))


if __name__ == "__main__":
    app()
