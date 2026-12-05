# Plan — équivalence de détection et O1 (base partagée)

Ce document est la **check-list de suivi** du chantier qui enchaîne la fermeture de
l'écart métier de détection et l'optimisation O1. Il complète
`docs/suivi-lot25-optimisations.md` (lot 25) sans le remplacer : les cases du lot 25
restent la référence pour les optimisations déjà livrées.

- **Décision de départ (2026-12-04) :** ne pas écrire O1 avant d'avoir une
  comparaison exacte des sorties de détection. La référence événement-par-événement
  est le prérequis explicite d'O1 dans `docs/suivi-lot25-optimisations.md` § Phase 2.
- **Périmètre validé :** `rrc19`, journée `2026-11-20`, curation exacte confirmée
  (59 650 291 lignes `bgp_elements`, 35 291 997 lignes `rib_snapshots`, révision HF
  `c70ff09a1362f37baead0b74ab75e85998fc1d7b`). Aucune conclusion pour les autres
  collecteurs.
- **Non-objectifs :** relancer un run cloud 5 collecteurs toutes phases, activer
  `subhour_withdrawal`, modifier les budgets Polars (`POLARS_OOC_MEMORY_BUDGET_MB=1024`,
  `POLARS_MAX_THREADS=4`).

## État de départ (2026-12-04)

