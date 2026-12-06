"""Durcissement HTTP : en-têtes de réponse et clé API comparée en temps constant."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from abrip.api import deps
from abrip.api.deps import api_key_matches
from abrip.api.main import create_app
from abrip.config import get_settings


@pytest.fixture(scope="module")
def client() -> TestClient:
    return TestClient(create_app())


def test_api_key_matches_sans_cle_configuree():
    assert api_key_matches(None, None)
    assert api_key_matches(None, "nimportequoi")


def test_api_key_matches_avec_cle():
    assert api_key_matches("secret", "secret")
    assert not api_key_matches("secret", None)
    assert not api_key_matches("secret", "secret!")
    assert not api_key_matches("secret", "autre")


class TestEnTetesDeSecurite:
    # `/` n'est pas testé ici : il ne répond que si `frontend/dist` est compilé,
    # ce qui n'est pas le cas du job Python en CI. Le middleware est global,
    # donc une réponse d'API et une réponse d'erreur suffisent à le couvrir.
    @pytest.mark.parametrize(("path", "status"), [("/api/health", 200), ("/api/inconnue", 404)])
    def test_en_tetes_present_sur_api_et_erreurs(self, client, path, status):
        response = client.get(path)
        assert response.status_code == status
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["X-Frame-Options"] == "DENY"
        assert response.headers["Referrer-Policy"] == "no-referrer"
        assert "camera=()" in response.headers["Permissions-Policy"]


class TestCSP:
    @pytest.fixture
    def client_avec_spa(self, tmp_path):
        (tmp_path / "index.html").write_text("<!doctype html><html><body></body></html>", "utf-8")
        settings = get_settings().model_copy(deep=True)
        settings.api.static_dir = str(tmp_path)
        return TestClient(create_app(settings))

    def test_csp_sur_le_html_de_la_spa(self, client_avec_spa):
        response = client_avec_spa.get("/")
        assert response.status_code == 200
        csp = response.headers["content-security-policy"]
        assert "default-src 'self'" in csp
        assert "script-src 'self'" in csp
        assert "img-src 'self' data: blob:" in csp
        assert "object-src 'none'" in csp

    def test_pas_de_csp_sur_l_api(self, client_avec_spa):
        response = client_avec_spa.get("/api/health")
        assert response.status_code == 200
        assert "content-security-policy" not in response.headers

    def test_head_sur_la_racine_repond_200(self, client_avec_spa):
        # Render sonde le port avec un HEAD / : un 405 est un faux signal.
        response = client_avec_spa.head("/")
        assert response.status_code == 200
        assert response.content == b""

    def test_head_sur_une_route_api_inconnue_repond_404(self, client_avec_spa):
        assert client_avec_spa.head("/api/inconnue").status_code == 404


class TestCleApi:
    @pytest.fixture
    def protege(self, monkeypatch):
        settings = get_settings().model_copy(deep=True)
        settings.api.api_key = "cle-de-test"
        monkeypatch.setattr(deps, "get_settings", lambda: settings)
        return TestClient(create_app(settings))

    def test_sante_accessibles_sans_cle(self, protege):
        # La sonde de santé de l'hébergeur ne peut pas envoyer d'en-tête.
        assert protege.get("/api/health").status_code == 200

    def test_mauvaise_cle_est_refusee(self, protege):
        response = protege.get("/api/openapi.json", headers={"x-api-key": "mauvaise"})
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "unauthorized"

    def test_bonne_cle_est_acceptee(self, protege):
        assert (
            protege.get("/api/openapi.json", headers={"x-api-key": "cle-de-test"}).status_code
            == 200
        )

    def test_metriques_sont_aussi_protegees(self, protege):
        assert protege.get("/api/metrics").status_code == 401
        assert protege.get("/api/metrics", headers={"x-api-key": "cle-de-test"}).status_code == 200

    def test_frontend_statique_non_protege(self, tmp_path, monkeypatch):
        # La page statique doit se charger sans clé : c'est elle qui sert à la
        # saisir. Seules les routes /api/* (hors santé) sont protégées.
        (tmp_path / "index.html").write_text("<html></html>", "utf-8")
        settings = get_settings().model_copy(deep=True)
        settings.api.api_key = "cle-de-test"
        settings.api.static_dir = str(tmp_path)
        monkeypatch.setattr(deps, "get_settings", lambda: settings)
        client = TestClient(create_app(settings))

        assert client.get("/").status_code == 200
        assert client.get("/api/openapi.json").status_code == 401

    def test_documentation_est_aussi_protegee(self, protege):
        assert protege.get("/api/openapi.json").status_code == 401
        assert (
            protege.get("/api/openapi.json", headers={"x-api-key": "cle-de-test"}).status_code
            == 200
        )
