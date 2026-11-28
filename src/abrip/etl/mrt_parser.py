"""Accès unifié aux fichiers MRT.

Décision d'architecture centrale du projet (voir ``docs/adr/0001``) : aucun
module en aval ne sait quelle bibliothèque a lu le fichier. Trois
implémentations interchangeables, sélectionnées par configuration :

  - ``bgpkit``   : binding Rust, rapide, installation légère — choix par défaut ;
  - ``mrtparse`` : pur Python, plus lent, aucune dépendance native — repli sûr ;
  - ``synthetic``: générateur de données réalistes, pour la démo et les tests.

``auto`` prend la première implémentation réellement disponible.
"""

from __future__ import annotations

import abc
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from abrip.etl.normalize import to_element_dict
from abrip.logging_conf import get_logger

log = get_logger(__name__)


class MRTParser(abc.ABC):
    """Interface commune. Une implémentation produit des dictionnaires normalisés."""

    name: str = "abstract"

    @abc.abstractmethod
    def available(self) -> bool:
        """La bibliothèque sous-jacente est-elle importable ?"""

    @abc.abstractmethod
    def parse(self, path: Path, collector: str) -> Iterator[dict[str, Any]]:
        """Itère sur les éléments BGP du fichier, sans le charger entièrement."""


class BgpkitParser(MRTParser):
    name = "bgpkit"

    # Champs demandés à `iter_tuple_batches`, dans l'ordre des tuples produits.
    # `as_path` arrive en chaîne, `communities` en liste, `med`/`local_pref` en
    # entiers — mêmes valeurs que `Elem.to_dict()`, sans le dict par élément.
    FIELDS: tuple[str, ...] = (
        "timestamp",
        "elem_type",
        "peer_ip",
        "peer_asn",
        "prefix",
        "as_path",
        "next_hop",
        "communities",
        "med",
        "local_pref",
    )
    BATCH_SIZE = 20_000

    def available(self) -> bool:
        try:
            import pybgpkit_parser  # noqa: F401
        except ImportError:
            return False
        return True

    def parse(self, path: Path, collector: str) -> Iterator[dict[str, Any]]:
        from pybgpkit_parser import Parser

        # pybgpkit-parser >= 0.24 : `Parser` est itérable et expose
        # `iter_tuple_batches(fields, batch_size)`. On évite ainsi un dict
        # Python par élément (`to_dict()`), qui dominait le temps de curation.
        parser = Parser(url=str(path))
        for batch in parser.iter_tuple_batches(list(self.FIELDS), self.BATCH_SIZE):
            for values in batch:
                record = to_element_dict(
                    timestamp=values[0],
                    collector=collector,
                    peer_asn=values[3],
                    peer_ip=values[2] or "",
                    elem_type=values[1] or "A",
                    prefix=values[4] or "",
                    as_path=values[5],
                    next_hop=values[6],
                    communities=values[7],
                    med=values[8],
                    local_pref=values[9],
                    source_file=path.name,
                )
                if record is not None:
                    yield record


class MrtparseParser(MRTParser):
    """Repli pur Python. Plus lent d'un ordre de grandeur, mais toujours installable."""

    name = "mrtparse"

    def available(self) -> bool:
        try:
            import mrtparse  # noqa: F401
        except ImportError:
            return False
        return True

    def parse(self, path: Path, collector: str) -> Iterator[dict[str, Any]]:
        from mrtparse import Reader

        for entry in Reader(str(path)):
            data = entry.data
            subtype = _first(data.get("subtype", {}))
            timestamp = _first_key(data.get("timestamp", {}))
            if subtype in ("BGP4MP_MESSAGE", "BGP4MP_MESSAGE_AS4"):
                yield from self._parse_update(data, collector, timestamp, path.name)
            elif "rib_entries" in data:
                yield from self._parse_rib(data, collector, timestamp, path.name)

    def _parse_update(
        self, data: dict, collector: str, timestamp: Any, filename: str
    ) -> Iterator[dict[str, Any]]:
        message = data.get("bgp_message", {})
        peer_asn = data.get("peer_as")
        peer_ip = data.get("peer_ip", "")
        attributes = _attributes(message.get("path_attributes", []))

        for withdrawn in message.get("withdrawn_routes", []):
            record = to_element_dict(
                timestamp=timestamp,
                collector=collector,
                peer_asn=peer_asn,
                peer_ip=peer_ip,
                elem_type="W",
                prefix=_cidr(withdrawn),
                source_file=filename,
            )
            if record:
                yield record

        for nlri in message.get("nlri", []):
            record = to_element_dict(
                timestamp=timestamp,
                collector=collector,
                peer_asn=peer_asn,
                peer_ip=peer_ip,
                elem_type="A",
                prefix=_cidr(nlri),
                as_path=attributes.get("as_path"),
                next_hop=attributes.get("next_hop"),
                communities=attributes.get("communities"),
                med=attributes.get("med"),
                source_file=filename,
            )
            if record:
                yield record

    def _parse_rib(
        self, data: dict, collector: str, timestamp: Any, filename: str
    ) -> Iterator[dict[str, Any]]:
        prefix = _cidr(data)
        for entry in data.get("rib_entries", []):
            attributes = _attributes(entry.get("path_attributes", []))
            record = to_element_dict(
                timestamp=entry.get("originated_time", timestamp),
                collector=collector,
                peer_asn=entry.get("peer_index"),
                peer_ip="",
                elem_type="R",
                prefix=prefix,
                as_path=attributes.get("as_path"),
                next_hop=attributes.get("next_hop"),
                communities=attributes.get("communities"),
                source_file=filename,
            )
            if record:
                yield record


