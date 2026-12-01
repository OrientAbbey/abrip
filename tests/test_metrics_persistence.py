from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import polars as pl
import pytest

from abrip.analytics import metrics as metrics_module
from abrip.analytics.metrics import _by_day, _EcritureParLots, _persist
from abrip.api.deps import TABLES
from abrip.storage.parquet import list_partition_collectors


class _Catalog:
    def __init__(self) -> None:
        self.partitions: list[tuple[str, str, int, int, str]] = []

    def register_partition(
        self, table_name: str, path: str, rows: int, size_bytes: int, run_id: str
    ) -> None:
        self.partitions.append((table_name, path, rows, size_bytes, run_id))


def _settings(tmp_path) -> SimpleNamespace:
    return SimpleNamespace(analytics_dir=tmp_path / "analytics")


def _metric(day: int, value: int) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "window_start": [datetime(2026, 8, day)],
            "origin_asn": [37100],
            "observations": [value],
        }
    )


def test_persist_conserve_les_autres_jours_lors_d_un_recalcul(tmp_path):
    settings = _settings(tmp_path)
    catalog = _Catalog()

    assert (
        _persist(
            settings,
            catalog,
            "metric_upstream",
            pl.concat([_metric(24, 4), _metric(25, 8)]),
            "run-1",
        )
        == 2
    )
    assert _persist(settings, catalog, "metric_upstream", _metric(24, 7), "run-2") == 1

    files = sorted((settings.analytics_dir / "metric_upstream").glob("date=*/*.parquet"))
    saved = pl.read_parquet(files).sort("window_start")
    assert saved.get_column("observations").to_list() == [7, 8]
    assert [partition[1].split("date=")[-1] for partition in catalog.partitions[-1:]] == [
        "2026-08-24"
    ]


def test_persist_migre_les_anciennes_metriques_a_plat(tmp_path):
    settings = _settings(tmp_path)
    catalog = _Catalog()
    legacy = settings.analytics_dir / "metric_upstream"
    legacy.mkdir(parents=True)
    pl.concat([_metric(24, 4), _metric(25, 8)]).write_parquet(legacy / "part-00000.parquet")

    _persist(settings, catalog, "metric_upstream", _metric(26, 12), "run-3")

    assert not list(legacy.glob("*.parquet"))
    saved = pl.read_parquet(sorted(legacy.glob("date=*/*.parquet"))).sort("window_start")
    assert saved.get_column("observations").to_list() == [4, 8, 12]


def test_by_day_ne_recopie_pas_une_journee_unique():
    frame = pl.concat([_metric(24, 4), _metric(24, 8)])

    jours = _by_day(frame, "window_start")

    assert [jour for jour, _ in jours] == ["2026-08-24"]
    # Aucune copie : c'est ce qui évite de doubler le pic mémoire à l'écriture.
    assert jours[0][1] is frame


def test_by_day_decoupe_toujours_plusieurs_journees():
    frame = pl.concat([_metric(24, 4), _metric(25, 8), _metric(25, 12)])

    jours = dict(_by_day(frame, "window_start"))

    assert sorted(jours) == ["2026-08-24", "2026-08-25"]
    assert jours["2026-08-25"].get_column("observations").to_list() == [8, 12]


def _ecriture(tmp_path) -> _EcritureParLots:
    return _EcritureParLots(_settings(tmp_path), _Catalog(), "metric_churn_prefix", "run-4")


def test_ecriture_par_lots_conserve_tous_les_fragments(tmp_path):
    ecriture = _ecriture(tmp_path)
    ecriture.ajouter(_metric(24, 4))
    ecriture.ajouter(_metric(24, 8))

    assert ecriture.fermer() == 2

    fichiers = sorted(
        (tmp_path / "analytics" / "metric_churn_prefix" / "date=2026-08-24").glob("*.parquet")
    )
    assert len(fichiers) == 2
    saved = pl.read_parquet(fichiers).sort("observations")
    assert saved.get_column("observations").to_list() == [4, 8]


def test_ecriture_lazy_vide_ne_cree_pas_de_partition(tmp_path):
    settings = _settings(tmp_path)
    ecriture = _ecriture(tmp_path)

    ecriture.ajouter_lazy(_metric(24, 4).filter(pl.lit(False)).lazy())

    assert ecriture.fermer() == 0
    assert not (settings.analytics_dir / "metric_churn_prefix").exists()


def test_ecriture_lazy_partitionne_et_ecrit_sans_materialiser_le_resultat(tmp_path):
    catalog = _Catalog()
    ecriture = _EcritureParLots(_settings(tmp_path), catalog, "metric_churn_prefix", "run-lazy")
    lazy = pl.concat([_metric(24, 4), _metric(25, 8)]).lazy()

    ecriture.ajouter_lazy(lazy)

    assert ecriture.fermer() == 2
    racine = tmp_path / "analytics" / "metric_churn_prefix"
    jours = sorted(path.name for path in racine.glob("date=*"))
    assert jours == ["date=2026-08-24", "date=2026-08-25"]
    assert pl.read_parquet(racine / "date=2026-08-24" / "*.parquet").get_column(
        "observations"
    ).to_list() == [4]
    assert pl.read_parquet(racine / "date=2026-08-25" / "*.parquet").get_column(
        "observations"
    ).to_list() == [8]
    assert sorted(
        (partition[1].split("date=")[-1], partition[2]) for partition in catalog.partitions
    ) == [
        ("2026-08-24", 1),
        ("2026-08-25", 1),
    ]
    assert not list(tmp_path.glob(".*-staging-*"))


