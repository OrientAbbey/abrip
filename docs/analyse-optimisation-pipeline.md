# Analyse — optimisation du pipeline de données

Document d'analyse rédigé le 28/11/2026 après l'échec du run GitHub Actions
`46091918817`. Il compare les solutions pour le tri des partitions, le test des
parseurs optionnels et la parallélisation, puis fixe le plan recommandé.
**BGPStream est volontairement écarté** (voir § 5).

## 1. Incident et diagnostic

Séquence des trois runs du pipeline cloud :

| Run | Symptôme | Cause |
|---|---|---|
| `46085320440` | `repli de parseur`, puis `Aucune partition rib_snapshots` | Extras non installés → parseur **synthétique** ; seules les `updates` téléchargées |
| `46089078597` | `'Parser' object has no attribute 'parse_iter'` | API de `pybgpkit-parser` 0.24 changée |
| `46091918817` | `OutOfMemoryException` dans `sort_partition` après ~3 h | Tri DuckDB déborde sur le disque temporaire (72,2 GiB utilisés) |

Le troisième échec n'est **pas** un problème de parsing : l'ingestion et la curation ont bien tourné. Le message précis :

```
failed to offload data block of size 256.0 KiB (72.2 GiB/72.2 GiB used)
This limit was set by the 'max_temp_directory_size' setting.
```

`sort_partition` est réglé pour un portable : `memory_limit=1GB`, `threads=1`,
`temp_directory` local. Sur le runner GitHub (4 vCPU / 16 Go / 14 Go de SSD pour
un dépôt public), ce réglage est à la fois trop lent et trop gourmand en
déversement disque. Le tri ne modifie pas le contenu des données, seulement
l'ordre physique des lignes dans le Parquet.

## 2. DuckDB : état des lieux et leviers

La version verrouillée est `duckdb==2.0.1`. Elle inclut le **nouveau tri
k-way merge** introduit dans DuckDB 1.4 (septembre 2025) :

- ~2× plus rapide sur les tables larges, >3× au-delà de la mémoire ;
- adaptatif aux données déjà triées ;
- **mais ~30 % plus lent qu'avant en mono-thread**, et il scale avec les threads.

Le réglage actuel `SET threads = 1` est donc le pire cas pour cette version.

Leviers documentés par DuckDB :

