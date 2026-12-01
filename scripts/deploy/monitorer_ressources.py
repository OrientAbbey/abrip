"""Exécute une commande en journalisant périodiquement ses ressources.

Destiné aux jobs Linux de GitHub Actions pour distinguer une pression mémoire
(OOM/cgroup) d'un arrêt externe par signal. Les relevés ne remplacent pas les
journaux du runner, mais conservent les dernières mesures avant un SIGTERM.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def _entier_fichier(chemin: Path) -> int | None:
    try:
        valeur = chemin.read_text(encoding="ascii").strip()
    except OSError:
        return None
    if valeur == "max":
        return None
    try:
        return int(valeur)
    except ValueError:
        return None


def _chemin_processus_cgroup(chemin: Path, manette: str) -> str | None:
    try:
        lignes = chemin.read_text(encoding="ascii").splitlines()
    except OSError:
        return None
    for ligne in lignes:
        morceaux = ligne.split(":", 2)
        if len(morceaux) != 3:
            continue
        _, controleurs, chemin_cgroup = morceaux
        if (manette == "v2" and not controleurs) or (
            manette == "v1" and "memory" in controleurs.split(",")
        ):
            morceaux_chemin = [partie for partie in chemin_cgroup.split("/") if partie]
            if ".." not in morceaux_chemin:
                return "/".join(morceaux_chemin)
    return None


def lire_cgroup(
    racine: Path = Path("/sys/fs/cgroup"),
    racine_v1: Path = Path("/sys/fs/cgroup/memory"),
    fichier_processus: Path = Path("/proc/self/cgroup"),
) -> dict[str, Any]:
    """Lit les compteurs mémoire cgroup v2/v1, y compris dans un sous-groupe."""
    chemin_v2 = _chemin_processus_cgroup(fichier_processus, "v2")
    chemin_v1 = _chemin_processus_cgroup(fichier_processus, "v1")
    candidats_v2 = [racine / chemin_v2] if chemin_v2 else []
    candidats_v2.append(racine)
    candidats_v1 = [racine_v1 / chemin_v1] if chemin_v1 else []
    candidats_v1.append(racine_v1)

    racine_mesure = next(
        (candidat for candidat in candidats_v2 if (candidat / "memory.current").exists()),
        None,
    )
    version = 2
    if racine_mesure is None:
        racine_mesure = next(
            (
                candidat
                for candidat in candidats_v1
                if (candidat / "memory.usage_in_bytes").exists()
            ),
            racine_v1,
        )
        version = 1

    if version == 2:
        chemins = {
            "memory_current_bytes": racine_mesure / "memory.current",
            "memory_peak_bytes": racine_mesure / "memory.peak",
            "memory_limit_bytes": racine_mesure / "memory.max",
            "memory_events": racine_mesure / "memory.events",
        }
    else:
        chemins = {
            "memory_current_bytes": racine_mesure / "memory.usage_in_bytes",
            "memory_peak_bytes": racine_mesure / "memory.max_usage_in_bytes",
            "memory_limit_bytes": racine_mesure / "memory.limit_in_bytes",
            "memory_events": racine_mesure / "memory.failcnt",
        }

    mesures: dict[str, Any] = {
        nom: _entier_fichier(chemin) for nom, chemin in chemins.items() if nom != "memory_events"
    }
    try:
        contenu = chemins["memory_events"].read_text(encoding="ascii").splitlines()
    except OSError:
        contenu = []
    if chemins["memory_events"].name == "memory.failcnt":
        mesures["memory_events"] = {"failcnt": _entier_fichier(chemins["memory_events"])}
    else:
        evenements: dict[str, int] = {}
        for ligne in contenu:
            morceaux = ligne.split()
            if len(morceaux) == 2:
                try:
                    evenements[morceaux[0]] = int(morceaux[1])
                except ValueError:
                    continue
        mesures["memory_events"] = evenements
    return mesures


def _lire_disque(racine: Path = Path(".")) -> dict[str, int] | None:
    try:
        usage = shutil.disk_usage(racine)
    except OSError:
        return None
    return {"total_bytes": usage.total, "used_bytes": usage.used, "free_bytes": usage.free}


def lire_memoire_hote(chemin: Path = Path("/proc/meminfo")) -> dict[str, int] | None:
    """Retourne la mémoire totale et disponible de l'hôte Linux."""
    try:
        lignes = chemin.read_text(encoding="ascii").splitlines()
    except OSError:
        return None
    valeurs: dict[str, int] = {}
    for ligne in lignes:
        cle, separateur, valeur = ligne.partition(":")
        if separateur and cle in {"MemTotal", "MemAvailable"}:
            try:
                valeurs[cle] = int(valeur.split()[0]) * 1024
            except (ValueError, IndexError):
                continue
    if len(valeurs) != 2:
        return None
    return {"total_bytes": valeurs["MemTotal"], "available_bytes": valeurs["MemAvailable"]}