class SyntheticParser(MRTParser):
    """Génère un flux BGP réaliste sans aucun fichier.

    Sert à deux choses : permettre à un évaluateur de lancer la plateforme
    immédiatement, et fournir aux tests un jeu contenant des anomalies connues
    (MOAS, fuite de routes, pic de churn) dont on vérifie qu'elles sont bien
    détectées.
    """

    name = "synthetic"

    def available(self) -> bool:
        return True

    def parse(self, path: Path, collector: str) -> Iterator[dict[str, Any]]:
        from abrip.demo.generator import generate_elements

        seed = abs(hash(path.name)) % (2**32)
        yield from generate_elements(collector=collector, seed=seed, source_file=path.name)


_IMPLEMENTATIONS: dict[str, type[MRTParser]] = {
    "bgpkit": BgpkitParser,
    "mrtparse": MrtparseParser,
    "synthetic": SyntheticParser,
}

_PREFERENCE: tuple[str, ...] = ("bgpkit", "mrtparse", "synthetic")


def get_parser(name: str = "auto") -> MRTParser:
    if name != "auto":
        parser = _IMPLEMENTATIONS[name]()
        if not parser.available():
            raise RuntimeError(
                f"Parseur '{name}' indisponible. Installer l'extra correspondant "
                f"(pip install -e '.[{name}]') ou choisir etl.parser: auto."
            )
        return parser

    # Le parseur synthétique ne doit jamais être choisi par `auto` sur de vraies
    # archives : il générerait des données factices et laisserait croire que
    # l'ingestion a réussi. Il reste disponible uniquement sur demande explicite.
    for candidate in _PREFERENCE[:-1]:
        parser = _IMPLEMENTATIONS[candidate]()
        if parser.available():
            if candidate != _PREFERENCE[0]:
                log.warning(
                    "repli de parseur: %s (le parseur préféré n'est pas installé)",
                    candidate,
                    extra={"parser": candidate},
                )
            return parser
    raise RuntimeError(
        "Aucun parseur MRT réel disponible. Installer l'extra bgpkit "
        "(uv sync --extra bgpkit) ou mrtparse (uv sync --extra mrt)."
    )


# --- utilitaires mrtparse -------------------------------------------------
def _first(mapping: dict) -> str:
    return next(iter(mapping.values()), "") if isinstance(mapping, dict) else str(mapping)


def _first_key(mapping: dict) -> Any:
    return next(iter(mapping.keys()), None) if isinstance(mapping, dict) else mapping


def _cidr(item: dict) -> str:
    return f"{item.get('prefix', '')}/{item.get('length', item.get('prefix_length', 0))}"


def _attributes(path_attributes: list[dict]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for attribute in path_attributes:
        kind = _first(attribute.get("type", {}))
        value = attribute.get("value")
        if kind == "AS_PATH":
            segments: list[str] = []
            for segment in value or []:
                segments.extend(str(v) for v in segment.get("value", []))
            out["as_path"] = segments
        elif kind == "NEXT_HOP":
            out["next_hop"] = value
        elif kind == "COMMUNITY":
            out["communities"] = value
        elif kind == "MULTI_EXIT_DISC":
            out["med"] = value
    return out
