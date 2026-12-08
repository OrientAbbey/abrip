"""Référentiels : validation RPKI et relations inter-AS.

Ce sont les deux briques qui transforment une heuristique en preuve. Elles
méritent donc des tests sur les cas limites, pas seulement sur le cas nominal.
"""

from __future__ import annotations

import polars as pl
import pytest

from abrip.config import get_settings
from abrip.models import Relationship, RpkiStatus
from abrip.reference.history import classify_presence
from abrip.reference.relationships import (
    RelationshipIndex,
    classify_path,
    valley_free_violation,
)
from abrip.reference.rpki import RpkiValidator, parse_roa_payload


@pytest.fixture
def validator() -> RpkiValidator:
    payload = {
        "roas": [
            {"prefix": "197.155.64.0/22", "maxLength": 24, "asn": "AS37100", "ta": "afrinic"},
            {"prefix": "102.64.0.0/12", "maxLength": 12, "asn": "AS36800", "ta": "afrinic"},
        ]
    }
    return RpkiValidator(parse_roa_payload(payload))


class TestRpki:
    def test_annonce_conforme(self, validator):
        assert validator.validate("197.155.64.0/22", 37100) is RpkiStatus.VALID

    def test_origine_non_autorisee(self, validator):
        assert validator.validate("197.155.64.0/22", 45090) is RpkiStatus.INVALID

    def test_sous_prefixe_dans_la_longueur_max(self, validator):
        assert validator.validate("197.155.64.0/24", 37100) is RpkiStatus.VALID

    def test_sous_prefixe_trop_specifique(self, validator):
        # /25 dépasse le maxLength de 24 : invalide même avec la bonne origine.
        assert validator.validate("197.155.64.0/25", 37100) is RpkiStatus.INVALID

    def test_prefixe_sans_roa(self, validator):
        # Cas majoritaire dans la zone AFRINIC : ni preuve à charge ni à décharge.
        assert validator.validate("196.60.0.0/18", 37400) is RpkiStatus.NOT_FOUND

    def test_origine_absente(self, validator):
        assert validator.validate("197.155.64.0/22", None) is RpkiStatus.NOT_FOUND

    def test_asn_sous_forme_entiere(self):
        entries = parse_roa_payload(
            {"roas": [{"prefix": "10.0.0.0/8", "maxLength": 8, "asn": 64512}]}
        )
        assert entries[0].asn == 64512

    def test_validation_par_trame(self, validator):
        frame = pl.DataFrame(
            {
                "prefix": ["197.155.64.0/22", "197.155.64.0/22", "196.60.0.0/18"],
                "origin_asn": [37100, 45090, 37400],
            }
        )
        out = validator.validate_frame(frame)
        statuses = out["rpki_status"].to_list()
        assert statuses == ["valid", "invalid", "not-found"]


@pytest.fixture
def index() -> RelationshipIndex:
    # 174 et 3320 sont fournisseurs de 36800 et 36700 ; 174 et 3320 sont pairs.
    frame = pl.DataFrame(
        {
            # Convention CAIDA serial-2 : as_a est fournisseur de as_b pour p2c.
            "as_a": [174, 3320, 174, 3320, 174],
            "as_b": [36800, 36800, 36700, 36700, 3320],
            "relationship": ["p2c", "p2c", "p2c", "p2c", "p2p"],
        }
    )
    return RelationshipIndex(frame)


class TestClassificationPresence:
    """Une seule règle pour les badges et les compteurs, sur les jours de collecte."""

    DAYS = ("2026-08-24", "2026-08-25", "2026-08-26", "2026-08-27")

    @pytest.mark.parametrize(
        "seen,expected",
        [
            (DAYS, "stable"),
            (DAYS[1:], "new"),
            (DAYS[:-1], "left"),
            ([DAYS[0], DAYS[2], DAYS[3]], "unstable"),
            ([DAYS[1]], "unstable"),
            ([], "unstable"),
        ],
    )
    def test_classification(self, seen, expected):
        assert classify_presence(seen, self.DAYS) == expected

    def test_jours_sans_collecte_ne_comptent_pas_comme_absence(self):
        # Un trou de collecte n'est pas une absence de l'entité.
        assert (
            classify_presence(
                [self.DAYS[0], self.DAYS[2], self.DAYS[3]],
                [self.DAYS[0], self.DAYS[2], self.DAYS[3]],
            )
            == "stable"
        )

    def test_plage_vide(self):
        assert classify_presence([], []) == "stable"


class TestCroisementRpki:
    def test_roa_set_depuis_le_format_rpki_client(self):
        from abrip.reference.rpki import parse_roa_payload, roa_set

        payload = {"roas": [{"asn": 13335, "prefix": "1.0.0.0/24", "maxLength": 24, "ta": "apnic"}]}
        assert roa_set(parse_roa_payload(payload)) == {("1.0.0.0/24", 13335, 24)}

    def test_comparer_roas(self):
        from abrip.reference.rpki import comparer_roas

        primaire = {("10.0.0.0/8", 1, 8), ("10.0.0.0/8", 2, 8), ("192.0.2.0/24", 3, 24)}
        secondaire = {("10.0.0.0/8", 1, 8), ("198.51.100.0/24", 4, 24)}

        rapport = comparer_roas(primaire, secondaire)

        assert rapport["communs"] == 1
        assert rapport["seulement_primaire"] == 2
        assert rapport["seulement_secondaire"] == 1
        assert rapport["exemples_primaire"] == [("10.0.0.0/8", 2, 8), ("192.0.2.0/24", 3, 24)]