def test_ecriture_lazy_preserve_les_fragments_si_le_calcul_echoue(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    premier = _ecriture(tmp_path)
    premier.ajouter(_metric(24, 4))
    premier.fermer()
    chemin = next(
        (settings.analytics_dir / "metric_churn_prefix" / "date=2026-08-24").glob("*.parquet")
    )
    avant = pl.read_parquet(chemin)

    def fail_sink(*args, **kwargs):
        raise RuntimeError("sink failed")

    monkeypatch.setattr(metrics_module.pl.LazyFrame, "sink_parquet", fail_sink)
    ecriture = _ecriture(tmp_path)
    with pytest.raises(RuntimeError, match="sink failed"):
        ecriture.ajouter_lazy(pl.DataFrame(_metric(24, 9)).lazy())
    ecriture.annuler()

    assert pl.read_parquet(chemin).equals(avant)
    assert not list(tmp_path.glob(".*-staging-*"))


def test_ecriture_par_lots_remplace_les_fragments_d_un_run_precedent(tmp_path):
    premiere = _ecriture(tmp_path)
    premiere.ajouter(_metric(24, 4))
    premiere.ajouter(_metric(24, 8))
    premiere.fermer()

    seconde = _ecriture(tmp_path)
    seconde.ajouter(_metric(24, 7))
    assert seconde.fermer() == 1

    fichiers = sorted(
        (tmp_path / "analytics" / "metric_churn_prefix" / "date=2026-08-24").glob("*.parquet")
    )
    assert len(fichiers) == 1
    saved = pl.read_parquet(fichiers)
    assert saved.get_column("observations").to_list() == [7]


def test_ecriture_lazy_restaure_les_jours_deja_publies_si_catalogue_echoue(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    catalog = _Catalog()
    premier = _EcritureParLots(settings, catalog, "metric_churn_prefix", "run-before")
    premier.ajouter(_metric(24, 4))
    premier.ajouter(_metric(25, 5))
    premier.fermer()
    racine = settings.analytics_dir / "metric_churn_prefix"
    avant = {
        path.relative_to(racine): pl.read_parquet(path) for path in racine.glob("date=*/*.parquet")
    }

    class FailingCatalog(_Catalog):
        calls = 0

        def register_partition(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError("catalog failed")
            super().register_partition(*args, **kwargs)

    candidat = _EcritureParLots(settings, FailingCatalog(), "metric_churn_prefix", "run-after")
    candidat.ajouter_lazy(pl.concat([_metric(24, 9), _metric(25, 10)]).lazy())
    with pytest.raises(RuntimeError, match="catalog failed"):
        candidat.fermer()

    apres = {
        path.relative_to(racine): pl.read_parquet(path) for path in racine.glob("date=*/*.parquet")
    }
    assert set(apres) == set(avant)
    for path in avant:
        assert apres[path].equals(avant[path])
    assert not list(tmp_path.glob(".*-staging-*"))


def test_ecriture_par_lots_enregistre_les_lignes_cumulees(tmp_path):
    catalog = _Catalog()
    ecriture = _EcritureParLots(_settings(tmp_path), catalog, "metric_churn_prefix", "run-5")
    ecriture.ajouter(_metric(24, 4))
    ecriture.ajouter(_metric(24, 8))
    ecriture.fermer()

    table, chemin, rows, taille, _ = catalog.partitions[-1]
    assert (table, rows) == ("metric_churn_prefix", 2)
    assert chemin.endswith("date=2026-08-24")
    assert taille > 0


def test_collecteurs_lus_dans_les_repertoires_sans_decoder_les_fichiers(tmp_path):
    for nom in ("rrc19", "rrc00"):
        dossier = tmp_path / "bgp_elements" / "date=2026-08-24" / f"collector={nom}"
        dossier.mkdir(parents=True)
        # Fichier illisible : s'il était ouvert, la liste échouerait.
        (dossier / "part-00000.parquet").write_text("pas du parquet", encoding="utf-8")

    assert list_partition_collectors(tmp_path, "bgp_elements") == ["rrc00", "rrc19"]


def test_collecteurs_sans_partition_par_collecteur_retourne_none(tmp_path):
    dossier = tmp_path / "bgp_elements" / "date=2026-08-24"
    dossier.mkdir(parents=True)
    (dossier / "part-00000.parquet").write_text("pas du parquet", encoding="utf-8")

    assert list_partition_collectors(tmp_path, "bgp_elements") is None


def test_collecteurs_hors_fenetre_de_dates_retourne_none(tmp_path):
    # Pas de collecteur retenu : l'appelant doit produire l'erreur « aucune
    # partition » plutôt qu'une métrique vide.
    for jour in ("2026-08-24", "2026-08-25"):
        for nom in ("rrc00", "rrc19"):
            (tmp_path / "bgp_elements" / f"date={jour}" / f"collector={nom}").mkdir(parents=True)

    assert list_partition_collectors(tmp_path, "bgp_elements", date_from="2026-09-01") is None
    assert list_partition_collectors(tmp_path, "bgp_elements", date_to="2026-08-23") is None
    assert list_partition_collectors(
        tmp_path, "bgp_elements", date_from="2026-08-24", date_to="2026-08-24"
    ) == ["rrc00", "rrc19"]


def test_api_lit_les_metriques_dans_les_partitions_journalieres():
    assert TABLES["metric_upstream"] == ("analytics", "metric_upstream/**/*.parquet")
