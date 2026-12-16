"""Accès aux données depuis l'API.

Choix assumé : l'API interroge les Parquet en SQL via DuckDB plutôt que de
recharger des DataFrames. DuckDB ne lit que les colonnes et les fragments
nécessaires, ce qui tient la cible de p95 sans serveur de base de données.

L'API est **strictement en lecture**. Aucune route n'écrit, aucune route
n'exécute du SQL fourni par l'appelant.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import hmac
import re
import threading
import time
from collections.abc import Callable
from typing import Any

import duckdb
from fastapi import Header, HTTPException, Request, status

from abrip.config import Settings, get_settings
from abrip.logging_conf import get_logger
from abrip.storage.remote import load_manifest

log = get_logger(__name__)

# Tables exposées : nom logique -> (répertoire racine, sous-chemin)
TABLES: dict[str, tuple[str, str]] = {
    "bgp_elements": ("curated", "bgp_elements/**/*.parquet"),
    "rib_snapshots": ("curated", "rib_snapshots/**/*.parquet"),
    "events": ("analytics", "events/*.parquet"),
    "incidents": ("analytics", "incidents/*.parquet"),
    "metric_churn_prefix": ("analytics", "metric_churn_prefix/**/*.parquet"),
    "metric_churn_asn": ("analytics", "metric_churn_asn/**/*.parquet"),
    "metric_visibility": ("analytics", "metric_visibility/**/*.parquet"),
    "metric_aspath": ("analytics", "metric_aspath/**/*.parquet"),
    "metric_upstream": ("analytics", "metric_upstream/**/*.parquet"),
    "metric_country": ("analytics", "metric_country/**/*.parquet"),
    "metric_coverage": ("analytics", "metric_coverage/**/*.parquet"),
    "metric_rpki_coverage": ("analytics", "metric_rpki_coverage/**/*.parquet"),
    "daily_prefix_origin": ("analytics", "daily_prefix_origin/**/*.parquet"),
    "daily_adjacency": ("analytics", "daily_adjacency/**/*.parquet"),
    "asn_prefix_stats": ("analytics", "asn_prefix_stats/**/*.parquet"),
    "overview_summary": ("analytics", "overview_summary/**/*.parquet"),
    "ref_asn": ("reference", "ref_asn/*.parquet"),
    "ref_roa": ("reference", "ref_roa/*.parquet"),
    "ref_as_rel": ("reference", "ref_as_rel/*.parquet"),
    "ref_as_org": ("reference", "ref_as_org/*.parquet"),
    "ref_irr_route": ("reference", "ref_irr_route/*.parquet"),
    "ref_anycast": ("reference", "ref_anycast/*.parquet"),
    "ref_as_rel_evidence": ("reference", "ref_as_rel_evidence/*.parquet"),
}


class DataUnavailable(HTTPException):
    """503 explicite : la table n'existe pas encore, et on dit quoi lancer."""

    def __init__(self, table: str, command: str) -> None:
        super().__init__(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "data_unavailable",
                "message": f"La table '{table}' n'a pas encore été produite.",
                "details": {"run": command},
            },
        )


COMMAND_HINTS: dict[str, str] = {
    "bgp_elements": "abrip etl curate --from <date> --to <date>",
    "rib_snapshots": "abrip etl curate --from <date> --to <date>",
    "events": "abrip detect run --from <date> --to <date>",
    "incidents": "abrip detect run --from <date> --to <date>",
    "ref_asn": "abrip reference sync --sources afrinic",
    "ref_roa": "abrip reference sync --sources rpki",
    "ref_as_rel": "abrip reference sync --sources caida",
}