| Option | Effet |
|---|---|
| `memory_limit` | bornes la RAM ; au-delà, DuckDB déverse sur `temp_directory` |
| `max_temp_directory_size` | limite le déversement disque (par défaut 90 % du disque disponible, d'où 72 GiB) |
| `temp_directory` | répertoire de déversement ; le fixer permet de le monitorer |
| `preserve_insertion_order = false` | réduit les buffers de réordonnancement lors des COPY Parquet |
| `threads` | parallelise le tri (4 sur un runner public) |

Sources : [Tuning Workloads](https://duckdb.org/docs/1.5/guides/performance/how_to_tune_workloads),
[Configuration](https://duckdb.org/docs/2.0/configuration/overview),
[Redesigning DuckDB's Sort, Again](https://duckdb.org/2025/09/24/sorting-again).

## 3. Polars : alternative réelle mais à benchmarker

Le projet verrouille `polars==2.1.0`. Depuis Polars 2.0, le moteur streaming et
l'exécution *out-of-core* sont activés par défaut : `sort`, `group_by` et les
fonctions fenêtre peuvent déverser sur disque au lieu de échouer. Polars 2.1
ajoute le group-by OOC et un seuil `POLARS_OOC_MEMORY_BUDGET_MB` ; le répertoire
de déversement se règle avec `POLARS_OOC_SPILL_DIR`.

Une implémentation possible serait :

```python
(pl.scan_parquet(paths).sort(["prefix", "ts"]).sink_parquet(destination))
```

**Réserves** : l'issue Polars #30174 montre que le tri OOC peut être plus lent
qu'un tri manuel sur certains jeux (3 700 à 7 400 déversements pour 10 Go). Nos
lignes contiennent des colonnes imbriquées (`as_path`, `communities`), ce qui
mérite un benchmark avant adoption. Polars reste une piste d'avenir, pas le
correctif d'urgence.

Sources : [Polars 2.0](https://pola.rs/posts/release-polars-2/),
[Polars 2.1](https://plotly.com/blog/polars-2-1/),
[issue #30174](https://github.com/pola-rs/polars/issues/30174).

## 4. Décision retenue pour le tri

1. **Désactiver `sort_partitions` dans le pipeline cloud** (`ABRIP_ETL__SORT_PARTITIONS=false`). L'API utilise déjà `daily_prefix_origin`, `daily_adjacency` et `asn_prefix_stats` pour ses endpoints les plus coûteux ; le tri de `bgp_elements` n'est plus critique pour la majorité d'entre eux.
2. **Rendre le tri configurable** pour une réactivation future : `sort_threads`, `sort_max_temp_size` et `preserve_insertion_order=false` dans `sort_partition`, avec des valeurs par défaut inchangées pour le local.
3. **Réserve** : soit réactiver le tri avec ces réglages après benchmark, soit accepter un léger ralentissement des endpoints « fiche préfixe » qui retombent sur le calcul direct, soit ajouter une table dédiée pour eux.

## 5. Parseurs optionnels — et pourquoi pas BGPStream

Le bug `parse_iter` aurait dû être détecté avant la production. Le plan retenu :

- un **job CI dédié** qui installe `--all-extras` (`bgpkit` **et** `mrtparse`) ;
- un test qui lit un **vrai petit fichier MRT** public (exemple de la doc BGPKIT) et vérifie au moins un enregistrement normalisé pour chaque parseur ;
- le test est ignoré quand le fichier n'est pas fourni, pour ne pas alourdir la CI habituelle.

**BGPStream est écarté** : `pybgpstream` date de 2020 (2.0.2), n'a pas de wheel Linux récent, exige la librairie C `libBGPStream` installée depuis le dépôt apt de CAIDA, et sa compatibilité avec Python 3.14 n'est pas garantie. Le jeu de parseurs reste donc `bgpkit` (rapide, Rust), `mrtparse` (repli Python) et `synthetic` (démo/tests).

## 6. Limites GitHub Actions (2026)

Le chiffre de **900 minutes** souvent cité est obsolète. Selon la documentation officielle :

| Ressource | Plan Free |
|---|---|
| Minutes incluses | 2 000 min/mois ($12 de calcul) pour les dépôts **privés** |
| Dépôts publics | Gratuit et non mesuré |
| Jobs concurrents | 20 (Linux) |
| Durée max d'un job | 6 heures |
| Matrix | 256 jobs par run |
| Durée d'un workflow | 35 jours |
| Artefacts | 500 Mo |
| Cache | 10 Go par dépôt |

Sources : [GitHub Actions limits](https://docs.github.com/en/actions/reference/limits),
[Billing and usage](https://docs.github.com/en/actions/concepts/billing-and-usage).

Le dépôt ABRIP étant public, les minutes ne sont pas la contrainte. La vraie limite est le **job de 6 heures** : 7 jours × ~3 h = 21 h séquentiel.

## 7. Parallélisation par jour

Plan recommandé :

1. un job `dates` calcule la liste des jours (JSON) ;
2. un job `pipeline` avec `strategy.matrix.day` traite **un jour par job** (~3 h chacun, sous la limite de 6 h) et publie ses Parquet directement dans le dataset HF ;
3. un job `finalize` liste les fichiers du dataset via l'API Hugging Face, génère `manifest.json` et la carte de données, puis les téléverse.

Cela évite les conflits d'écriture sur le manifeste et n'utilise pas les artefacts (limités à 500 Mo).

## 8. Accélération du parsing

`pybgpkit-parser` expose `iter_tuple_batches(fields, batch_size=20_000)` ; le parseur ne convertit que les champs nécessaires et évite de créer un dict Python par élément. Champs conservés pour `to_element_dict` : `timestamp`, `elem_type`, `peer_ip`, `peer_asn`, `prefix`, `as_path`, `next_hop`, `communities`, `med`, `local_pref`.

Source : [bgpkit-parser-py](https://github.com/bgpkit/bgpkit-parser-py).

## 9. Plan d'implémentation du lot recommandé

- [x] Document d'analyse (ce fichier).
- [x] Configurer et désactiver le tri dans le workflow cloud.
- [x] Ajouter le job CI des parseurs optionnels avec vrai MRT.
- [x] Paralléliser le pipeline par jour (matrix + job de finalisation).
- [x] Utiliser `iter_tuple_batches` dans `BgpkitParser`.
- [x] Mettre à jour les tests et la procédure de déploiement.

## 10. Mesures après le premier run parallèle

Le run `46126686402` (matrix 1 jour/job, tri désactivé) a été **annulé par la
limite de 6 h** (`timeout-minutes: 360`) sur les quatre premiers jours, sans
qu'aucune étape ne soit visible : tout le pipeline tenait dans un seul step.
Les logs du run précédent permettent déjà de séparer les coûts :

| Étape | Durée mesurée | Volume |
|---|---|---|
| Ingestion `updates` | 6 min 40 s | 768 fichiers, 2,3 Go |
| Ingestion `rib` | 43 s | 30 fichiers, 4,0 Go |
| Curation | 2 h 56 min (puis OOM du tri) | ~800 fichiers MRT |

Les phases visibles sont désormais chacune un step GitHub ; une panne ne
masque donc plus les durées des étapes précédentes.

Le téléchargement n'est donc pas le goulot : c'est le parsing. Trois
corrections ont été appliquées :

1. **`iter_tuple_batches`** : plus de dict Python par élément. Sur le fichier
   public d'exemple (8 160 éléments), le parsing passe de 5 720 à 8 270
   éléments/s (~1,4×), à chaud sur un poste de développement.
2. **Mémoïsation des préfixes** (`prefix_info`/`is_bogon_prefix`) : un jour de
   MRT contient des millions de lignes pour quelques millions de préfixes
   distincts ; `ipaddress.ip_network` n'est plus appelé qu'une fois par préfixe.
3. **Enrichissement en parallèle et borné** : `enrich_events` faisait jusqu'à
   trois appels HTTP séquentiels par événement `watch`/`critical`, avec un
   timeout de 15 s chacun. Il utilise désormais un pool de threads
   (`enrichment.dataplane_concurrency`, 8 par défaut) et un plafond
   (`enrichment.dataplane_max_events`, 500, les plus graves d'abord).

Le précalcul des fiches AS est aussi partitionné par jour
(`asn_prefix_stats/date=AAAA-MM-JJ/`) et par pair : chaque job journalier publie
sa propre partition au lieu d'écraser une table globale construite à partir
d'une seule journée, et l'API agrège les partitions sans perdre l'exactitude
du nombre de pairs distincts sur la fenêtre.

Le workflow expose maintenant **une étape GitHub par phase** (`ingest`,
`curate`, `analytics`, `detect`, `precompute`, `publish`) et affiche la durée de
chacune. Les étapes restent sérialisées dans un seul job/jour : les phases
analytics, détection, précalcul et publication sont globales à la date ou au
dataset ; la prochaine optimisation doit d'abord mesurer puis paralléliser la
curation par collecteur si elle reste le goulot.

## 11. Benchmark Polars / DuckDB

`scripts/bench/benchmark_sort.py` compare trois variantes sur une vraie
partition locale :

1. DuckDB référence (`threads=1`, `memory_limit=1GB`) ;
2. DuckDB réglé (`threads=4`, `memory_limit=4GB`, `max_temp_directory_size` de
   10GiB en local et plafonné à 3GiB par le workflow) ;
3. Polars avec moteur streaming (`scan_parquet().sort(...).sink_parquet()`).

Pour chacune : durée isolée, pic RAM du processus, pic des fichiers DuckDB
volatils dans son répertoire propre, **empreinte de contenu** (toutes les
colonnes, nombre de lignes + somme de hachages) identique à l'entrée et
**temps de lecture « fiche préfixe »**. Le script refuse une sortie non
conforme.

La mesure de lecture est la partie qui décide vraiment : le tri n'a d'intérêt
que s'il accélère les requêtes par préfixe qui motivent la couche curée. Le
script tire un échantillon **déterministe de préfixes réels** de la partition
(`--query-samples`, 20 par défaut), chronomètre leur lecture sur une baseline
**non triée** puis sur chaque variante triée, et rapporte médiane et p95 sur
`--query-repeats` passages (3 par défaut, cache chaud). La colonne
`lecture_prefix_ms` du rapport est directement comparable d'une variante à
l'autre.

    uv run --locked python scripts/bench/benchmark_sort.py \
        --input .data/curated/bgp_elements/date=2026-11-21/collector=rrc19 \
        --out-dir .data/bench/2026-11-21-rrc19 \
        --query-samples 20 --query-repeats 3 \
        --report-json .data/bench/benchmark.json --delete-outputs

`--report-json` écrit un rapport lisible par machine (environnement, entrée,
baseline, variantes et écarts) ; `--delete-outputs` supprime chaque Parquet de
sortie juste après sa mesure, ce qui évite de garder plusieurs variantes sur le
disque d'un runner. Les sorties ne doivent jamais être placées dans le dossier
d'entrée ; sans `--out-dir`, le script nettoie son dossier de travail à la fin.

Sur le dataset Hugging Face privé, deux chemins :

- localement, télécharger les fichiers Parquet ciblés avec
  `hf download <compte>/abrip-data <chemin>` puis passer leur dossier avec
  `--input` ;
- en CI, déclencher le workflow manuel **`Benchmark tri (manuel)`**
  (`.github/workflows/benchmark-sort.yml`), disponible uniquement sur `main`.
  Il télécharge une seule partition (`date` + `collecteur`) via
  `scripts/bench/telecharger_partition_hf.py`, qui liste d'abord les fichiers,
  refuse tout chemin hors partition ou au-delà de `max_input_gib` (plafond 2 Gio)
  et, si la date/collecteur demandé est absent, liste les partitions réellement
  disponibles dans le message d'erreur (sans exposer le jeton).
  Avant tout téléchargement, `scripts/bench/valider_benchmark.py` vérifie la date,
  le collecteur et borne les paramètres (threads 1–8, échantillon 1–100,
  répétitions 1–10, mémoire 512 Mio–8 Gio, spill ≤ 3 Gio) ; le workflow vérifie
  aussi l'espace disque. Le script supprime chaque sortie immédiatement après
  l'avoir mesurée ; le workflow publie le tableau dans le résumé du run et ne
  conserve en artefact (30 jours) que `benchmark.json` et `benchmark.md` —
  jamais la partition privée. Le tri du pipeline reste désactivé dans ce
  workflow (`ABRIP_ETL__SORT_PARTITIONS=false`).

Le pipeline complet d'une journée ne tient pas dans la limite CI de 6 h :
mesure faite sur un vrai fichier MRT, la curation traite ~18 000 éléments/s,
soit plusieurs dizaines de millions d'éléments pour cinq collecteurs. Le run
`46196792346` a ainsi été annulé après 5 h 55 sans atteindre la publication.
La curation parallélise désormais les fichiers sur quatre processus et le
workflow accepte un paramètre `collectors`, ce qui permet de traiter une
journée complète d'un seul collecteur dans la limite de temps. Le paramètre
`stages` permet de ne lancer que `ingest,curate,publish` : l'étape des
indicateurs a fait perdre le runner sur 59,65 M lignes et n'est pas nécessaire
au benchmark. Le workflow propose aussi un échantillon **réel mais partiel** : en cochant
`prepare_sample` et en choisissant une heure,
`scripts/bench/preparer_partition_bench.py` cure au plus 12 fichiers `updates`
de 5 minutes d'un collecteur RIPE public, puis les publie dans le dataset HF au
chemin attendu avant le benchmark. Ce mode est explicitement documenté comme
partiel et ne remplace pas une mesure sur une journée complète.

**Smoke test local (jeu de démonstration, 27 577 lignes, 5 fragments,
~64 Ko)** — ce jeu est beaucoup trop petit pour tirer une conclusion sur le
runner ou la curation réelle. Les trois variantes ont préservé exactement le
contenu :

| Variante | Durée | Pic RAM | Pic temporaire | Conforme |
|---|---:|---:|---:|:---:|
| DuckDB référence (1 thread, 1 Go) | 1,76 s | 67 Mo | 0 Mo | oui |
| DuckDB réglé (4 threads, 4 Go) | 0,70 s | 69 Mo | 0 Mo | oui |
| Polars streaming (4 threads) | 0,22 s | 87 Mo | 0 Mo | oui |

**Mesure cloud sur données réelles (échantillon borné)** — run
[`46249085999`](https://github.com/OrientAbbey/abrip/actions/runs/46249085999),
partition `date=2026-11-21/collector=rrc19`, heure 21 UTC (12 fichiers de 5 min),
857 943 éléments, 20 préfixes réels × 3 passages à cache chaud :

| Variante | Durée de tri | Sortie | Pic RAM | Lecture médiane | p95 | Conforme |
|---|---:|---:|---:|---:|---:|:---:|
| Entrée non triée | — | — | — | 32,92 ms | 37,26 ms | référence |
| DuckDB référence (1 thread, 1 Go) | 2,57 s | 7,9 Mo | 530 Mo | 9,47 ms | 11,66 ms | oui |
| DuckDB réglé (4 threads, 4 Go) | 1,38 s | 7,9 Mo | 1 083 Mo | 9,31 ms | 10,81 ms | oui |
| Polars streaming | 0,94 s | 9,0 Mo | 852 Mo | 13,87 ms | 15,81 ms | **non** |

Le tri réduit la latence de lecture des fiches préfixe d'environ **71 %**
(DuckDB référence) à **72 %** (DuckDB réglé) sur cet échantillon. Les deux
variantes DuckDB préservent exactement le contenu ; Polars produit le même
nombre de lignes mais une empreinte différente et est donc disqualifié tant que
la divergence n'est pas expliquée. Le benchmark affiche désormais, en cas
d'écart, la liste des colonnes concernées et leurs types avant/après ; le
paramètre `--variantes` (et l'entrée du workflow du même nom) permet de ne
lancer que `polars` pour isoler son comportement. Deux causes ont été
identifiées et corrigées : Polars ne lisait pas la colonne Hive `date` sans
`hive_partitioning=True`, et l'empreinte globale dépendait de l'ordre des
colonnes (les colonnes sont désormais projetées par ordre alphabétique).
Le réglage `--streaming-chunk-size` (entrée du workflow du même nom) borne le
nombre de lignes par lot du moteur streaming ; `0` conserve le réglage
automatique de Polars.

La curation journalière est désormais soutenable : sur le run
[`46261022274`](https://github.com/OrientAbbey/abrip/actions/runs/46261022274),
`ingest,curate,publish` pour `rrc19` a terminé en 14 min 12, avec **59 650 291
éléments** curés en parallèle (contre 5 h 55 et un timeout auparavant). Le
benchmark a alors été relancé sur cette partition complète
(`date=2026-11-20`, run [`46262453043`](https://github.com/OrientAbbey/abrip/actions/runs/46262453043)) :
le tri DuckDB échoue avec `_duckdb.OutOfMemoryException` à **2,9 / 3,0 Gio**
de répertoire temporaire utilisé. Le budget disque prudemment plafonné du
workflow (3 Gio) empêche ainsi la saturation du runner, mais confirme que
DuckDB seul ne peut pas trier une journée entière dans ces limites.

Le même run a ensuite été répété avec **Polars seul**
(run [`46268386860`](https://github.com/OrientAbbey/abrip/actions/runs/46268386860))
sur cette partition complète de 584 Mo / 59 650 291 lignes :

| Moteur | Journée complète | Lecture médiane | p95 | Pic RAM | Conforme |
|---|---|---:|---:|---:|:---:|
| Entrée non triée | — | 1 078,30 ms | 1 159,88 ms | — | référence |
| DuckDB | OOM à 2,9/3,0 Gio de spill | — | — | — | — |
| Polars streaming | 96,3 s, 730 Mo de spill | **54,62 ms** | **56,71 ms** | **12 548 Mo** | oui |

Polars apporte un gain de lecture de **95 %** sur une vraie journée et
préserve exactement le contenu après correction des colonnes Hive et de
l'ordre de projection. DuckDB reste inutilisable sur cette taille avec le
budget de spill du workflow.

Deux tentatives de bornage mémoire ont ensuite été mesurées sur la même
partition : lots de 25 000 lignes avec 4 threads
(run [`46271923366`](https://github.com/OrientAbbey/abrip/actions/runs/46271923366),
66,5 s, pic RAM 12 341 Mo) puis lots de 25 000 avec 2 threads
(run [`46272515881`](https://github.com/OrientAbbey/abrip/actions/runs/46272515881),
80,5 s, pic RAM 12 576 Mo). Le pic reste identique : dans Polars 2.1, l'opération
de tri met la partition entière en mémoire, indépendamment de la taille des
lots et du nombre de threads du moteur streaming.

**Décision : tri cloud réactivé avec Polars 2.2 et un budget out-of-core.**
Les versions 2.1 et 2.2 sans budget avaient un pic de ~12 Go ; le réglage
`POLARS_OOC_MEMORY_BUDGET_MB=1024` (défini avant l'import de Polars) le ramène à
**1 796 Mo** pour 59,65 M lignes, avec 1 228 Mo de spill, un tri en 66,0 s, une
sortie conforme et des lectures à **38,60 ms / p95 41,68 ms** contre 713,72 ms
non trié (run [`46279746723`](https://github.com/OrientAbbey/abrip/actions/runs/46279746723)).
Le workflow de pipeline fixe donc `ABRIP_ETL__SORT_ENGINE=polars`,
`ABRIP_ETL__SORT_PARTITIONS=true` et le budget à 1 024 Mio ; le workflow de
benchmark utilise le même budget par défaut. Le moteur DuckDB reste disponible
pour les portables (réglage par défaut) mais n'est plus utilisé sur une journée
complète.

Validation en production : le run
[`46285740557`](https://github.com/OrientAbbey/abrip/actions/runs/46285740557)
(2026-11-19, `rrc19`, `ingest,curate,publish`) a publié une partition triée en
25 min 5. Le benchmark
[`46288291489`](https://github.com/OrientAbbey/abrip/actions/runs/46288291489)
lit cette partition en **49,50 ms / p95 51,68 ms** (60 690 043 lignes) contre
700 à 1 150 ms sur la même journée non triée : le tri actif en cloud est
confirmé sur des données réelles.

Le run complet [`46292062928`](https://github.com/OrientAbbey/abrip/actions/runs/46292062928)
(2026-11-18, toutes les étapes) a terminé en **31 min 23** : ingestion 136 s,
curation 946 s (57 981 567 éléments, tri inclus), indicateurs 202 s
(44 577 756 lignes — l'OOM passée sur cette étape a disparu avec le budget
Polars), détection 483 s (13 815 événements, 12 632 incidents), précalcul 16 s,
publication et manifeste. Les six étapes du pipeline sont donc désormais
soutenables sur une journée réelle d'un collecteur.

## 12. Non retenu

- BGPStream (§ 5).
- Réactiver le tri avant d'avoir exécuté et analysé le benchmark Polars/DuckDB sur des données réelles.
- Réactiver le tri sans réglage : cause directe de l'OOM.

## 13. Lot 20 — gains mesurés et plafond multi-collecteurs

L'analyse du code de la couche analytique et de la détection a isolé trois
calculs remplaçables sans changer les valeurs produites. Chacun a été mesuré
sur un jeu représentatif, puis couvert par un test d'équivalence
(`tests/test_optimisations_equivalence.py`) :

| Calcul | Avant | Après | Gain | Remplacement |
|---|---:|---:|---:|---|
| Group-by temporel des métriques | 14,8 s | 2,5 s | **5,8×** | `dt.truncate(every) + group_by` au lieu de `sort + group_by_dynamic` |
| Score z robuste de `churn_spike` | 208 s | 10,7 s | **19×** | médiane/MAD par `over("prefix")`, boucle limitée aux candidats |
| Validation RPKI/IRR | 12,4 s | 3,6 s | **3,5×** | index entier `(version, adresse, longueur)`, IPv4 et IPv6 |

Le point commun de ces trois gains est qu'ils suppriment un travail
algorithmique inutile (tri préalable, boucle Python par préfixe, reconstruction
de chaînes par ancêtre), et non qu'ils réduisent la qualité de l'analyse. Les
tests comparent chaque version à une implémentation de référence qui reproduit
l'ancien calcul, y compris les cas limites : MAD nul, série constante, moins de
six fenêtres, `0.0.0.0/0` face à `::/0`, préfixe invalide.

**Le plafond restant n'est plus analytique mais structurel.** Le run
multi-collecteurs [`46302713299`](https://github.com/OrientAbbey/abrip/actions/runs/46302713299)
a ingéré cinq collecteurs en 5 min 02, puis la curation a été **annulée à la
limite de 6 h** (19:51 → 01:46) sans atteindre les indicateurs. Un seul
collecteur, `route-views.napafrica`, représente 422 220 867 éléments traités en
1 h 44. La curation traitait les collecteurs séquentiellement ; c'est ce
séquencement qui empêchait un run complet de tenir.

Les micro-optimisations restantes (cache valley-free, index `correlate`, fusion
de la couverture, projection explicite) sont consignées dans
`docs/plan-optimisations.md` avec leur priorité et leur risque.

## 14. Lot 21 — curation à deux phases et cache des couples stables

Deux chantiers du plan ont été livrés.

**Curation bornée par collecteur (O5).** Le parcours séquentiel est remplacé,
quand `etl.collector_workers > 1`, par deux phases :

1. un pool unique de quatre processus parse les fichiers de **tous** les
   collecteurs (`_write_elements_parallele`) ; le débit de parsing reste celui
   du runner, sans attente entre collecteurs ;
2. un pool borné trie et écrit les RIB de chaque collecteur
   (`_finalize_collectors`) ; les tris Polars out-of-core se recouvrent.

Les pools ne sont jamais imbriqués : le parsing est terminé avant le tri, ce
qui évite les blocages `fork` + threads Polars. Les workers ne touchent pas au
catalogue DuckDB, qui n'accepte qu'un écrivain ; ils renvoient des
`_PartitionWrite` enregistrés par le processus père. Le workflow lit
`vars.ABRIP_ETL__COLLECTOR_WORKERS`, positionnée à `2` après les mesures du
lot 23 (voir section 15).

**Limite honnête.** Sur un runner GitHub à 4 vCPU, deux collecteurs triés en
parallèle ne créent pas de CPU : ils recouvrent le tri et le RIB, et réduisent
l'attente entre phases. Le gain doit être mesuré sur un run à deux puis cinq
collecteurs (durée, pic RAM, disque temporaire). Si le plafond de 6 h tient
toujours, la solution suivante est une répartition sur plusieurs runners — un
job de curation par collecteur — avec passage de relais par le dataset HF, sous
contrainte du disque de 14 Go du job d'agrégation.

**Couples stables incrémentaux (O3).** `_compute_stable_pairs` ne relit plus
quatorze jours de `bgp_elements` à chaque détection : chaque journée observée
est mémoïsée dans `analytics/stable_pairs/date=AAAA-MM-JJ/` sous la forme
minimale `(day, prefix, origin_asn, collector)`. La détection agrège les
partitions de la fenêtre ; une journée absente est recalculée à la demande puis
persistée. Le cache est toujours calculé sur tous les collecteurs, le filtre
`--collectors` restant appliqué à la lecture. L'écriture atomique utilise un nom
temporaire unique par processus, ce qui rend sûre la reconstruction concurrente
d'une même journée par les jobs de la matrice. Re-curer une journée supprime son
cache de stabilité, qui serait sinon périmé.

**Cloud.** Les runners sont éphémères : sans précaution, la fenêtre de 14 jours
serait vide et le filtre MOAS inactif. Le job de détection télécharge donc
seulement `analytics/stable_pairs/**` — quelques dizaines de mégaoctets par
jour, quelques centaines pour quatorze jours, contre plusieurs gigaoctets de
`bgp_elements` —, jamais les `bgp_elements` historiques. Après la détection, il
mémorise aussi la journée qui vient d'être curée (`--warm-stable-pairs`) afin
que le run suivant dispose de la veille. Un échec réseau est journalisé sans
bloquer la détection ; le dossier `.cache` de Hugging Face est supprimé avant
publication.

**Validation.** `tests/test_moas_stability.py` couvre l'équivalence avec un
calcul direct, le jour manquant, la lecture sans couche curée, le préchauffage
de la veille, la date du `ts` face au partitionnement et le filtre de
collecteurs. Un jeu synthétique de
quatorze jours × 1 M de lignes montre un second appel à 2,37 s contre 4,10 s
pour la relecture directe (1,7×, sans rouvrir `bgp_elements`). `tests/test_curate_parallele.py`
compare les sorties séquentielles et parallèles et vérifie que chaque pool reste
dans son budget. `tests/test_deploiement_cloud.py` vérifie le téléchargement
restreint au cache, le préchauffage limité aux journées complètes et la
tolérance aux pannes. Le chemin réel multi-processus a
été exécuté sur deux collecteurs. La démonstration conserve un rappel de 1,0.

## 15. Garde-fous de la mesure O5

Un run de curation de cinq collecteurs peut consommer six heures avant de
révéler un problème de mémoire ou de disque. La mesure est donc découpée en
deux temps.

**D'abord le risque, en quelques minutes.** `benchmark-curation-o5.yml`
télécharge une vraie partition (rrc19, `2026-11-20`, ~584 Mo), la partage par
liens physiques entre deux répertoires, puis lance deux tris Polars
`out-of-core` concurrents avec les réglages de production (`sort_partition`,
un thread et 1 024 Mio de budget par worker). Le script
`scripts/bench/benchmark_curation_o5.py` échantillonne la RAM cumulée via
`/proc/<pid>/statm` et le disque temporaire pendant l'exécution ; il échoue
explicitement si un worker échoue, si la durée dépasse 900 s, si la RAM dépasse
12 Gio ou le disque temporaire 8 Gio. Seuls `o5.json` et `o5.md` sont publiés
comme artefacts : la partition privée n'est jamais réexposée. Une durée témoin
est fournie par `--reference-s` (96,3 s mesurées sur la même partition), ce qui
donne une accélération sans tri séquentiel supplémentaire.

**Ensuite seulement le run réel.** Le `workflow_dispatch` de `pipeline.yml`
expose `collector_workers` (surcharge locale de la variable du dépôt) et
`timeout_minutes` : le run de mesure est borné à 60–120 min, avec contrôle du
disque avant ingestion et après curation.

**Résultats (2026-11-30).** Le benchmark
[`46404380608`](https://github.com/OrientAbbey/abrip/actions/runs/46404380608)
a terminé en 7 min 17 : deux tris de la partition rrc19 du 2026-11-20 (557 Mio,
59,65 M lignes) en 124,8 s, soit **1,54×** par rapport au tri unique de
96,3 s ; pic RAM cumulé 2 822 Mio, pic disque temporaire 954 Mio. Le run réel
[`46405808284`](https://github.com/OrientAbbey/abrip/actions/runs/46405808284)
a ensuite curé `route-views2` et `rrc19` : **307 761 211 éléments** et
**258 423 694 lignes RIB** en 5 245 s (1 h 27), pour 1 h 29 avec l'ingestion.
L'espace libre est passé de 86 à 82 Gio : ni le budget disque ni la limite de
2 h n'ont été approchés. Ces mesures ont conduit à activer
`ABRIP_ETL__COLLECTOR_WORKERS=2` dans le dépôt. Le gain sur cinq collecteurs
reste à confirmer lors du prochain run complet ; s'il dépasse 6 h, la
répartition sur plusieurs runners deviendra le levier suivant.

> **Mise à jour (2026-12-03) :** l'architecture a depuis retenu un collecteur
> par runner (matrice `max-parallel: 5`) avec
> `ABRIP_ETL__COLLECTOR_WORKERS: "1"` ; le réglage `2` décrit ci-dessus n'est
> plus celui du workflow cloud. Le run complet cinq collecteurs a depuis été
> exécuté au run [`47073105780`](https://github.com/OrientAbbey/abrip/actions/runs/47073105780) ;
> ses mesures sont détaillées en fin de document.

## 16. Lot 24 — curation répartie sur plusieurs runners

Le run à cinq collecteurs
[`46425935173`](https://github.com/OrientAbbey/abrip/actions/runs/46425935173)
a confirmé la limite : annulation à 5 h 55, aucun `collecteur curé` journalisé.
La phase de parsing mutualisé de O5 est une barrière — aucun tri ne commence
avant que tous les fichiers de tous les collecteurs soient parsés — et la somme
du travail CPU sur quatre cœurs (≈ 5 h 43 pour les trois collecteurs les plus
gros lors du run précédent) ne laisse pas de marge pour les tris et les RIB.

**Découpage retenu.** Le workflow `pipeline.yml` a deux jobs de données :

1. `curer_collecteur`, matrix `(jour, collecteur)` avec `max-parallel: 5`. Chaque
   runner ingère son collecteur, le cure avec un seul worker de tri, puis
   publie ses seules partitions `curated/**` dans le dataset HF (`--no-manifest`
   pour ne pas écraser le manifeste global). Un collecteur sans table de
   routage ce jour-là est toléré quand il est ciblé seul : ses mises à jour sont
   tout de même curées, tandis que la garde stricte reste active sur un run
   complet.
2. `aggreger`, matrix par jour, `needs: [dates, curer_collecteur]`. Il
   télécharge `curated/{bgp_elements,rib_snapshots}/date=J/collector=*/**`,
   `reference/**` et l'historique `analytics/{events,incidents}/*.parquet`
   (`scripts/deploy/telecharger_agregation.py`), puis enchaîne analytics,
   détection, précalcul et publication. Le cache `stable_pairs` reste téléchargé
   par `etape_detect`, qui préchauffe aussi la journée courante.

Le téléchargement de `events`/`incidents` est indispensable : la détection
fusionne avec ces fichiers **locaux** avant de les réécrire ; sans eux, un job
journalier écraserait l'historique distant. Le catalogue DuckDB peut être vide
dans le job d'agrégation : analytics, détection et précalcul lisent les Parquet
depuis le système de fichiers, pas depuis le catalogue. Le job `finalize`
existe toujours et régénère le manifeste depuis la liste distante. Le cron
récupère désormais une valeur de phases par défaut (auparavant
`inputs.stages` vide aurait tout désactivé).

**Premier retour d'exécution.** Les cinq jobs de curation du run
[`46499240220`](https://github.com/OrientAbbey/abrip/actions/runs/46499240220)
ont réussi en 2 h 03 de temps écoulé (jinx 11 s, rrc19 18 min 33, route-views2
1 h 23, rrc00 1 h 25, napafrica 2 h 04) : la limite de 6 h n'est plus un
problème pour la curation. L'étape analytics de l'agrégation a en revanche été
tuée avec le code 137 (OOM) : le job d'agrégation n'héritait pas de
`POLARS_OOC_MEMORY_BUDGET_MB`, alors que le moteur streaming de Polars avait déjà
montré un pic de 12,5 Go sur une seule journée sans budget. Le correctif ajoute
`POLARS_OOC_MEMORY_BUDGET_MB=1024` et `POLARS_MAX_THREADS=4` à l'environnement du
job d'agrégation (variables lues au moment de l'import de Polars). Le
téléchargement du curé complet est désormais le chemin critique ; les pistes
d'accélération (`hf_transfer`, plus de workers HF, cache des références) sont
à mesurer après ce correctif.

**Vérification et second essai.** `tests/test_deploiement_cloud.py` valide la matrice croisée,
l'enchaînement des jobs, le téléchargement d'agrégation et la tolérance RIB ;
`tests/test_telecharger_agregation.py` vérifie les motifs et le nettoyage de
`.cache`. Le run de confirmation
[`46533146888`](https://github.com/OrientAbbey/abrip/actions/runs/46533146888)
a bien téléchargé 4 234 fichiers en 7 min 52 s. Analytics a ensuite tourné 16 min 02 s,
puis le runner a terminé la commande avec le code 143 (SIGTERM). Les logs ne donnent
ni motif d'annulation ni diagnostic OOM ; contrairement au code 137 du run précédent,
143 seul ne prouve donc pas une pression mémoire. Le correctif OOC et le run de
référence restent non confirmés ; examiner les limites ou événements runner et
instrumenter mémoire/durée avant un nouvel essai complet.

## 17. Lot 25 — instrumentation du run et téléchargement HF (préparation)

Le code 143 du run `46533146888` reste inexpliqué : le job n'a pas atteint son
timeout de 360 min, le téléchargement avait réussi, et les seuls logs de
l'étape analytics sont son démarrage puis son arrêt. Aucune annotation de
runner ne documente une annulation, un OOM ou un timeout. La conclusion
honnête est donc qu'il manque des mesures, pas que la cause est connue.

**Instrumentation.** `scripts/deploy/monitorer_ressources.py` encadre désormais
le téléchargement et les phases `analytics`, `detect`, `precompute` et
`publish`. Il journalise en JSON :

- le RSS cumulé de l'arbre de processus via `/proc/<pid>/stat` ;
- la mémoire totale/disponible de l'hôte via `/proc/meminfo` ;
- les compteurs cgroup v2 (`memory.current`, `memory.peak`, `memory.max`,
  `memory.events`) ou v1 en repli, ce qui doit exposer `oom`, `high` ou une
  limite atteinte ;
- l'espace disque total, utilisé et libre au démarrage, à chaque relevé
  (15 s pour le téléchargement, 30 s pour les phases) et à la fin ;
- les événements `command_started`, `signal_received`, `resource_sample` et
  `command_finished`, avec `elapsed_seconds` et le code de sortie.

Si le moniteur reçoit un SIGTERM, il le journalise, le transmet au groupe de
processus enfant puis attend jusqu'à 30 s avant un SIGKILL. Les mesures restent
sur la sortie standard : aucun fichier de données ni artefact n'est ajouté au
dépôt HF. `tests/test_monitorer_ressources.py` couvre la lecture cgroup v2/v1,
`/proc/meminfo`, le RSS Linux, les événements de début/fin et la validation de
l'intervalle ; Windows exécute les tests sauf celui qui dépend de `/proc`.

**Téléchargement HF.** Le script d'agrégation émet maintenant
`duration_seconds`, `downloaded_bytes`, `downloaded_curated_bytes` et
`curated_bytes` après nettoyage du cache HF. Le run de référence
`46533146888` a téléchargé 4 234 fichiers en 7 min 52 s, mais n'a enregistré ni
octets ni nombre de workers : il ne permet donc pas de calculer un débit de
référence. Le prochain run fournira cette base.

> **Mise à jour (2026-12-03) :** les runs contrôlés `47062116933` et
> `47064793856` fournissent cette base : `10 181 447 455` octets en `340,3 s`
> et `283,5 s`, soit ≈ `30–36 Mo/s` avec `max_workers=16` (voir « Validation
> finale du lot 25 »).

Deux leviers sont activés, séparément de l'agrégation analytique :

| Levier | Réglage | Portée |
|---|---|---|
| Transport | `HF_XET_HIGH_PERFORMANCE=1` | uniquement l'étape de téléchargement du job `aggreger` |
| Concurrence de fichiers | `--max-workers 16` (`ABRIP_HF_DOWNLOAD_WORKERS`) | `snapshot_download`, via le script |

`hf_transfer` a été écarté : la documentation HF actuelle le déclare déprécié,
car Hub utilise Xet. Les versions sont épinglées dans les commandes du job :
`huggingface_hub==2.5.0` et `hf-xet==1.8.0` (compatibilité vérifiée localement).
Xet est utilisé automatiquement par `huggingface_hub` ; si le paquet `hf-xet`
manque, le client standard reste le repli. Le petit téléchargement
`stable_pairs` n'est pas modifié avant d'avoir une mesure dédiée.

**Premier run instrumenté (`46543581481`, 2026-12-01).** Le téléchargement
avec Xet haute performance et 16 workers a traité 4 234 fichiers en 133,851 s,
soit environ 10,18 Go (10 180 173 774 octets sous `curated/**`, 10 181 447 455
octets au total) : environ 76,1 Mo/s décimaux et **3,5× plus rapide** que les
7 min 52 s du run de référence, malgré des runners différents. C'est un signal
encourageant, pas encore une comparaison contrôlée : les blobs peuvent être en
cache côté HF ou runner ; il faut un autre run représentatif avant de retenir
le réglage comme gain établi. Pendant ce transfert, le RSS échantillonné a
atteint environ 4,56 Go au premier relevé, puis est redescendu près de 143 Mo ;
Xet haute performance mérite donc surveillance mémoire accrue.

Analytics a fonctionné 15 min 24 s avant que le moniteur voie son enfant sortir
avec `-15` (SIGTERM), puis Actions a annoté explicitement « The operation was
canceled ». Les ressources aux relevés précédant l'arrêt montrent un pic RSS
d'arbre de 8,71 Go, puis 6,8–7,4 Go ; la mémoire disponible hôte est tombée de
14,5 Go à 3,75 Go au dernier relevé. Le cgroup était jusque-là mal lu à la
racine, ce qui explique les compteurs `null` : le correctif lit maintenant le
chemin courant de `/proc/self/cgroup` et les compteurs de son sous-groupe.

**Compteurs cgroup corrigés (`46550425508`, commit `4735793`).** Le run du
2026-12-01 a fourni pour la première fois des compteurs cgroup lisibles. Avant
analytics, `oom_kill` valait 0. À 01:44:45, après environ 1 021 s, le RSS de
l'arbre atteignait 15,38 Go, `memory.current` 15,76 Go et
`memory.peak` 15,88 Go, tandis que la mémoire disponible de l'hôte tombait à
369 Mo. Au relevé de fin, à 01:44:51, `oom_kill` valait **1** avec un
`memory.peak` de 16,22 Go ; le moniteur a vu l'enfant sortir avec `-15`.
Actions a ensuite annoté l'étape « The operation was canceled ».

Cela établit qu'**un processus du cgroup a été tué par l'OOM killer pendant
analytics**, dans un contexte de pression mémoire extrême. Le compteur ne dit
pas quel processus a été tué et `-15` est un SIGTERM, pas la preuve que
l'OOM killer a directement terminé le processus Python. La chaîne exacte qui a
produit l'annulation reste donc inconnue.

**Attribution du pic.** Les logs précédents ne distinguaient pas les
sous-étapes : le pic survenait après 990 s, sans savoir quel calcul était en
cours. `compute_all` émet désormais un événement `analytics_step_started` puis
`analytics_step_finished` avec `analytics_step`, `analytics_step_status` et
`duration_s` pour `churn`, `aspath`, `upstream`, `coverage`, `visibility`,
`country`, `rpki_coverage` et `daily_summaries`. Le même changement libère
`churn` et `aspath` après leur écriture, calcule `coverage` et `visibility` avant
`upstream` pour ne pas faire coexister le group-by de visibilité avec le
DataFrame upstream volumineux, et libère `upstream`, `visibility`, `coverage`,
`country`, puis les références RPKI dès leur dernier usage. Les calculs et les
sorties ne changent pas ; ce changement doit être validé par un run instrumenté
et `tests/test_analytics_compute.py`.

**Run instrumenté `46616894543` et perte des logs.** Sur la branche
`fix/aggregation-ooc-budget`, analytics seule pour `2026-11-20` a de nouveau
échoué : à 630 s le RSS de l'arbre valait 9,97 Go, puis à 660 s `oom_kill`
passait à 1, le RSS tombait à 0 et `memory.peak` atteignait 15,87 Go avant un
SIGTERM. Le processus analytics disparaît donc au moment du compteur OOM, mais
la sous-étape active reste inconnue : après annulation manuelle du job bloqué,
GitHub a perdu l'archive de ses logs (`log not found`, absent du zip du run).
`logs/abrip.log`, écrit par la CLI, n'était pas non plus exporté.

**Logs durables.** La sortie console d'analytics est désormais capturée par
`tee` dans `$RUNNER_TEMP/analytics-logs/analytics-console.log`, et un artefact
`analytics-logs-<jour>` publie ce fichier avec `logs/abrip.log` sous
`if: always()`. L'étape analytics est bornée à 45 minutes pour qu'un moniteur
bloqué après OOM laisse les étapes de sauvegarde s'exécuter.

**Run `46629427950` : la VM meurt avant les étapes de sauvegarde.** Le
2026-12-01, sur le commit `f9ba123`, analytics a atteint 10,87 Go de RSS et
15,71 Go de cgroup à 990 s ; le dernier relevé du moniteur date de `11:01:52Z`.
Le job a ensuite été déclaré en échec à `11:47:00Z` alors que l'étape
« 1/4 Indicateurs » restait `in_progress` et que l'étape `if: always()` n'avait
jamais démarré : ni l'artefact `analytics-logs-2026-11-20` ni le log du job
n'existent, et le `timeout-minutes: 45` de l'étape n'a pas été appliqué. C'est
donc la VM du runner elle-même qui disparaît : aucune écriture locale ni étape
`always()` ne peut survivre à ce mode de panne. Un artefact ne devient utile
que si le processus analytics s'arrête avant le noyau.

**Arrêt par Polars avant le noyau.** Polars 2.1 a introduit
`POLARS_OOMKILL_THRESHOLD_MB` et `POLARS_OOMKILL_THRESHOLD_FRACTION` : quand les
allocations de Polars franchissent le seuil, la requête est interrompue et le
processus se termine sur `polars: memory usage exceeded ... aborting`. Le seuil
compare ces allocations à la RAM totale vue par Polars — le minimum de la RAM
système et des limites cgroup, soit ≈15,6 Gio ici — et non au cgroup courant,
qui inclut le cache de pages. Le job `aggreger` fixe désormais
`POLARS_OOMKILL_THRESHOLD_FRACTION=0.6`, soit ≈10 Go, et
`POLARS_OOC_LOG_METRICS=1` pour journaliser les statistiques de spill par
requête. Le mécanisme a été vérifié localement sur Polars 2.2.0 : avec un seuil
volontairement bas, la requête est abandonnée au lieu de saturer la machine. Le
runner survit donc à l'échec, l'étape `always()` publie l'artefact, et le dernier
`analytics_step_started` sans `analytics_step_finished` nomme la sous-étape
fautive. Le budget `POLARS_OOC_MEMORY_BUDGET_MB=1024` reste le réglage documenté
par Polars 2.1 pour le group-by hors mémoire : il ne borne que les opérations
capables de spiller, donc un pic de 10 Go n'implique pas qu'il soit ignoré.

**Run `46643837889` : attribution à `churn`.** Avec le seuil à 0,6, le runner a
survécu et l'artefact `analytics-logs-2026-11-20` a été publié — première fois
depuis le début de l'incident. Le journal ne contient qu'un marqueur
`sous-étape analytics démarrée: churn`, sans `finished` correspondant : c'est
donc la première agrégation de `churn` (`metric_churn_prefix`) qui a consommé
toute la mémoire, pendant 640 s, jusqu'à l'abandon
`polars: memory usage exceeded` (SIGABRT). Les métriques de spill le
confirment : 368 162 spills, 6,74 Go écrits puis relus, 2 008 s cumulées
d'écriture de spill. Le RSS est resté vers 1,5 Go les six premières minutes
(lecture des partitions), puis est monté à 8-10 Go dès l'agrégation ; aucune
sous-étape suivante n'a démarré.

**Découpage de `churn` par collecteur.** La clé de `metric_churn_prefix` et de
`metric_churn_asn` contient déjà `collector` : agréger chaque collecteur
séparément puis concaténer produit exactement les mêmes lignes, mais borne
l'état du group-by — deux `n_unique` par groupe — au cinquième. La liste des
collecteurs est lue dans les partitions (`_collecteurs_avec_donnees`) pour ne
jamais inventer un collecteur absent ni en oublier un présent ; un
`--collectors` explicite reste filtré dessus. Vérification :
`tests/test_optimisations_equivalence.py::test_churn_decoupe_par_collecteur_equivaut_au_passage_unique`
compare le résultat découpé à la référence `group_by_dynamic` en passage
unique, et `test_churn_equivaut_group_by_dynamic` reste vert.

**Run `46649665692` : le découpage seul ne suffit pas.** Le garde-fou a de
nouveau laissé le runner en vie et l'artefact a été publié, mais `churn` n'a
toujours pas terminé : 7 agrégats complets (3,5 collecteurs) puis
`polars: memory usage exceeded` à 480 s. Le détail est instructif — chaque
agrégat pris isolément aboutit (premier collecteur : 137 791 spills au lieu de
368 162 pour le passage unique), et le RSS se stabilise à 10,3-10,4 Go pendant
que les agrégats s'enchaînent. Le compteur d'allocations de Polars, lui, monte
à chaque agrégat : ce n'est pas un pic de calcul, c'est l'accumulation des
trames de résultat. `compute_churn` concaténait les cinq collecteurs, puis
`_persist` recopiait la trame entière deux fois (`with_columns` puis
`partition_by`) avant d'écrire.

**Run `46662468552` : persister DataFrames séparément ne suffit toujours pas.**
Polars a atteint son garde-fou pendant le calcul du collecteur `rrc00`, avant
qu'un DataFrame ne soit rendu à l'écriture. Les marqueurs existants ne
permettaient pas d'identifier si le pic venait de l'agrégat préfixe ou ASN ; ils
ne permettent pas non plus de conclure à un OOM-kill système (les compteurs OOM
sont restés nuls).

**Prochaine expérimentation : sink lazy direct.** `_churn_par_collecteur` livre
maintenant chaque agrégation sous forme de `LazyFrame`, avec marqueurs début/fin
par métrique et collecteur. `_EcritureParLots.ajouter_lazy` enchaîne une
partition par jour et appelle `sink_parquet(engine="streaming")` directement
vers des fichiers de staging, sans matérialiser le résultat complet en mémoire.
Les partitions existantes ne sont remplacées qu'après le calcul des métriques ;
les fragments précédents sont sauvegardés temporairement pendant publication et
restaurés en cas d'erreur. Les résultats vides ne créent pas de partition. Les lignes et tailles de fichiers restent
répertoriées au catalogue. `compute_churn` garde son chemin DataFrame pour les
tests et petits volumes. Ajout de tests sur le partitionnement lazy, le
remplacement idempotent, les lignes cataloguées et la conservation des données
publiées en cas d'échec du sink.

**Run `46690194417` : le sink lazy permet de terminer `churn`.** Les dix
agrégations churn se terminent en 348,8 s, avec les fragments Parquet écrits.
L'échec survient ensuite dans `aspath`, après son marqueur de démarrage et avant
son marqueur de fin. Polars atteint son seuil à 480 s ; le pic cgroup observé
est de 15,81 Gio, mais les compteurs `oom_kill` et `oom_group_kill` restent à
zéro. Le processus analytics se termine par `SIGABRT` propagé par Polars, pas
par un OOM-kill noyau.

**Run `46693763119` : le sink ne réduit pas l'état du group-by `aspath`.**
`aspath` démarre bien son sink lazy, mais Polars atteint immédiatement son
seuil pendant le group-by, avant le premier fragment. Le calcul est donc
volumineux dans son état d'agrégation, et non seulement dans la matérialisation
de son résultat.

**Run `46709554974` : la suppression de la clé texte ne suffit pas.** Le schéma
curé stocke bien `as_path_dedup` en `List[UInt32]`, et `n_unique` évite
l'allocation de `path_str`, mais `aspath` dépasse encore le seuil Polars pendant
son group-by global. Le pic cgroup est de 15,72 Gio, avec
`oom_kill=0` et `oom_group_kill=0`; l'échec reste donc une interruption
volontaire de la garde Polars.

**Run `46715654330` : le découpage temporel permet à `aspath` de terminer.**
Chaque
sink traite désormais un lot d'une heure au maximum, ou une fenêtre complète
pour les granularités supérieures, avec des bornes alignées sur
`window_start`. Les collecteurs restent agrégés ensemble dans chaque lot :
aucun résultat n'est dupliqué et les distincts restent exacts. Le staging
accumule les fragments et ne remplace les partitions publiées qu'après le
dernier lot réussi. Le chemin DataFrame de `compute_aspath` reste disponible
pour les tests et petits volumes. Les budgets OOC et les nombres de threads
restent inchangés ; `subhour_withdrawal` reste désactivé. `aspath` termine en
356,16 s et `upstream` en 111,87 s, mais `visibility` atteint ensuite le seuil
Polars (pic cgroup 15,71 Gio, compteurs OOM nuls) alors que le DataFrame
`upstream` est encore vivant.

**Run `46764481326` : le réordonnancement ne suffit pas.** `churn` et `aspath`
terminent, puis `visibility` atteint le seuil Polars pendant son
`group-by-partition` (pic cgroup 15,69 Gio, compteurs OOM nuls). Le déplacement
de `visibility` avant `upstream` a bien supprimé leur coexistence, mais le
group-by de visibilité est encore trop volumineux seul.

**Correction suivante : découper `visibility` par lots horaires.** Chaque lot
est borné sur `snapshot_ts`, puis écrit dans le même staging rollback-safe. Les
résultats ne sont pas dupliqués car toutes les agrégations de visibilité sont
clés par `snapshot_ts`. Pour `country`, le résumé par pays est relu depuis les
fragments publiés avec une agrégation streaming; le DataFrame détaillé de
visibilité n'est donc plus conservé en mémoire.

**Run `46772373874` : `visibility` et `upstream` terminent.** Le découpage
ramène `visibility` à 91,37 s; `upstream` termine en 79,39 s. L'échec est
ensuite attribué à `daily_summaries` : DuckDB ne peut pas allouer un bloc de
256 KiB alors que sa limite configurée de 1 Gio est à 953,5 Mio, sans compteur
OOM noyau. Les requêtes ont déjà un ordre de sortie explicite; désactiver la
conservation implicite de l'ordre d'insertion réduit cet état DuckDB sans
modifier les tables produites.

**Run `46776663542` : l'ordre d'insertion ne suffit pas.** Le même échec DuckDB
se reproduit à 953,5 Mio, toujours sans compteur OOM noyau. L'état consommé
provient donc de l'agrégation globale d'une journée, pas du tri implicite de
sortie.

**Run `46782179067` : agrégation collecteur par collecteur, puis fusion.** Le
traitement produit un partiel par collecteur, fusionne les compteurs de
`daily_prefix_origin` par somme et les couples de `daily_adjacency` par
`DISTINCT`; ces deux opérations sont équivalentes à l'agrégation globale. Le
run analytics-only réussit de bout en bout : `daily_summaries` termine en
352,69 s, `daily_adjacency` produit 9 043 191 lignes et `daily_prefix_origin`
31 750 174 lignes. Le pic cgroup observé est de 15 754 694 656 octets
(~14,67 Gio) avec `oom_kill=0` et `oom_group_kill=0`; le processus sort avec le
code 0. Le budget OOC de 1 024 Mo, `POLARS_MAX_THREADS`, le nombre de threads de
blocage et `subhour_withdrawal` restent inchangés.

**Run `46848312723` : échec de la détection, sans OOM noyau.** La reprise a
sauté la curation, téléchargé les données curées et terminé analytics. En
séquence, `detect.run` a construit son contexte, puis le moteur a écrit le
marqueur de démarrage du premier détecteur ; aucun marqueur de fin n'apparaît.
À 30 s, le moniteur mesure environ 1,55 Go de RSS d'arbre ; vers 43 s, Polars
écrit `memory usage exceeded POLARS_OOMKILL_THRESHOLD_MB or
POLARS_OOMKILL_THRESHOLD_FRACTION, aborting`, puis le traceback constate que le
sous-processus s'est terminé par `SIGABRT: 6`. Les compteurs cgroup restent à
`oom=0`, `oom_kill=0` et `oom_group_kill=0`. C'est donc un abandon par le garde-fou
mémoire de Polars, pas une preuve d'OOM-kill noyau.

Le nom du détecteur n'était pas présent dans la ligne console : le CLI configure
un formatter texte qui n'affiche que le message, alors que `detector=moas` était
un champ structuré. L'ordre d'exécution et la configuration montrent que MOAS
est le premier détecteur activé, mais ce run seul n'attribue pas explicitement
le message d'abandon à ce détecteur ni à une expression précise de son plan.
Le prochain patch rend le nom visible dans chaque message console de démarrage,
fin et erreur de détecteur, et corrige le chemin d'artefact du journal JSON :
le fichier est écrit sous `ABRIP_DATA_DIR/logs/abrip.log`, pas sous le chemin
relatif `logs/abrip.log`. La reproduction contrôlée avec ces deux améliorations
reste nécessaire avant d'optimiser un calcul, afin de garder des résultats
inchangés et ne pas deviner quelle agrégation doit être modifiée.

**Run `46856915673` : MOAS explicitement nommé, agrégation monolithique en
échec.** La console contient désormais `détecteur démarré: moas`, puis, environ
71 s plus tard, le garde-fou Polars ; aucun autre détecteur n'a démarré. Le
sous-processus est constaté en `SIGABRT: 6` à 10:33:45, avec
`oom=0`, `oom_kill=0` et `oom_group_kill=0`. L'arrêt est donc attribué au
détecteur MOAS, sans distinguer encore laquelle de ses agrégations de listes
franchit le seuil.

Le plan d'origine matérialisait une ligne par couple `(préfixe, origine)` pour
toute la journée, avec la liste des collecteurs et jusqu'à cinq chemins. La
sortie analytics du même jour compte 31 750 174 couples de ce type, alors que
seuls les préfixes annoncés par plusieurs origines peuvent produire un
événement MOAS. Le plan est décomposé en deux passes strictement équivalentes :

1. un décompte `n_unique(origin_asn)` par préfixe, sans colonne de liste, qui
   ne retient que les préfixes multi-origines ;
2. l'agrégation détaillée (pairs, collecteurs, dates, annonces, chemins),
   limitée par semi-jointure aux préfixes retenus à l'étape 1.

Les marqueurs `moas_multi_prefixes_started/finished` et
`moas_details_started/finished` publient le nombre de préfixes et de couples
effectivement agrégés ; ils localisent l'étape active si un nouvel arrêt natif
survient. `tests/test_optimisations_equivalence.py` compare cette décomposition
au plan monolithique d'origine, y compris le filtre anycast qui consomme les
chemins. Aucun seuil, filtre ou résultat métier n'est modifié ; budget OOC,
threads et `subhour_withdrawal` restent inchangés. La décomposition MOAS est
validée en cloud par le run
[`47048512741`](https://github.com/OrientAbbey/abrip/actions/runs/47048512741)
(détection verte, voir « Validation finale du lot 25 »).

**Run `46866070261` : MOAS terminé, échec déplacé vers `churn_spike`.** Les
marqueurs MOAS confirment la décomposition (`10 365` préfixes multi-origines,
`22 336` couples, `7 948` événements), puis `subprefix`, `rpki_invalid` et
`valley_free` terminent. Le garde-fou Polars arrête ensuite `churn_spike` avec
un pic cgroup d'environ `15,79 Go`, `oom=0` et `oom_kill=0`.

**Run `46932618064` : agrégation churn par collecteur, blocage sur `rrc00`.**
Le découpage par collecteur fait terminer `rrc19` et `route-views2`, puis
`rrc00` franchit le seuil pendant son agrégation principale. L'état du group-by
d'un seul collecteur reste trop volumineux pour la journée complète.

**Run `46935103116` : agrégation par lots réussie, fusion globale en échec.**
Le découpage des entrées par lots bornés (`_CHURN_INPUT_BATCH_ROWS = 500 000`)
fait terminer les quatre collecteurs : `rrc19` `39 175 626` fenêtres,
`route-views2` `14 629 508`, `rrc00` `45 468 874` et `route-views.napafrica`
`22 597 151` (811 lots). L'échec survient après `churn: fusion des agrégations
démarrée`, donc dans la fusion globale des `~121,9 M` lignes intermédiaires :
Polars écrit `memory usage exceeded POLARS_OOMKILL_THRESHOLD_MB or
POLARS_OOMKILL_THRESHOLD_FRACTION, aborting`, puis le sous-processus sort en
`SIGABRT: 6` à environ 10 min 1 s. Le pic cgroup atteint `15 949 283 328`
octets (~14,85 Gio), le RSS observé `7,43 Go`, avec `oom=0`, `oom_kill=0` et
`oom_group_kill=0`. L'espace disque libre passe d'environ `80,3 Go` à
`64,5 Go` pendant les agrégations.

La fusion globale tenait simultanément l'état de group-by de dizaines de
millions de couples `(préfixe, heure)` et les listes de pairs à dédoublonner.
La nouvelle fusion est bornée par fenêtre horaire : chaque agrégat de lot est
écrit dans un répertoire `window=...`, puis chaque fenêtre est fusionnée
indépendamment. Une fenêtre ne contient qu'une fraction de la journée
(environ `2 M` couples) et les fichiers intermédiaires de la fenêtre sont
supprimés après fusion. Le score z robuste est ensuite calculé en deux
agrégations par préfixe (médiane, MAD, écart-type, nombre de fenêtres), suivies
d'un scan filtré qui ne matérialise que les rares fenêtres au-dessus du seuil.
Les formules, seuils, preuves, scores et identifiants restent inchangés ;
`tests/test_optimisations_equivalence.py` compare les événements complets au
calcul monolithique avec trois collecteurs et des lots plus petits qu'une
fenêtre. Une validation d'échelle locale sur `864 480` lignes synthétiques
(`72 000` fenêtres, `24` heures, `4` collecteurs) produit une agrégation
identique au calcul monolithique et les événements attendus.

**Run `46949622110` : fusion churn bornée réussie, échec déplacé après `churn_spike`.**
Le commit `792749a` a fusionné les 4 515 fenêtres horaires (`74 158 870`
fenêtres au total) sans reproduire l'arrêt de la fusion globale. Le scoring
borné a également terminé : `1 506 798` préfixes, `2 042 417` fenêtres retenues,
puis `churn_spike` a terminé avec `status=ok` et `events=2042417`. L'échec est
survenu ensuite, pendant `visibility_drop` : Polars a écrit `memory usage
exceeded POLARS_OOMKILL_THRESHOLD_MB or POLARS_OOMKILL_THRESHOLD_FRACTION,
aborting`, suivi de `SIGABRT: 6`. Le pic cgroup observé est
`15 917 334 528` octets (~14,82 Gio), le RSS d'arbre a atteint
`14 586 572 800` octets, avec `oom=0`, `oom_kill=0` et
`oom_group_kill=0`; l'espace disque libre a chuté jusqu'à ~48,9 Go avant la
fin du processus.

Ce résultat valide la fusion bornée du churn, mais révèle une pression mémoire
résiduelle dans le moteur de détection : conserver des millions d'objets
`Event` Python et leurs trames simultanément fait dépasser le budget avant la
fin de `visibility_drop`. Le correctif `c2c071e` a libéré les objets `Event` par détecteur après
conversion en trame Polars et n'a conservé que les champs légers nécessaires
à la corrélation. Le correctif `374e5e8` a ensuite écrit ces trames sur disque
temporaire par détecteur.

**Runs `46974420561` et `46990704698` : échec dans `visibility_drop`.** Dans les
deux runs, `churn_spike` termine `status=ok` (`2 042 417` fenêtres retenues).
Le run `46990704698` confirme l'effet du spill disque : le RSS retombe à
~1,3 Gio après churn, mais `visibility_drop` provoque ensuite un `SIGABRT`
Polars (pic cgroup `15 896 551 424` octets, RSS max `15 160 565 760` octets,
`oom=0`, `oom_kill=0`, `oom_group_kill=0`). Le goulot se situe dans la
matérialisation de la grande trame `(snapshot_ts, prefix)` du détecteur de
visibilité. Le correctif retire la colonne `collectors` de cette trame et ne
récupère les collecteurs que pour les événements candidats ; il est validé par
le run [`47048512741`](https://github.com/OrientAbbey/abrip/actions/runs/47048512741)
(voir la section suivante).

## Validation finale du lot 25 (2026-12-03)

**Détection.** Le run [`47048512741`](https://github.com/OrientAbbey/abrip/actions/runs/47048512741)
(commit `24b732d`, branche `fix/trace-detection-memoire`) exécute
`analytics,detect` sur `2026-11-20` et termine vert en `1 h 10 min 54 s`.
`visibility_drop` est partitionné par hash de préfixe en `256` lots, produit
`4` événements et ne déclenche aucun `POLARS_OOMKILL`. Le journal de détection
donne `events=2 051 794`, `incidents=1 922 473`, avec une persistance de
`43,2 s`.

**Précalcul.** Le run [`47062116933`](https://github.com/OrientAbbey/abrip/actions/runs/47062116933)
(`precompute,publish`) télécharge `10 181 447 455` octets en `340,3 s`
(`max_workers=16`), calcule `98 666 378` lignes en `461 s`, puis publie en
`28 s`. Pendant le précalcul, le pic cgroup atteint `15 541 030 912` octets
(~`14,47 Gio`), le disque libre reste autour de `70 Gio`, et les compteurs
restent à `oom=0`, `oom_kill=0`.

**Publication et manifeste.** Le run [`47064793856`](https://github.com/OrientAbbey/abrip/actions/runs/47064793856)
(`publish`) télécharge les mêmes `10,18 Go` en `283,5 s` (≈ `35,9 Mo/s`),
publie en `12,4 s` sans modifier de fichier (« No files have been modified »),
puis exécute `finalize` en `22 s`. Le manifeste publié recense `11 135`
fichiers Parquet : `asn_prefix_stats=2`, `bgp_elements=497`,
`daily_adjacency=1`, `daily_prefix_origin=1`, `events=1`, `incidents=1`,
`metric_*=87` par table et `rib_snapshots=10 197`.

**Correction de `finalize`.** Le run `47062116933` avait publié en `28 s` mais
ignoré `finalize`. Le commit `90f068f` rend la condition explicite avec
`always()` et exige `needs.aggreger.result == 'success'` ; le run
`47064793856` confirme que le manifeste et la carte sont désormais générés
après une publication réussie.

**Téléchargement.** Le premier relevé de `133,9 s` (~`76 Mo/s`) n'est pas
reproduit : les deux mesures contrôlées donnent `283–340 s`, soit ≈ `30–36
Mo/s`. Le transport Xet et `max_workers=16` sont conservés pour leur
robustesse et l'absence d'erreur réseau, pas pour le gain initialement espéré.

## Run complet avec curation et contrôle des sorties (2026-12-03)

Le run [`47073105780`](https://github.com/OrientAbbey/abrip/actions/runs/47073105780)
sur le commit `fa32760` a exécuté toutes les phases pour `2026-11-20` et les
cinq collecteurs configurés. Il est vert, sans code 137 ni compteurs OOM. Le
collecteur `route-views.jinx` n’avait aucun fichier MRT ce jour-là ; sa curation
a correctement produit zéro élément. Les quatre autres ont été traités.

### Curation : volumes et durées par collecteur

| Collecteur | Updates téléchargés | RIB téléchargés | Éléments curés | Lignes RIB | Ingestion | Curation | Publication |
|---|---:|---:|---:|---:|---:|---:|---:|
| `rrc19` | 288 / 206 306 660 o | 3 / 266 075 606 o | 59 650 291 | 35 291 997 | 119 s | 779 s | 8 s |
| `rrc00` | 288 / 1 568 307 708 o | 3 / 1 281 737 439 o | 321 424 822 | 168 127 862 | 284 s | 5 059 s | 27 s |
| `route-views.napafrica` | 96 / 529 959 195 o | 12 / 1 476 406 885 o | 405 493 519 | 320 884 406 | 62 s | 7 241 s | 15 s |
| `route-views2` | 96 / 146 072 964 o | 12 / 953 421 691 o | 248 110 920 | 223 131 697 | 12 s | 3 649 s | 17 s |
| `route-views.jinx` | 0 / 0 o | 0 / 0 o | 0 | 0 | 3 s | 0 s | 2 s |

Total : `1 034 679 552` éléments curés et `747 435 962` lignes RIB.
Le chemin critique de curation est `route-views.napafrica` à `7 241 s`
(~2 h 00). Le run antérieur `46499240220` a pris `7 350 s` pour cette curation ;
ce seul écart de 109 s n’est pas une comparaison contrôlée de vitesse.

### Agrégation : durée, volume et ressources

| Phase | Run complet `47073105780` | Référence précédente | Lecture |
|---|---:|---:|---|
| Téléchargement curé HF | 216,991 s ; 10 181 608 353 o (curé : 10 180 334 672 o) | 283,48–340,327 s ; 10 181 447 455 o | ~46,9 Mo/s observés ici ; volume proche mais pas strictement identique |
| Analytics | 1 062,49 s ; 189 731 942 lignes | 1 030,97 s ; 189 731 942 lignes | +31,52 s (~3,1 %), même nombre de lignes |
| Détection | 2 970,94 s ; 2 061 099 lignes catalogue | 2 965,12 s ; 2 061 099 lignes catalogue | +5,82 s (~0,2 %), mais le total métier en sortie diffère légèrement |
| Précalcul | 388,60 s ; 98 666 378 lignes | 461,29 s ; 98 666 378 lignes | −72,69 s (~15,8 %), même nombre de lignes |
| Publication | 46,5 s | 12,4–28 s | Plus longue ; volume/fichiers publiés et contention réseau diffèrent |
| Job d’agrégation entier | 4 763 s (~1 h 19 min) | — | Sous le timeout de 360 min |
| Finalisation | 16 s ; manifeste à 12 267 fichiers Parquet | 22 s ; précédent manifeste à 11 135 fichiers | Les inventaires cumulatifs ne sont pas comparables directement |

Durées des sous-étapes de détection, tirées des journaux (`47048512741` est la
référence, `47073105780` le run complet, `47109046647` le contrôle sans
analytics) :

| Sous-étape | Référence | Run complet | Contrôle `detect` seul |
|---|---:|---:|---:|
| MOAS | 84,3 s | 29,9 s | 128,6 s |
| `churn_spike` | 1 793,2 s | 1 818,3 s | 2 783,7 s |
| `visibility_drop` | 879,3 s | 905,7 s | 1 148,1 s |
| `bogon` | 146,2 s | 131,6 s | 236,8 s |
| Enrichissement dataplane | 10,2 s | 31,4 s | 116,0 s |
| Corrélation | 8,4 s | 9,3 s | 12,0 s |
| Persistance | 43,2 s | 44,3 s | 59,9 s |

Les deux premiers runs sont proches en durée globale de détection ; le contrôle
isolé est nettement plus lent et ne démontre pas une régression du code à lui
seul. Réseau externe (enrichissement), runner partagé, ordre/fragmentation des
fichiers et conditions cloud ne sont pas contrôlés.

Maximums mémoire mesurés par le moniteur du job d’agrégation :

| Phase | RSS processus max | `memory.peak` cgroup | Espace disque libre observé | OOM |
|---|---:|---:|---:|---:|
| Téléchargement | 0,94 Gio | 11,15 Gio | 80,0–89,6 Gio | 0 |
| Analytics | 2,45 Gio | 14,38 Gio | 74,3–80,0 Gio | 0 |
| Détection | 9,17 Gio | 14,64 Gio | 61,6–78,9 Gio | 0 |
| Précalcul | 1,50 Gio | 14,64 Gio (pic conservé du job) | 71,1–78,3 Gio | 0 |
| Publication | 1,24 Gio | 14,64 Gio (pic conservé du job) | ~77,6 Gio | 0 |

Le téléchargement contrôlé antérieur de `47064793856` était plus lent
(`283,48 s`) pour `10 181 447 455` octets. Ce run est meilleur en débit, mais
les tailles diffèrent de `160 898` octets et il n’y a pas de répétitions
contrôlées sur le même état distant : cela ne suffit pas à conclure à un gain
reproductible.

### Vérification des résultats métier — écart à instruire

La détection de référence `47048512741` a annoncé `2 051 794` événements et
`1 922 473` incidents. Le run complet `47073105780` a annoncé `2 051 794`
événements et `1 922 471` incidents. Le contrôle `47109046647`, effectué sur
les partitions curées publiées par le run complet, sans analytics ni
publication, a annoncé `2 051 793` événements et `1 922 471` incidents. Il y a
donc deux incidents de moins que la référence, et le contrôle seul a une unité
d’événement de moins que le run complet.

Le contrôle retrouve le même nombre d’incidents que le run complet, mais un
événement de moins. Il ne compare pas les enregistrements à la référence
antérieure : les artefacts GitHub conservés contiennent les journaux, pas les
Parquet d’événements/incidents, et
le jeton Hugging Face local ne donne pas accès au dépôt dataset. Les valeurs
exactes (`event_id`, `incident_id`, scores, confiances, preuves, dates,
collecteurs et ordre) restent donc **non vérifiées**. Ne pas présenter le run
comme preuve de parité métier tant qu’une comparaison des Parquet historiques
n’a pas été possible. Aucune optimisation ne doit modifier ces résultats ;
seuls les processus/mesures de performance sont visés.

Le contrôle `47109046647` a duré `4 485,52 s` en détection contre `2 970,94 s`
au run complet, avec `memory.peak=16 048 537 600` octets (~14,95 Gio), zéro
OOM et un téléchargement de `10 359 047 710` octets en `81,589 s` (ce chiffre
inclut des octets de cache/métadonnées et n’est pas directement comparable au
volume curé). Ce contrôle est une seule répétition ; l’écart de durée ne permet
pas d’isoler la charge runner, l’ordre des fichiers ou une variation du calcul.

**À faire avant de conclure sur l’équivalence :** obtenir les Parquet de
référence ou un artefact de comparaison, puis comparer par ensembles triés les
`event_id` et `incident_id` et, pour chaque identifiant, tous les champs métier.
Si la comparaison exacte n’est pas disponible, conserver explicitement cette
limite ; ne pas réécrire ni « corriger » les résultats en se basant sur les
comptages seuls. La PR [#75](https://github.com/OrientAbbey/abrip/pull/75) a été
fusionnée dans `main` le 2026-12-04 au commit `ece05dc`.

## 18. Correctif de publication ciblée et parité `rrc19` (2026-12-04)

La publication `upload_folder` vers Hugging Face laissait en place les anciens
fragments Parquet d’une partition déjà publiée : un rejeu cumulait les lignes de
l’ancien et du nouveau fragment, d’où le surplus de `bgp_elements`. Le correctif
supprime d’abord les fichiers de la partition curée ciblée encore présents dans
le dépôt distant, puis ajoute les nouveaux fichiers dans le même commit
atomique (`scripts/deploy/run_pipeline.py`, options de comparaison dans
`.github/workflows/pipeline.yml`, tests dans `tests/test_deploiement_cloud.py`).

Preuves cloud :

| Étape | Run | Résultat |
|---|---|---|
| Ingestion, curation et publication `rrc19` | [`47341651624`](https://github.com/OrientAbbey/abrip/actions/runs/47341651624) | Réussies ; le nettoyage des anciens fragments est effectif |
| Comparaison exacte `rrc19` au 2026-11-20 | [`47345631245`](https://github.com/OrientAbbey/abrip/actions/runs/47345631245) | `identical` |

La révision de référence est `c70ff09a1362f37baead0b74ab75e85998fc1d7b`.
Les deux côtés comptent `59 650 291` lignes `bgp_elements` et `35 291 997`
lignes `rib_snapshots`, avec `baseline_only_rows = candidate_only_rows = 0`.

**Limites.** Seul `rrc19` est validé. Le rapport `identical` de
`route-views.jinx` porte sur 0 fichier et 0 ligne des deux côtés : ce n’est pas
une validation de données réelles. Les comparaisons de `route-views.napafrica`,
`rrc00` et `route-views2` ont été annulées et ne prouvent rien. Aucune parité
n’est revendiquée pour ces collecteurs. La fusion de la PR #75 est effective au
commit `ece05dc`, avec CI post-merge verte (run
[`47397427445`](https://github.com/OrientAbbey/abrip/actions/runs/47397427445)).