| Élément | Valeur |
|---|---|
| Branche / commit `main` | `9e0fc51` (après #78) |
| Curation `rrc19` | exacte vs révision `c70ff09a`, 0 ligne exclusive |
| Détection référence `47048512741` | `2 051 794` événements / `1 922 473` incidents |
| Run complet `47073105780` | `2 051 794` événements / `1 922 471` incidents |
| Contrôle `detect` seul `47109046647` | `2 051 793` événements / `1 922 471` incidents |
| Publication des sorties de détection | **seul `47073105780` a publié** ; `47048512741` et `47109046647` ont sauté l'étape « 4/4 Publication Hugging Face » |
| Comparaison exacte événements/incidents | **non faite** ; les Parquet de la référence `47048512741` n'ont jamais été publiés dans HF |
| Révision de référence retenue | `ce2c71d21bb7` (fin de publication de `47073105780`, 2026-12-03 12:30:37) |
| Stockage des sorties | `analytics/events/*.parquet` **cumulatif** fusionné par `event_id` ; `analytics/incidents/*.parquet` **réécrit** à chaque run (pas de partition `date=`) |

Écart à instruire : deux incidents de moins entre la référence et le run complet, et
un événement de moins entre le run complet et le contrôle `detect` seul. La curation
étant désormais identique, l'écart ne peut plus être attribué aux fragments HF
résiduels : il faut isoler le code, le périmètre de collecteurs ou la révision de
référence.

**Hypothèse de travail (2026-12-04) :** `47048512741` a détecté sur les données
curées téléchargées avant la re-curation de `47073105780`, donc potentiellement sur
l'état pré-correctif. L'écart de deux incidents pourrait être un effet de la donnée,
pas du code. Pour le prouver, comparer d'abord le code actuel au run publié
`47073105780` sur la curation exacte, puis, si nécessaire, rejouer le code actuel sur
l'instantané HF utilisé par `47048512741` et vérifier les comptages.

Chronologie utile des runs (UTC) :

| Run | Début | Fin | Publication |
|---|---|---|---|
| `47048512741` référence détection | 2026-12-03 06:14 | 2026-12-03 07:25 | non |
| `47073105780` run complet | 2026-12-03 09:08 | 2026-12-03 12:30 | oui |
| `47109046647` détection seule | 2026-12-03 12:47 | 2026-12-03 14:04 | non |
| `47341651624` publication `rrc19` | 2026-12-04 13:13 | 2026-12-04 13:36 | oui (curé seul) |
| `47345631245` comparaison curation | 2026-12-04 13:37 | 2026-12-04 14:20 | non |

## Étape 0 — Inventaire de la révision de référence

Objectif : savoir ce que contient réellement `c70ff09a` et identifier la révision qui
porte les sorties de détection de référence (et non une révision déjà post-optimisation).

- [x] Récupérer `HF_DATASET_REPO` depuis les variables du dépôt GitHub :
      `AbbeyOrient/abrip-data`.
- [x] Vérifier l'accès HF disponible (local ou CI) sans afficher le jeton : le jeton
      local est présent mais renvoie `RepositoryNotFoundError` sur le dataset privé ;
      l'inventaire doit tourner en CI.
- [x] Vérifier quelles exécutions ont publié leurs sorties : `47048512741` et
      `47109046647` ont sauté l'étape « 4/4 Publication Hugging Face » ; seul
      `47073105780` a publié les événements/incidents du 2026-11-20.
- [x] Créer l'outil d'inventaire en lecture seule :
      `scripts/deploy/inventorier_reference_detection.py` et le workflow manuel
      `.github/workflows/inventaire-reference.yml`.
- [x] Corriger l'inventaire après le premier passage : les tables sont stockées à plat
      (`analytics/events/*.parquet`, `analytics/incidents/*.parquet`), pas en
      `date=AAAA-MM-JJ` ; `RemoteEntryNotFoundError` doit être traité comme absent.
- [x] Lister l'historique des commits HF et leurs horodatages pour rattacher chaque
      révision à un run GitHub : 118 commits, tête `c70ff09a`.
- [x] Pour `c70ff09a` et la révision publiée par `47073105780` : lister
      `analytics/events/*.parquet` et `analytics/incidents/*.parquet` (nombre de
      fichiers, octets) pour dater la dernière publication analytics.
- [x] Identifier la révision HF utilisée comme entrée par `47048512741` (instantané
      autour du 2026-12-03 06:14 UTC), pour un éventuel rejeu sur données pré-correctif.
- [x] Consigner le résultat dans le journal ci-dessous et décider de la révision de
      comparaison.

**Résultat de l'inventaire (run `47448840141`, 118 commits) :** dans la fenêtre
inspectée, `analytics/events` et `analytics/incidents` ne changent que deux fois :

| Commit HF | Horodatage UTC | Événements | Incidents | Interprétation |
|---|---|---|---|---|
| `89450d86f93c` | 2026-11-29 18:23:12 | 1 fichier, 693 039 o | 1 fichier, 580 642 o | petit jeu de démonstration |
| `cef1e4ee7baf` | 2026-12-03 12:29:45 | 1 fichier, 98 551 088 o | 40 fichiers, 80 161 950 o | **publication de `47073105780`** (étape 4/4 : 12:29:32 → 12:30:19) |

Aucune révision ultérieure ne modifie ces deux tables, y compris la publication du
2026-12-04 13:29 qui ne remplace que des partitions curées. Les tailles restent
identiques jusqu'à la tête `c70ff09a`.

**Révision de comparaison retenue : `ce2c71d21bb7dd1b6415f3dedf669228e1c0485a`**
(commit du manifeste à 12:30:37, dernier commit de la publication de `47073105780`).
Elle contient à la fois les sorties de détection publiées par ce run et les données
curées exactes qu'il a consommées ; elle précède la re-publication `rrc19` du
2026-12-04, qui ne doit pas entrer dans la comparaison.

**Décision (mise à jour) :** les sorties de `47048512741` n'ont jamais été publiées.
La comparaison exacte directe contre la référence est donc impossible. Deux preuves
sont accessibles :
1. comparer le code actuel au run publié `47073105780` sur la curation exacte, pour
   établir la reproductibilité sur données propres ;
2. rejouer le code actuel sur l'instantané HF de `47048512741` et vérifier que les
   comptages retrouvent `2 051 794` / `1 922 473`, ce qui attribuerait l'écart à la
   donnée pré-correctif plutôt qu'au code.

Ne pas prétendre à l'équivalence complète tant que l'une de ces preuves manque.

## Étape 1 — Comparateur exact événements/incidents

Réutiliser l'approche streaming de `scripts/deploy/comparer_curation_reference.py`
(sans recopier les données, avec un rapport JSON).

- [x] Créer `scripts/deploy/comparer_detection_reference.py` avec les options
      `--baseline-root`, `--candidate-root`, `--date`, `--manifest`, `--temp-directory`,
      `--report`.
- [x] Comparer `analytics/events` et `analytics/incidents` sur **tous** les fichiers
      de chaque table :
      - ensembles complets de lignes (donc `event_id` / `incident_id` inclus) ;
      - tous les champs métier (score, confiance, preuves, dates, collecteurs, type) ;
      - `run_id` exclu des événements : métadonnée d'exécution, elle change à chaque
        run sans changer l'événement (les incidents n'en ont pas) ;
      - comptages et lignes exclusives de chaque côté ;
      - `EXCEPT ALL` par lots après dispatch par hash de ligne, avec validation
        SHA-256 quand les fichiers sont identiques.
