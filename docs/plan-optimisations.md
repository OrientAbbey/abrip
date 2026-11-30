# Plan d'optimisation du pipeline ABRIP

État au **30/11/2026**, après le lot 20 (trois gains mesurés) et le run
multi-collecteurs [`46302713299`](https://github.com/OrientAbbey/abrip/actions/runs/46302713299).
Ce document est le registre des pistes restantes : une ligne n'est cochée
qu'après mesure et équivalence vérifiée.

## 1. Règle de conduite

Une optimisation n'est retenue que si les trois conditions sont réunies :

1. **Mesure avant/après** sur un volume représentatif (PoC local ou run cloud) ;
2. **Équivalence fonctionnelle** démontrée par un test qui compare à
   l'implémentation de référence (voir `tests/test_optimisations_equivalence.py`) ;
3. **Aucune régression** de la démo (`abrip demo verify`, rappel 1.0) ni de la
   suite complète.

Le run multi-collecteurs a montré que le goulot n'est plus le tri ni le parsing
d'un collecteur isolé, mais la **curation de plusieurs collecteurs
séquentiels** : `route-views.napafrica` seul représente 422 220 867 éléments
traités en 1 h 44, et l'étape de curation a été annulée à la limite de 6 h
après avoir dépassé 5 h 55. Les priorités ci-dessous en tiennent compte.

## 2. Gains déjà réalisés (lot 20)

| # | Optimisation | Fichiers | Gain mesuré | Équivalence |
|---|---|---|---:|---|
| G1 | `dt.truncate` + `group_by` au lieu de `sort` + `group_by_dynamic` | `analytics/metrics.py` (`compute_churn`, `compute_aspath`, `compute_upstream`) | 14,8 s → 2,5 s (**5,8×**) | `test_churn_equivaut_group_by_dynamic`, `test_aspath_equivaut_group_by_dynamic`, `test_upstream_equivaut_group_by_dynamic`, `test_truncate_et_group_by_dynamic_decoupent_identiquement` |
| G2 | Score z robuste par fonctions fenêtre (MAD par préfixe) | `anomaly/detectors.py` (`ChurnSpikeDetector`) | 208 s → 10,7 s (**19×**) | `test_churn_spike_fenetre_equivaut_boucle_par_prefixe`, `test_churn_spike_mad_nul_replie_sur_ecart_type`, `test_churn_spike_serie_constante_et_vide_ne_produit_rien` |
| G3 | Index RPKI/IRR entier `(version, adresse, longueur)`, IPv4 + IPv6 | `reference/rpki.py`, `reference/irr.py` | 12,4 s → 3,6 s (**3,5×**) | `test_index_rpki_entier_equivaut_index_textuel`, `test_index_rpki_distingue_ipv4_et_ipv6_pour_la_route_par_defaut`, `test_index_irr_entier_equivaut_index_textuel` |

## 3. Pistes restantes

Légende priorité : **P0** = débloque les runs multi-collecteurs ou le régime
permanent ; **P1** = gros gain mesurable ; **P2** = gain moyen, risque faible ;
**P3** = confort.

| # | Piste | Priorité | Gain attendu | Risque principal | Statut |
|---|---|---|---|---|---|
| O1 | Base de détection partagée | P0 | détection 483 s → ~300 s (à mesurer) | mémoire du cadre intermédiaire | à faire |
| O2 | `subhour_withdrawal` vectorisé | P1 | prérequis avant activation | changement de sémantique des fenêtres | à faire |
| O3 | Couples stables incrémentaux | P0 | supprime la relecture de 14 jours à chaque détection | fraîcheur / trous de collecte | à faire |
| O4 | RIB parsé une seule fois en curation | P1 | ~2× sur la partie RIB | double écriture atomique | à faire |
| O5 | Concurrence bornée entre collecteurs | P0 | temps ≈ max(coll) au lieu de somme | RAM/disque cumulés, publication HF | à faire |
| O6 | Cache des violations valley-free | P2 | moins d'appels répétés par chemin | mémoire | à faire |
| O7 | Index par préfixe dans `correlate` | P2 | corrélation linéaire au lieu de O(E×B) | aucun | à faire |
| O8 | Fusion de `compute_coverage` | P2 | évite un scan complet supplémentaire | cohérence avec les tables journalières | à faire |
| O9 | Projection explicite des colonnes | P2 | moins de décodage de colonnes imbriquées | aucun | à faire |
| O10 | Budget OOC et warning Polars | P3 | stabilité mémoire | ne pas augmenter les threads | à surveiller |

## 4. Détail des pistes

### O1 — Base de détection partagée (P0)

**Constat.** `run_detection` construit un `DetectionContext` unique, mais chaque
détecteur relit et ré-agrège `context.elements` : `MoasDetector`,
`SubprefixDetector`, `RpkiInvalidDetector`, `BogonDetector` et
`ChurnSpikeDetector` font tous un `group_by` proche de `(prefix, origin_asn)`
avant de collecter. `VisibilityDropDetector` utilise le RIB, `ValleyFreeDetector`
les chemins. Sur une journée de 60 M de lignes, ces agrégations répétées pèsent
lourd (483 s de détection mesurées pour un collecteur).

**Proposition.** Calculer une fois par run un cadre de base
`(prefix, origin_asn, peers, collectors, first_seen, last_seen, announcements,
paths)` et le passer aux détecteurs qui n'ont besoin que de ces champs. Les
détecteurs spécifiques (churn horaire, valley-free, visibilité) gardent leur
propre agrégation.

**Vérification.** Un test d'équivalence par détecteur : mêmes événements
(identifiants, scores, preuves) avec et sans base partagée. Mesurer le pic
mémoire, car le cadre reste matérialisé plus longtemps.

### O2 — `subhour_withdrawal` vectorisé (P1)

**Constat.** Le détecteur est désactivé par défaut
(`configs/detection.yaml`). Son agrégation est déjà faite avec `dt.truncate`,
mais la suite est une boucle Python sur **tous** les buckets retraits
(`to_dicts()` puis comparaison au bucket précédent et au suivant). Sur 60 M de
lignes, l'activation en l'état serait coûteuse.

**Proposition.** Exprimer la comparaison au bucket précédent et le
rétablissement avec `shift().over(["prefix", "origin_asn"])`, puis filtrer les
seuls candidats avant la boucle Python. Le calibrage sur données réelles
viendra ensuite, comme prévu par la feuille de route du lot 16.

**Vérification.** Tests existants de `tests/test_detection_subhoraire.py`
conservés, plus un test d'équivalence entre la version boucle et la version
fenêtrée sur une série synthétique.

### O3 — Couples stables incrémentaux (P0)

**Constat.** `_compute_stable_pairs` relit jusqu'à
`stability_lookback_days` (14 par défaut) de `bgp_elements` à **chaque**
détection, pour compter les jours de présence de chaque couple
`(préfixe, origine)`. En régime permanent, c'est un coût caché qui croît avec
l'historique et double presque la lecture de la couche curée.

**Proposition.** Persister une table `stable_pairs` par jour
(`date=AAAA-MM-JJ`), calculée une fois par journée curée, puis agréger les
14 dernières partitions. En cas de trou, reconstruire la fenêtre complète une
seule fois. La sémantique — au moins `stability_min_days_seen` jours distincts —
reste identique.

**Vérification.** Test d'équivalence entre le calcul complet et l'agrégation
incrémentale sur une série de jours, y compris avec un jour manquant.

### O4 — RIB parsé une seule fois (P1)

**Constat.** La curation d'un RIB produit deux sorties : les éléments
(`bgp_elements`) et les instantanés (`rib_snapshots`). Le fichier MRT est
aujourd'hui parcouru deux fois, ce qui double le coût de parsing de la partie
RIB.

**Proposition.** Un seul parcours qui écrit les deux flux en parallèle, ou
dérivation des instantanés depuis les éléments déjà normalisés quand la
sémantique le permet. Conserver l'écriture atomique et l'idempotence.

**Vérification.** Comparer les deux sorties (lignes, contenu, horodatages) avant
et après sur un RIB de test ; `tests/test_curate_rib.py` étendu.

### O5 — Concurrence bornée entre collecteurs (P0)

**Constat.** Les collecteurs sont traités **séquentiellement** ; le parallélisme
à quatre processus est interne à un collecteur. Le run multi-collecteurs
`46302713299` a dépassé la limite de 6 h en curation, avec un collecteur
`napafrica` à lui seul à 422 220 867 éléments en 1 h 44.

**Proposition.** Traiter un petit nombre de collecteurs en parallèle
(configurable, par exemple 2 ou 3), avec un budget mémoire et disque agrégé.
Le tri Polars OOC reste borné par `POLARS_OOC_MEMORY_BUDGET_MB` **par
processus** : le budget doit être divisé ou le nombre de workers limité en
conséquence. La publication HF doit rester sérialisée ou utiliser des chemins
distincts.

**Vérification.** Run cloud sur deux collecteurs, comparaison des durées et du
pic RAM ; vérifier qu'aucune partition n'est écrasée et que le manifeste reste
complet.

### O6 — Cache des violations valley-free (P2)

**Constat.** `ValleyFreeDetector` appelle `valley_free_violation` pour chaque
`(prefix, path_str)` distinct. Un même chemin revient souvent sur plusieurs
préfixes.

**Proposition.** Mémoïser le résultat par tuple de chemin pendant la durée d'un
run (dictionnaire borné), ou pré-classifier les liens une fois. Gain modéré,
risque mémoire faible.

### O7 — Index par préfixe dans `correlate` (P2)

**Constat.** `correlate` parcourt tous les buckets pour chaque événement et
filtre par préfixe via `key.startswith(...)`, soit O(E×B) dans le pire cas.

**Proposition.** Indexer les buckets par préfixe (`dict[prefix, list[bucket]]`).
Le comportement de regroupement et les identifiants d'incident restent
identiques ; seul le parcours change.

**Vérification.** Test d'équivalence sur un jeu d'événements couvrant plusieurs
préfixes et fenêtres.

### O8 — Fusion de `compute_coverage` (P2)

**Constat.** `compute_coverage` scanne `bgp_elements` pour les origines
distinctes, alors que `metric_churn_asn` et les tables journalières contiennent
déjà cette information par jour.

**Proposition.** Dériver la couverture des tables journalières ou de
`metric_churn_asn`, avec repli sur le scan direct si la table est absente.
Attention à la définition : la couverture compte les AS **observés**, pas les
annonces ; l'équivalence doit être testée sur ce point.

### O9 — Projection explicite des colonnes (P2)

**Constat.** Les scans lisent parfois des colonnes larges et imbriquées
(`as_path`, `communities`, `as_path_dedup`) alors que seuls quelques champs sont
nécessaires. Polars pousse les projections, mais une projection explicite avant
les expressions lourdes réduit encore le décodage.

**Proposition.** Ajouter un `.select(...)` en tête des fonctions de métriques et
de détection, en conservant les colonnes utilisées en aval. Aucun changement de
valeur attendu.

### O10 — Budget OOC et warning Polars (P3)

**Constat.** `POLARS_MAX_BLOCKING_THREAD_COUNT reached (512)` est un symptôme
bénin du tri out-of-core, connu en amont (issue Polars #30413). Le budget
`POLARS_OOC_MEMORY_BUDGET_MB=1024` ramène le pic à ~1,8 Go sur 60 M de lignes.

**Proposition.** Ne pas augmenter le nombre de threads bloquants. Surveiller le
spill (`1 228 Mo` mesurés) et le pic RAM si une journée grossit. Un filtre de
log ciblé peut être ajouté pour ne pas inquiéter l'opérateur, sans changer le
moteur.

## 5. Suivi du run multi-collecteurs

| Élément | Valeur |
|---|---|
| Run | [`46302713299`](https://github.com/OrientAbbey/abrip/actions/runs/46302713299) |
| Date | 2026-11-29 19:45 UTC → 2026-11-30 01:46 UTC |
| Ingestion | 19:46:13 → 19:51:15 (5 min 02), succès |
| Curation | 19:51:15 → 01:46:20 (5 h 55), **annulée** à la limite de 6 h |
| Collecteurs | 5 |
| Volume le plus lourd | `route-views.napafrica` : 422 220 867 éléments en 1 h 44 |
| Étapes suivantes | indicateurs, détection, précalcul, publication : non exécutées |

Conclusion : le pipeline d'un collecteur est soutenable (31 min 23 sur
58 M éléments), mais la curation de cinq collecteurs ne tient pas dans un job
de 6 h. La priorité O5 (concurrence entre collecteurs) et O3 (coûts cachés de
détection) priment sur les micro-optimisations.

## 6. Ordre d'exécution recommandé

1. **O5** — mesurer un run à deux collecteurs en parallèle borné ;
2. **O3** — supprimer la relecture de 14 jours en détection ;
3. **O1** — partager la base d'agrégation des détecteurs ;
4. **O4** — parse unique du RIB ;
5. **O2** — vectoriser `subhour` avant de l'activer ;
6. **O6, O7, O8, O9** — gains de confort, à faire au fil des touches ;
7. **O10** — surveillance continue, sans changement de réglage.