def lire_rss_arbre(pid_racine: int) -> dict[str, int] | None:
    """Somme le RSS des processus descendants via /proc, sans dépendance externe."""
    if not Path("/proc").is_dir():
        return None
    try:
        taille_page = os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, OSError, ValueError):
        return None

    processus: dict[int, tuple[int, int]] = {}
    for chemin in Path("/proc").glob("[0-9]*/stat"):
        try:
            contenu = chemin.read_text(encoding="utf-8")
            apres_comm = contenu[contenu.rfind(")") + 2 :].split()
            pid = int(chemin.parent.name)
            parent_pid = int(apres_comm[1])
            rss_pages = int(apres_comm[21])
        except (OSError, ValueError, IndexError):
            continue
        processus[pid] = (parent_pid, rss_pages * taille_page)

    descendants = {pid_racine}
    while True:
        nouveaux = {pid for pid, (parent_pid, _) in processus.items() if parent_pid in descendants}
        nouveaux -= descendants
        if not nouveaux:
            break
        descendants.update(nouveaux)
    rss = [processus[pid][1] for pid in descendants if pid in processus]
    return {"process_count": len(rss), "rss_bytes": sum(rss)}


def _journaliser(evenement: str, phase: str, debut: float, **mesures: Any) -> None:
    entree = {
        "event": evenement,
        "phase": phase,
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "elapsed_seconds": round(time.monotonic() - debut, 1),
        "host_memory": lire_memoire_hote(),
        "cgroup_memory": lire_cgroup(),
        "process_tree": None,
        "disk": _lire_disque(),
        **mesures,
    }
    print(json.dumps(entree, sort_keys=True), flush=True)


def _envoyer_signal(processus: subprocess.Popen[bytes], numero: int) -> None:
    try:
        if os.name == "posix":
            os.killpg(processus.pid, numero)
        else:
            processus.send_signal(numero)
    except ProcessLookupError:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", required=True, help="nom de la phase mesurée")
    parser.add_argument("--interval", type=int, default=30, help="intervalle en secondes")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="commande après --")
    args = parser.parse_args(argv)
    commande = args.command[1:] if args.command[:1] == ["--"] else args.command
    if args.interval < 1 or args.interval > 300:
        parser.error("--interval doit être compris entre 1 et 300 secondes")
    if not commande:
        parser.error("une commande est requise après --")

    debut = time.monotonic()
    try:
        processus = subprocess.Popen(
            commande,
            start_new_session=os.name == "posix",
            creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0),
        )
    except OSError as exc:
        _journaliser("command_start_failed", args.phase, debut, error=str(exc))
        return 127

    anciens_handlers: dict[int, Any] = {}
    signal_recu: int | None = None

    def recevoir_signal(numero: int, _frame: Any) -> None:
        nonlocal signal_recu
        signal_recu = numero

    for numero in (signal.SIGTERM, signal.SIGINT):
        anciens_handlers[numero] = signal.signal(numero, recevoir_signal)

    _journaliser(
        "command_started",
        args.phase,
        debut,
        command=commande[0],
        process_tree=lire_rss_arbre(processus.pid),
    )
    try:
        while True:
            if signal_recu is not None:
                _journaliser(
                    "signal_received",
                    args.phase,
                    debut,
                    signal_number=signal_recu,
                    signal_name=signal.Signals(signal_recu).name,
                    process_tree=lire_rss_arbre(processus.pid),
                )
                _envoyer_signal(processus, signal_recu)
                try:
                    processus.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    if os.name == "posix":
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(processus.pid, signal.SIGKILL)
                    else:
                        processus.kill()
                    # Un enfant tué pendant une pression mémoire peut rester
                    # non récupérable : ne jamais bloquer le job indéfiniment.
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        processus.wait(timeout=10)
                return 128 + signal_recu

            try:
                code = processus.wait(timeout=args.interval)
            except subprocess.TimeoutExpired:
                _journaliser(
                    "resource_sample",
                    args.phase,
                    debut,
                    process_tree=lire_rss_arbre(processus.pid),
                )
                continue

            _journaliser(
                "command_finished",
                args.phase,
                debut,
                exit_code=code,
                process_tree=lire_rss_arbre(processus.pid),
            )
            return code if code >= 0 else 128 - code
    finally:
        for numero, handler in anciens_handlers.items():
            signal.signal(numero, handler)


if __name__ == "__main__":
    sys.exit(main())