- [x] Ne jamais charger les deux jeux complets en mémoire : lecture par lots et
      agrégation bornée (mêmes garde-fous mémoire/disque que la curation).
- [x] Ajouter les tests unitaires correspondants (identique binaire, identique
      sémantique avec doublons/nulls, ligne manquante, ligne en trop, champ modifié,
      manifeste d'une autre journée).
- [x] Vérifier le formatage, le lint et les types (`ruff`, `mypy`).

**Conséquence du stockage à plat :** `events` étant cumulatif, la comparaison n'est
valide que si le run candidat démarre du **même instantané d'événements** que la
référence ; sinon la différence refléterait l'historique, pas le code.

**Limite connue :** l'amorce réinjecte les événements historiques de la référence ; si
la détection ne ré-émet plus un événement ancien, la copie amorcée le masque et la
comparaison des événements reste muette. C'est la comparaison des **incidents**
(réécrits, jamais amorcés) qui révèle ces non-ré-détections.

`incidents` est réécrit **localement** à chaque run, mais la publication HF utilise
`upload_folder` sans préfixe de remplacement : la table distante est l'**union de
tous les runs déjà publiés** (fragments nommés `incidents-<jeton>-*.parquet`). Le
comparateur isole donc le run cible en regroupant les fragments par jeton, puis en
retenant le groupe au plus grand nombre de lignes (le run cible couvre toute la
journée ; un ancien run peut n'avoir laissé qu'un fragment) et, à volume égal, le
plus proche du candidat. Les runs écartés sont consignés avec leurs compteurs.

Le cadrage des incidents par `first_seen` a été **abandonné** : les incidents
détectés le jour comparé portent souvent un `first_seen` historique (le signal
courait déjà), et le filtre excluait à tort des centaines de milliers de lignes.

Deux colonnes d'événements ne sont pas reproductibles : `dataplane_verdict` et
`dataplane_evidence`. Elles viennent de sources externes vivantes — `connectivity_ratio`
de RIPE Atlas est interrogé **sans fenêtre temporelle** — et un verdict `contradicted`
rétrograde un `critical` en `watch`. Le comparateur profile donc chaque écart : paires
expliquées par l'enrichissement (colonnes volatiles ou rétrogradation documentée),
écarts réels, et lignes non appariées.

## Étape 2 — Exécution CI et verdict

- [x] Ajouter un mode de comparaison à `.github/workflows/pipeline.yml` (même logique
      que `compare_curation_reference`, sans publication) ou un workflow manuel dédié.
- [x] Créer `scripts/deploy/telecharger_reference_detection.py` pour figer une révision
      et télécharger `analytics/events` + `analytics/incidents` (borné, avec SHA-256).
- [x] Permettre à `telecharger_agregation.py` de figer la **même** révision
      (`--revision`) : le run candidat rejoue ainsi la curation, les référentiels et
      l'historique analytics exactement tels que publiés, sans dépendre de la tête HF.
- [x] Télécharger la référence analytics/détection de la révision retenue.
- [x] Amorcer le run candidat avec les **événements** de référence **privés de la
      journée comparée** : la fusion par `event_id` conserve les événements de
      référence non reproduits, donc recopier la journée telle quelle masquerait les
      suppressions (le sens même de l'écart connu). Après détection, le fichier vaut
      `(référence − jour) ∪ (jour recalculé)` et la comparaison avec la référence
      complète détecte ajouts, modifications et **manques**. Vider `analytics/incidents`
      avant détection (fichier réécrit) : sinon la comparaison mesurerait l'historique,
      ou passerait à tort si la détection produisait zéro incident.
- [x] Rejouer `analytics,detect` sur `2026-11-20` avec la curation exacte.
- [x] Produire et conserver le rapport de comparaison en artefact.
- [x] Verdict définitif après correction du cadrage incidents et du départage MOAS :
      **différent**, entièrement expliqué (run `47550711464`) :
      - `522` paires d'événements ne diffèrent que par `dataplane_verdict` (source
        externe vivante, non reproductible) ;
      - `2` incidents divergent sur `1 922 471` : à égalité d'annonces, le départage
        déterministe `(annonces, pairs, origine)` écarte le candidat le moins attesté
        par `min_peers`, alors que la référence retenait l'autre origine. Écart assumé.
      La référence est figée comme test de non-régression avec ces deux écarts connus.

## Étape 3 — O1 : base de détection partagée

À ne démarrer qu'après un verdict d'équivalence exploitable.

- [x] Cartographier les agrégations, filtres, champs et tris de `MoasDetector`,
      `SubprefixDetector`, `RpkiInvalidDetector`, `BogonDetector` et
      `ChurnSpikeDetector`.

      | Détecteur | Filtre d'entrée | Clé d'agrégation | Colonnes agrégées | Usage |
      |---|---|---|---|---|
      | `moas` | `elem_type=A`, origine non nulle | `(prefix, origin_asn)` | pairs, collecteurs, premier/dernier, annonces, chemins `unique().head(5)` | compte multi-origines par préfixe, départage, filtres de légitimité |
      | `subprefix` | `A`, origine non nulle | `(prefix, origin_asn)` | pairs, collecteurs, premier/dernier, annonces (**inutilisées**) | ROA couvrant, score sur pairs |
      | `rpki_invalid` | `A`, origine non nulle | `(prefix, origin_asn)` | pairs, collecteurs, premier/dernier | filtre `pairs >= min_peers`, validation ROA |
      | `bogon` | `A` (origine **possiblement nulle**) | `(prefix, origin_asn)` | pairs, premier/dernier ; collecteurs seulement pour les candidats | préfixe non routable ou AS réservé |
      | `churn_spike` | `elem_type != R` | `(prefix, heure, collecteur)` | comptes additifs, pairs, mode d'origine | score z robuste par fenêtre |
      | `valley_free` | `A`, chemin ≥ 3 | `(prefix, chemin)` | pairs, collecteurs, premier/dernier, annonces | relations AS, hors base |
      | `visibility_drop` | RIB | par collecteur/préfixe | ratios RIB | hors base |
      | `subhour_withdrawal` | retraits courts | fenêtre 15 min | pairs, ratio | hors base |

- [x] Confirmer les détecteurs hors périmètre (visibilité/RIB, valley-free, churn horaire).
      Seuls `moas`, `subprefix`, `rpki_invalid` et `bogon` partagent la même
      agrégation d'annonces. `churn_spike` garde son agrégation horaire par
      collecteur, `valley_free` sa clé par chemin, `visibility_drop` la RIB et
      `subhour_withdrawal` ses fenêtres de retrait.
- [x] Définir le schéma minimal partagé à partir des usages réels :
      `prefix`, `origin_asn` (nul autorisé pour bogon), `peers`, `collectors`,
      `first_seen`, `last_seen`, `announcements` (moas) et `paths` (moas, échantillon
      borné). Chaque consommateur filtre ensuite (`origin_asn` non nul, `peers >= seuil`)
      sans refaire l'agrégation.
- [x] Construire la base une seule fois, en conservant le pushdown lazy le plus longtemps
      possible (essai `DetectionContext.announcement_base()`, **retiré** après mesure).
- [x] Faire consommer la base aux seuls détecteurs strictement équivalents (essai
      `moas`, `subprefix`, `rpki_invalid`, `bogon`, **retiré** après mesure).
- [x] Mesurer la taille matérialisée et le pic mémoire sur un échantillon représentatif
      (synthétique : pic RSS 367 → 365 Mo, aucun surcoût).
- [x] Ajouter les tests d'équivalence de la base (7 tests, verts) puis les retirer avec
      l'essai.
- [x] Benchmark synthétique reproductible et mesure dans le run cloud :
      **échec du critère de performance**. Le benchmark synthétique montrait un gain
      `2,4`–`3,1` sur l'agrégation seule, mais le run réel `47568080692` (même
      équivalence, aucun écart nouveau) donne : `moas` 30 → 344 s, `bogon` 132 → 25 s,
      `churn` 1 818 → 2 324 s, `visibility` 906 → 1 133 s. Total détection ~2 886 →
      ~3 826 s, **~30 % plus lent**. La base agrège des colonnes coûteuses (listes de
      collecteurs, annonces) pour tous les couples alors que MOAS ne faisait qu'un
      comptage étroit par préfixe et bogon n'agrégeait les collecteurs que pour ses
      rares candidats ; de plus elle reste en mémoire pendant le churn.
      **O1 abandonné**, chemin de référence conservé (critère du plan).