class TestSynchronisation:
    def test_telechargement_reessaie_avant_d_echouer(self, tmp_path, monkeypatch):
        from abrip.reference import sync as sync_module

        appels: list[str] = []

        def _faux(url, destination, settings):
            appels.append(url)
            if len(appels) < 3:
                raise RuntimeError("coupure réseau")
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text("ok", encoding="utf-8")
            return destination

        monkeypatch.setattr(sync_module, "_download", _faux)
        monkeypatch.setattr(sync_module.time, "sleep", lambda _: None)
        settings = get_settings().model_copy(deep=True)

        resultat = sync_module._download_avec_reessai(
            "https://exemple/delegated.txt", tmp_path / "delegated.txt", settings
        )

        assert resultat.exists()
        assert len(appels) == 3

    def test_telechargement_echoue_apres_trois_essais(self, tmp_path, monkeypatch):
        from abrip.reference import sync as sync_module

        appels: list[str] = []

        def _faux(url, destination, settings):
            appels.append(url)
            raise RuntimeError("toujours coupé")

        monkeypatch.setattr(sync_module, "_download", _faux)
        monkeypatch.setattr(sync_module.time, "sleep", lambda _: None)
        settings = get_settings().model_copy(deep=True)

        with pytest.raises(RuntimeError):
            sync_module._download_avec_reessai("https://exemple/x", tmp_path / "x", settings)
        assert len(appels) == 3

    def test_irr_utilise_le_plafond_configure(self, monkeypatch):
        from datetime import date

        from abrip.reference import sync as sync_module

        vus: dict[str, int] = {}

        def _prefixes(settings, limit=300):
            vus["limit"] = limit
            return []

        monkeypatch.setattr(sync_module, "_recent_curated_prefixes", _prefixes)
        settings = get_settings().model_copy(deep=True)
        settings.enrichment.irr_max_prefixes = 42

        assert sync_module.sync_irr(settings, date(2026, 12, 8)) == 0
        assert vus["limit"] == 42


class TestRadbWhois:
    def test_parse_des_objets_route(self):
        from abrip.reference.irr import _parse_whois_routes

        texte = (
            "route:      197.155.64.0/22\n"
            "descr:      example\n"
            "origin:     AS30844\n"
            "source:     RADB\n"
            "\n"
            "route6:     2001:db8::/32\n"
            "origin:     AS30844\n"
            "source:     RIPE\n"
            "\n"
            "route:      10.0.0.0/8\n"
            "descr:      sans origine\n"
        )

        assert _parse_whois_routes(texte) == [
            ("197.155.64.0/22", 30844, "radb"),
            ("2001:db8::/32", 30844, "ripe"),
        ]

    def test_client_interroge_par_prefixe(self):
        from abrip.reference.irr import RadbWhoisClient

        requetes: list[str] = []

        def _faux(requete: str) -> str:
            requetes.append(requete)
            if "route6" in requete:
                return "route6: 2001:db8::/32\norigin: AS37000\nsource: RADB\n"
            return "route: 41.0.0.0/8\norigin: AS37000\nsource: RADB\n"

        client = RadbWhoisClient(query=_faux)
        assert client.lookup_routes("41.0.0.0/8") == [("41.0.0.0/8", 37000, "radb")]
        assert client.lookup_routes("2001:db8::/32") == [("2001:db8::/32", 37000, "radb")]
        assert requetes == ["-T route 41.0.0.0/8", "-T route6 2001:db8::/32"]


class TestValleyFree:
    def test_chemin_conforme(self, index):
        # Montée vers un fournisseur puis descente : structure attendue.
        assert valley_free_violation([174, 36800], index) is None

    def test_fuite_de_routes(self, index):
        # 36800 est client de 3320 et de 174 ; réannoncer 174 vers ses pairs
        # revient à offrir du transit gratuit : c'est une fuite.
        path = [3320, 36800, 174, 36700]
        position = valley_free_violation(path, index)
        # La fonction retourne l'indice du lien fautif ; l'AS fuiteur est celui
        # qui ouvre ce lien.
        assert position is not None
        assert path[position] == 36800

    def test_chemin_trop_court(self, index):
        assert valley_free_violation([37100], index) is None

    def test_relations_inconnues_ne_declenchent_rien(self, index):
        # Sans relation connue, on ne conclut pas : l'absence de donnée n'est
        # pas une preuve de violation.
        assert valley_free_violation([64500, 64501, 64502], index) is None

    def test_classification_de_chemin(self, index):
        relations = classify_path([174, 36800], index)
        assert relations == [Relationship.P2C]

    def test_fournisseurs_connus(self, index):
        assert index.providers_of(36800) == {174, 3320}