class DataAccess:
    """Façade SQL sur les Parquet. Une instance par application."""

    def __init__(self, settings: Settings, manifest: dict[str, list[str]] | None = None) -> None:
        self.settings = settings
        self._roots = {
            "curated": settings.curated_dir,
            "analytics": settings.analytics_dir,
            "reference": settings.reference_dir,
            "raw": settings.raw_dir,
        }
        self._cache: dict[str, tuple[float, Any]] = {}
        self.remote_base = (
            settings.remote_data_url.rstrip("/") if settings.remote_data_url else None
        )
        self.remote_token = settings.remote_data_token
        # `manifest` est injectable pour les tests ; en production il est lu une
        # seule fois au démarrage depuis le dataset HTTPS.
        self._manifest = (
            manifest
            if manifest is not None
            else (load_manifest(self.remote_base, self.remote_token) if self.remote_base else None)
        )
        if self._manifest and settings.api.max_days > 0:
            self._manifest = limiter_manifeste(self._manifest, settings.api.max_days)
        # Une base DuckDB unique, un curseur par thread : les curseurs sont
        # indépendants mais partagent le cache de fichiers distants et le
        # gestionnaire mémoire. Une connexion complète par thread multipliait
        # ces caches et faisait dépasser les 512 Mo de l'hébergeur gratuit.
        self._local = threading.local()
        self._base: duckdb.DuckDBPyConnection | None = None
        self._base_lock = threading.Lock()

    # --- résolution des chemins -----------------------------------------
    def glob_for(self, table: str) -> str:
        if table not in TABLES:
            raise HTTPException(
                status_code=404,
                detail={"code": "unknown_table", "message": f"Table inconnue : {table}"},
            )
        root_name, pattern = TABLES[table]
        return str(self._roots[root_name] / pattern)

    def exists(self, table: str) -> bool:
        if self.remote_base is not None:
            return bool(self._manifest and self._manifest.get(table))
        root_name, pattern = TABLES[table]
        base = self._roots[root_name] / pattern.split("/")[0]
        return base.exists() and any(base.rglob("*.parquet"))

    def manifest_paths(self, table: str) -> list[str]:
        """Chemins des fichiers d'une table (manifeste en distant, disque local sinon)."""
        if self.remote_base is not None:
            return list(self._manifest.get(table, [])) if self._manifest else []
        root_name, pattern = TABLES[table]
        base = self._roots[root_name] / pattern.split("/")[0]
        return [str(path) for path in sorted(base.rglob("*.parquet"))]

    def partition_values(self, table: str, key: str) -> set[str]:
        """Retourne les valeurs d'une partition Hive (par ex. ``date=...``)."""
        if table not in TABLES:
            raise HTTPException(
                status_code=404,
                detail={"code": "unknown_table", "message": f"Table inconnue : {table}"},
            )
        if self.remote_base is not None:
            paths = self._manifest.get(table, []) if self._manifest else []
            return {
                segment.split("=", 1)[1]
                for path in paths
                for segment in path.split("/")
                if segment.startswith(f"{key}=")
            }

        root_name, pattern = TABLES[table]
        base = self._roots[root_name] / pattern.split("/")[0]
        return {
            partition.name.split("=", 1)[1]
            for partition in base.glob(f"{key}=*")
            if partition.is_dir()
        }

    def require(self, table: str) -> str:
        if not self.exists(table):
            raise DataUnavailable(table, COMMAND_HINTS.get(table, "abrip demo bootstrap"))
        return self.glob_for(table)

    # --- exécution --------------------------------------------------------
    def _base_connection(self) -> duckdb.DuckDBPyConnection:
        """Connexion DuckDB unique (réglages et secrets au niveau de la base)."""
        with self._base_lock:
            if self._base is None:
                base = duckdb.connect(database=":memory:")
                # Par défaut DuckDB réclame ~80 % de la RAM : sur un hébergeur à
                # 512 Mo, une requête distante tuait le processus (OOM Render).
                base.execute("SET memory_limit = ?", [self.settings.api.duckdb_memory_limit])
                base.execute("SET threads = 1")
                base.execute(f"SET temp_directory = '{_temp_dir()}'")
                # Cache de fichiers distants non borné par memory_limit : le
                # désactiver évite qu'il enfle au fil des milliers de fichiers.
                with contextlib.suppress(duckdb.Error):
                    base.execute("SET enable_external_file_cache = false")
                if self.remote_base is not None:
                    base.execute("INSTALL httpfs")
                    base.execute("LOAD httpfs")
                    if self.remote_token:
                        token = self.remote_token.replace("'", "''")
                        base.execute(
                            f"CREATE SECRET abrip_http_auth (TYPE http, BEARER_TOKEN '{token}')"
                        )
                self._base = base
            return self._base

    def _connection(self) -> duckdb.DuckDBPyConnection:
        con = getattr(self._local, "con", None)
        if con is None:
            con = self._base_connection().cursor()
            self._local.con = con
        return con

    def query(self, sql: str, params: list[Any] | None = None) -> list[dict[str, Any]]:
        cursor = self._connection().execute(sql, params or [])
        columns = [d[0] for d in cursor.description]
        return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]

    def scalar(self, sql: str, params: list[Any] | None = None) -> Any:
        rows = self.query(sql, params)
        return next(iter(rows[0].values())) if rows else None

    def table(self, name: str) -> str:
        """Retourne une expression SQL lisible pour une table exposée."""
        if self.remote_base is not None:
            if not self.exists(name):
                raise DataUnavailable(name, COMMAND_HINTS.get(name, "abrip etl curate"))
            paths = self._manifest[name]  # type: ignore[index]
            sources = ", ".join(f"'{path}'" for path in paths)
            return f"read_parquet([{sources}], union_by_name=true)"
        return f"read_parquet('{self.require(name)}', union_by_name=true)"

    def optional_table(self, name: str) -> str | None:
        return self.table(name) if self.exists(name) else None

    # --- cache -------------------------------------------------------------
    def cached(self, key: str, producer: Callable[[], Any]) -> Any:
        ttl = self.settings.api.cache_ttl_seconds
        now = time.monotonic()
        hit = self._cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
        value = producer()
        self._cache[key] = (now, value)
        return value

    def invalidate(self) -> None:
        self._cache.clear()