## Critères d'acceptation et d'abandon

- **Équivalence :** ensembles d'`event_id`/`incident_id` et champs métier identiques ;
  aucun écart toléré sans explication documentée.
- **O1 :** au moins 25 % de réduction du temps de détection, sans pic RAM supérieur de
  plus de 20 %.
- **Abandon :** si l'équivalence exacte ne tient pas ou si la matérialisation dépasse le
  budget mémoire, ne pas retenir O1 et conserver le chemin de référence. Ne pas
  augmenter `POLARS_OOC_MEMORY_BUDGET_MB` ni `POLARS_MAX_THREADS` pour faire tenir
  l'optimisation.

## Risques

- Les sorties de référence n'ont peut-être jamais été publiées dans HF : la comparaison
  exacte serait alors impossible sans rejouer l'ancien code.
- La révision `c70ff09a` est la tête HF au moment de la comparaison de curation, pas une
  référence historique figée : elle peut déjà contenir des sorties post-optimisation.
- Les événements sont cumulatifs et fusionnés par `event_id` : comparer le fichier
  complet n'a de sens que si le run candidat part du même instantané initial ; sinon
  il faut isoler les événements du jour par `first_seen`/`run_id`.
- Les incidents sont réécrits **localement** à chaque run mais **fusionnés** dans HF :
  la révision de référence contient donc les incidents de tous les runs déjà publiés.
  Le comparateur les regroupe par jeton de run et retient le groupe le plus fourni ;
  si plusieurs runs complets coexistaient, ce choix resterait heuristique (un marqueur
  de run publié avec les fragments le rendrait exact).
- L'enrichissement `dataplane` n'est pas reproductible : RIPE Atlas mesure la
  connectivité au moment de l'appel, IODA/Cloudflare peuvent être indisponibles. Un
  verdict `contradicted` rétrograde un `critical` en `watch`, ce qui peut déplacer des
  incidents. Ces écarts doivent être prouvés champ par champ, pas supposés.
- Un run `analytics,detect` complet reste long (environ 1 h 20 pour l'agrégation) et
  peut dépasser les timeouts si le périmètre est élargi.

## Fichiers concernés

- `scripts/deploy/inventorier_reference_detection.py` (inventaire, livré)
- `.github/workflows/inventaire-reference.yml` (workflow manuel, livré)
- `tests/test_inventorier_reference_detection.py` (tests de l'inventaire, livrés)
- `scripts/deploy/comparer_detection_reference.py` (livré)
- `scripts/deploy/telecharger_reference_detection.py` (livré)
- `scripts/deploy/amorcer_reference_detection.py` (livré)
- `scripts/deploy/telecharger_reference_curation.py` (réutilisé ou étendu)
- `.github/workflows/pipeline.yml` (mode de comparaison)
- `tests/test_comparer_detection_reference.py` (livré)
- `docs/suivi-lot25-optimisations.md` (verdict et case métier)
- `docs/analyse-optimisation-pipeline.md` (mesures et limites)

## Journal de suivi

| Date | Étape | Résultat | Suite |
|---|---|---|---|
| 2026-12-04 | Plan rédigé | Décision : référence exacte avant O1 | Inventaire de la révision |
| 2026-12-04 | Analyse des runs | `47048512741` et `47109046647` n'ont pas publié ; seul `47073105780` a publié la détection | Lancer l'inventaire CI pour localiser les révisions |
| 2026-12-04 | Outil d'inventaire | Script + workflow + 3 tests, lint et tests verts | Dispatch du workflow sur `2026-11-20` |
| 2026-12-04 | Premier inventaire | Les 40 révisions renvoient `RemoteEntryNotFoundError` : l'outil cherchait `analytics/events/date=…` alors que le stockage est à plat | Corriger l'inventaire et ajouter le comparateur |
| 2026-12-04 | Comparateur détection | `comparer_detection_reference.py` + 7 tests, `ruff` et `mypy` verts ; stockage à plat confirmé dans le code | Fusionner puis relancer l'inventaire |
| 2026-12-04 | Téléchargeur de référence | `telecharger_reference_detection.py` + 5 tests ; `telecharger_agregation.py` peut figer la révision | Ajouter le mode CI de comparaison |
| 2026-12-04 | Mode CI comparaison | Inputs `compare_detection_reference` / `detection_reference_revision`, amorçage des événements, incidents vidés, comparaison sans publication, artefact | Fusionner puis lancer l'inventaire |
| 2026-12-04 | Fusion #78 | `main` à `9e0fc51` ; CI verte ; outils de comparaison et mode CI disponibles | Inventaire HF sur 118 commits |
| 2026-12-04 | Inventaire HF | 118 commits ; `analytics/events`/`incidents` changent à `cef1e4ee7baf` (2026-12-03 12:29:45), publication de `47073105780` ; plus aucun changement ensuite | Retenir `ce2c71d21bb7` comme référence |
| 2026-12-04 | Révision de comparaison | `ce2c71d21bb7` (manifeste du 12:30:37) : sorties de `47073105780` + curation exacte qu'il a consommée | Lancer `analytics,detect` avec `compare_detection_reference=true` |
| 2026-12-04 | Amorçage corrigé | Premier dispatch annulé : recopier les événements de référence aurait masqué les suppressions (fusion par `event_id`). `amorcer_reference_detection.py` retire la journée de l'amorce et vide les incidents ; 6 tests | Relancer la comparaison |
| 2026-12-04 | `run_id` exclu | `run_id` change à chaque run : le comparateur l'ignore pour les événements (3 tests ajoutés, 10 au total) | Relancer la comparaison |
| 2026-12-05 | Comparaison lancée | Run [`47454274740`](https://github.com/OrientAbbey/abrip/actions/runs/47454274740) : `analytics,detect` sur `2026-11-20`, référence `ce2c71d21bb7…`, sans publication | Lire le rapport `comparison.json` |
| 2026-12-05 | Verdict brut | `different` : événements `486` de référence seuls / `488` candidats seuls ; incidents `12 635` / `4` | Diagnostiquer les deux écarts séparément |
| 2026-12-05 | Écart incidents expliqué | `1 935 103 − 1 922 471 = 12 632` = incidents du run du **2026-11-18** (`46292062928`, 13 815 événements / 12 632 incidents). `analytics/incidents` est **fusionné** dans HF (`upload_folder` sans remplacement) : 40 fichiers de référence contre 39 candidats. Aucun écart de détection. | Cadrer la référence incidents par `first_seen` |
| 2026-12-05 | Écart événements expliqué en partie | Les deux runs enrichissent exactement **500** événements (`dataplane_max_events=500`) et subissent des échecs IODA (404/503). `connectivity_ratio` de RIPE Atlas est interrogé **sans fenêtre** : l'évidence, le verdict et parfois la sévérité (`contradicted` → `critical` devient `watch`) varient entre le 2026-12-03 et le 2026-12-05. | Profiler les 486 paires et identifier les 2 événements non appariés |
| 2026-12-05 | Comparateur enrichi | Cadrage des incidents par journée, profil des colonnes divergentes, classification « enrichissement seul » / « rétrogradation documentée », échantillons des lignes non appariées ; 8 tests ajoutés (18 au total), `ruff` et `mypy` verts | Relancer la comparaison pour prouver champ par champ |
| 2026-12-05 | Verdict `47497170804` | `different`, `explained_by_enrichment=false`. Événements `2 061 099` / `2 061 102` ; `496` paires ne diffèrent que par `dataplane_verdict`, `0` référence seule, **`3` candidat seul** (`moas`). Incidents : `1 935 103` (40 fichiers) / `1 922 473` (39 fichiers). | Expliquer les 3 événements et recadrer les incidents |
| 2026-12-05 | Cadrage incidents invalidé | Filtrer par `first_seen` excluait `1 456 317` lignes historiques : les incidents détectés le 11-20 portent souvent une date ancienne. Le bon groupe est celui des **39 fichiers du run cible = 1 922 471** ; l'unique fichier excédentaire (11-18) vaut `12 632`. Candidat `1 922 473` = `+2`, cohérent avec les 3 événements. | Sélectionner le run par jeton de fichier |
| 2026-12-05 | Écart d'entrée `stable_pairs` | La référence n'avait **aucun cache** `stable_pairs` (`attention: cache stable_pairs absent, filtre MOAS non alimenté`) ; le candidat en a un, téléchargé depuis la tête HF non épinglée. Le filtre `ignore_stable_origins` n'est donc actif que côté candidat. Agrégation MOAS identique (`10 365` préfixes, `22 336` couples) ; détection `2 051 794` / `2 051 795`. | Épingler le cache ou neutraliser le filtre des deux côtés |
| 2026-12-05 | Départage MOAS déterministe | À nombre d'annonces égal, l'ordre `group_by`/`sort` faisait varier l'origine « habituelle » (donc l'`event_id`). Départage par `(annonces, pairs, origine)` et échantillon de chemins `unique().sort()` : 2 tests de stabilité ajoutés, 76 tests détection verts. | Relancer la comparaison |
| 2026-12-05 | Comparateur incidents + quasi-appariement | Sélection du run cible par jeton (volume de lignes, puis proximité), diagnostic `near_matches` (même détecteur/préfixe/ASN, `first_seen` différent, ASN inversés) confronté aux tables complètes ; 3 tests ajoutés (21 au total), `ruff` et `mypy` verts. | Dispatch CI de contrôle |
| 2026-12-05 | Verdict `47537769150` | `different`, mais resserré : événements `2 061 099` des deux côtés, `522` paires ne différant que par `dataplane_verdict` (expliqué), `0` non appariée. Incidents `1 922 471` des deux côtés, `2` paires divergentes ; les échantillons montrent 2 incidents dont l'événement `moas` n'est plus réémis (`211.25.164.0/24`, `211.25.165.0/24`). Détections `moas` fraîches `7 950` / `7 948`, agrégation identique (`10 365` préfixes, `22 336` couples). | Isoler la cause des 2 détections manquantes |
| 2026-12-05 | Échantillon de chemins rétabli | Le tri `unique().sort()` changeait l'échantillon de chemins, donc le verdict anycast : retour à l'échantillon de référence. Journal ciblé `ABRIP_MOAS_DEBUG_PREFIXES` (inactif par défaut) traçant origines, pairs et raison d'écartement. | Relancer la comparaison avec diagnostic |
| 2026-12-05 | Verdict `47550711464` | Toujours `different` avec les mêmes 2 écarts : événements `522` paires (`dataplane_verdict` seul), incidents `2` paires. Diagnostic MOAS : `211.25.164.0/24` et `211.25.165.0/24` ont AS9930 (6 annonces, 1 pair) et AS65295 (6 annonces, 2 pairs). Le départage déterministe retient AS65295 comme habituelle, donc AS9930 (1 pair) est écartée par `min_peers` ; la référence retenait AS9930, donc AS65295 (2 pairs) passait. L'échantillon de chemins n'était pas la cause. | Trancher le départage |
| 2026-12-05 | Décision départage MOAS | Départage `(annonces, pairs, origine)` conservé : déterministe, et il écarte le candidat le moins attesté, ce qui correspond à l'intention de `min_peers`. Les `2` incidents divergents (sur `1 922 471`) sont documentés comme écart assumé ; les `522` paires d'événements ne diffèrent que par `dataplane_verdict`, non reproductible par nature. | Figer la référence comme test de non-régression avec ces écarts connus |
| 2026-12-05 | O1 : base partagée | `DetectionContext.announcement_base()` agrège une fois par `(préfixe, origine)` ; `moas`, `subprefix`, `rpki_invalid` et `bogon` la consomment, MOAS ne gardant que ses chemins sur les préfixes multi-origines. 7 tests d'équivalence ajoutés, benchmark synthétique : gain `2,4`–`3,1` sur l'agrégation, pic RSS inchangé (367 → 365 Mo). | Valider en CI (équivalence + durée réelle) |
| 2026-12-05 | O1 mesuré en CI et abandonné | Run `47568080692` : équivalence conservée (mêmes écarts connus), mais `moas` 30 → 344 s, `bogon` 132 → 25 s, `churn` 1 818 → 2 324 s, `visibility` 906 → 1 133 s ; total ~2 886 → ~3 826 s (**~30 % plus lent**). La base paie des colonnes coûteuses pour tous les couples et reste en mémoire pendant le churn. | Revenir au chemin de référence (fait) |