@functools.lru_cache(maxsize=1)
def get_data_access() -> DataAccess:
    return DataAccess(get_settings())


_DATE_DANS_CHEMIN = re.compile(r"date=(\d{4}-\d{2}-\d{2})")


def limiter_manifeste(manifest: dict[str, list[str]], max_days: int) -> dict[str, list[str]]:
    """Ne garde que les ``max_days`` derniers jours du manifeste (0 = tout).

    Les chemins sans partition datée (tables à plat : événements, incidents)
    sont conservés : ils couvrent déjà tout l'historique utile.
    """
    if max_days <= 0:
        return manifest
    jours = sorted(
        {
            match.group(1)
            for chemins in manifest.values()
            for chemin in chemins
            for match in [_DATE_DANS_CHEMIN.search(chemin)]
            if match
        }
    )
    if not jours:
        return manifest
    from datetime import date, timedelta

    coupure = (date.fromisoformat(jours[-1]) - timedelta(days=max_days - 1)).isoformat()
    limite: dict[str, list[str]] = {}
    for table, chemins in manifest.items():
        gardes = [
            chemin
            for chemin in chemins
            if (match := _DATE_DANS_CHEMIN.search(chemin)) is None or match.group(1) >= coupure
        ]
        if gardes:
            limite[table] = gardes
    return limite


def _temp_dir() -> str:
    """Répertoire de débordement DuckDB (disque éphémère de l'hébergeur)."""
    import tempfile

    return tempfile.gettempdir().replace("'", "''")


def api_key_matches(expected: str | None, provided: str | None) -> bool:
    """Compare deux clés sans fuir leur contenu par le temps de comparaison.

    On compare des empreintes de même longueur plutôt que les chaînes : la clé
    configurée n'influe ainsi ni sur la durée ni sur la longueur observée.
    """
    if not expected:
        return True  # authentification désactivée (usage local)

    def digest(value: str | None) -> bytes:
        return hashlib.sha256((value or "").encode("utf-8")).digest()

    return hmac.compare_digest(digest(provided), digest(expected))


# Chemins joignables sans clé : la sonde de santé de l'hébergeur (Render,
# Kubernetes…) ne peut pas envoyer d'en-tête, et `/api/health` n'expose que la
# présence des couches, jamais une donnée.
_CHEMINS_SANS_CLE = frozenset({"/api/health"})


def verify_api_key(request: Request, x_api_key: str | None = Header(default=None)) -> None:
    """Clé API optionnelle. Désactivée par défaut, pour ne pas gêner l'usage local."""
    chemin = request.url.path
    # Seule l'API est protégée : le frontend statique ne contient aucune donnée,
    # et le protéger empêcherait même de charger la page où saisir la clé.
    if chemin in _CHEMINS_SANS_CLE or not chemin.startswith("/api"):
        return
    if not api_key_matches(get_settings().api.api_key, x_api_key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "unauthorized", "message": "Clé API absente ou invalide."},
        )


def clamp_limit(limit: int) -> int:
    return max(1, min(limit, get_settings().api.max_page_size))
