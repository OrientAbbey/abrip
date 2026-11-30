# Plan d'optimisation du pipeline ABRIP

État au **30/11/2026**, après le lot 20 (trois gains mesurés) et le run
multi-collecteurs [`46302713299`](https://github.com/OrientAbbey/abrip/actions/runs/46302713299).
Ce document est le registre des pistes restantes : une ligne n'est cochée
qu'après mesure et équivalence vérifiée. Le suivi opérationnel détaillé du lot
unique en cours (cases à cocher, critères de sortie, résultats et PR) est dans
[`docs/suivi-lot25-optimisations.md`](suivi-lot25-optimisations.md).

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
| O3 | Couples stables incrémentaux | P0 | supprime la relecture de 14 jours à chaque détection | fraîcheur / trous de collecte | **fait (lot 21)** |
| O4 | RIB parsé une seule fois en curation | P1 | ~2× sur la partie RIB | double écriture atomique | à faire |
| O5 | Concurrence bornée entre collecteurs | P0 | tris/RIB recouvrés ; parsing mutualisé | RAM/disque cumulés, publication HF | **fait (lot 21), mesuré (lot 23), répartition multi-runners (lot 24)** |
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

### O3 — Couples stables incrémentaux (P0) — **fait (lot 21)**

**Constat.** `_compute_stable_pairs` relisait jusqu'à
`stability_lookback_days` (14 par défaut) de `bgp_elements` à **chaque**
détection, pour compter les jours de présence de chaque couple
`(préfixe, origine)`. En régime permanent, c'était un coût caché qui croît avec
l'historique et double presque la lecture de la couche curée.

**Mise en œuvre.** Chaque journée observée est mémoïsée dans
`analytics/stable_pairs/date=AAAA-MM-JJ/` sous la forme minimale
`(day, prefix, origin_asn, collector)`, dédoublonnée. La détection agrège les
partitions de la fenêtre ; une journée absente du cache (premier déploiement,
reprise après un trou, rétro-remplissage) est recalculée à la demande depuis
`bgp_elements` puis persistée. Le cache est toujours calculé sur **tous** les
collecteurs de la journée, et le filtre `--collectors` n'est appliqué qu'à la
lecture : une partition partielle ne peut donc pas être réutilisée à tort.
L'écriture atomique utilise un nom temporaire unique par processus, ce qui rend
les jobs de la matrice journalière sûrs lorsqu'ils reconstruisent la même
journée en parallèle ; le dernier écrivain gagne et les écritures sont
identiques par construction. Enfin, re-curer une journée (rétro-remplissage,
correction de données) supprime son cache de stabilité, qui serait sinon
périmé jusqu'à quatorze jours.

**Cloud.** Les runners GitHub étant éphémères, le job de détection télécharge
au démarrage `analytics/stable_pairs/**` seulement — de l'ordre de quelques
dizaines de mégaoctets par jour, quelques centaines pour quatorze jours, sans
commune mesure avec les plusieurs gigaoctets de `bgp_elements` : sans
cela, la fenêtre de 14 jours serait vide et le filtre MOAS inactif. Après la
détection, la journée qui vient d'être curée est elle aussi mémorisée
(`--warm-stable-pairs`, réservé aux journées complètes) : le run suivant
dispose ainsi de la veille, qu'il ne pourrait pas recalculer localement. Un
échec réseau est journalisé sans bloquer la détection, et le dossier de
métadonnées `.cache` n'est jamais publié.

**Vérification.** `tests/test_moas_stability.py` (classe
`TestCacheCouplesStables`) : équivalence avec un calcul direct de référence,
jour manquant reconstruit, lecture depuis le cache sans la couche curée,
préchauffage de la veille, date du `ts` face à la partition, et filtre de
collecteurs respecté.
`tests/test_deploiement_cloud.py` vérifie le téléchargement restreint au cache
et sa tolérance aux pannes. Les tests historiques de stabilité MOAS restent
inchangés et passent.

**Mesure locale.** Sur quatorze jours synthétiques de 1 M de lignes chacun
(200 000 couples, cinq doublons par couple, colonnes `as_path` et
`communities` incluses), le calcul direct relit 14 M de lignes en 4,10 s ; le
second appel incrémental agrège seulement le cache en 2,37 s, soit **1,7×**,
sans rouvrir un seul `bgp_elements`. Le gain croît avec le taux de duplication
réel (des dizaines à des centaines d'annonces par couple en production) et avec
la largeur des colonnes évitées. Le cache pèse ici 0,96 Mo par jour pour
200 000 couples, soit environ 5 Mo par jour et par million de couples ; son
avantage sur la couche curée augmente avec la duplication réelle, chaque couple
y apparaissant des dizaines de fois.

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

### O5 — Concurrence bornée entre collecteurs (P0) — **fait (lot 21)**

**Constat.** Les collecteurs étaient traités **séquentiellement** ; le
parallélisme à quatre processus était interne à un collecteur. Le run
multi-collecteurs `46302713299` a dépassé la limite de 6 h en curation, avec un
collecteur `napafrica` à lui seul à 422 220 867 éléments en 1 h 44.

**Mise en œuvre.** Deux phases, pour éviter les pools imbriqués (fragiles avec
`fork` et les threads Polars) :

1. **Parsing mutualisé.** Tous les fichiers de tous les collecteurs entrent dans
   un pool unique de quatre processus (`_write_elements_parallele`). Le débit de
   parsing reste celui du runner, sans qu'un collecteur attende les autres.
2. **Tri et RIB bornés.** Chaque collecteur est ensuite trié et clos dans un
   pool de `etl.collector_workers` processus (`_finalize_collectors`). Les tris
   Polars OOC et les écritures RIB de plusieurs collecteurs se recouvrent.

Le catalogue DuckDB n'accepte qu'un écrivain : les workers ne touchent jamais
au catalogue, ils renvoient des `_PartitionWrite` que le processus père
enregistre (`_register_outcome`). La valeur par défaut reste 1, donc les
installations locales, la démo et les tests ne changent pas de comportement. Le
workflow n'utilise plus `collector_workers` : un seul collecteur est curé par
runner, donc la concurrence intra-job est inutile (et le budget OOC reste d'un
seul processus). Le réglage reste disponible pour une curation locale de
plusieurs collecteurs ; la variable du dépôt est conservée à `2` pour cet usage.

**Limite honnête.** Sur un runner GitHub à 4 vCPU, la concurrence ne crée pas de
CPU : elle recouvre les phases et réduit l'attente entre parsing, tri et RIB. Le
gain a été mesuré (voir ci-dessous). Si la curation de cinq collecteurs reste
au-delà de 6 h malgré l'activation, le prochain levier n'est pas un réglage mais
une **répartition sur plusieurs runners** (un job de curation par collecteur,
avec passage de relais par le dataset HF), à condition de maîtriser le disque du
job d'agrégation.

**Mesure cloud (2026-11-30).**

| Étape | Run | Résultat |
|---|---|---|
| Deux tris Polars concurrents sur la partition rrc19 du 2026-11-20 | [`46404380608`](https://github.com/OrientAbbey/abrip/actions/runs/46404380608) | 124,8 s pour 2 workers, contre 2 × 96,3 s mesurées en tri unique : **1,54×** ; pic RAM cumulé 2 822 Mio, pic disque temporaire 954 Mio ; borne 20 min non atteinte |
| Curation réelle de deux collecteurs (`route-views2`, `rrc19`) | [`46405808284`](https://github.com/OrientAbbey/abrip/actions/runs/46405808284) | 307 761 211 éléments et 258 423 694 lignes RIB en **5 245 s (1 h 27)**, ingestion incluse 1 h 29 ; 82 Gio libres après curation ; contrôles disque et limite de 2 h respectés |

Le run précédent à cinq collecteurs
([`46302713299`](https://github.com/OrientAbbey/abrip/actions/runs/46302713299))
avait été annulé après 5 h 55 sans atteindre les indicateurs. Deux collecteurs
complets sont maintenant curés en 1 h 27 ; la mesure ne prouve pas que cinq
collecteurs tiennent sous 6 h, mais elle écarte le blocage et l'épuisement des
ressources. La variable du dépôt `ABRIP_ETL__COLLECTOR_WORKERS` est passée à `2`.

**Vérification.** `tests/test_curate_parallele.py` :
`test_curate_day_parallele_par_collecteur_equivaut_au_sequentiel` compare
partitions et volumes entre les deux modes ; un test vérifie qu'un collecteur
unique ne déclenche pas le pool borné. Le chemin réel multi-processus a été
exécuté hors tests (deux collecteurs, six fichiers) : 12 éléments, deux
partitions enregistrées, fichiers présents.

**Garde-fous avant le run long.** Le workflow manuel
`benchmark-curation-o5.yml` télécharge une vraie partition, la partage entre
deux répertoires par liens physiques, puis lance deux tris Polars concurrents
avec les réglages de production. Il échoue en quelques minutes si un travailleur
échoue, si la durée, la RAM cumulée ou le disque temporaire dépassent les
limites ; il ne téléverse que des mesures. Le `workflow_dispatch` de
`pipeline.yml` accepte désormais `collector_workers` et `timeout_minutes` : une
mesure peut donc être bornée à une heure sans toucher à la configuration
globale, et deux contrôles disque encadrent l'ingestion et la curation.

**Limite structurelle atteinte.** Le run à cinq collecteurs
[`46425935173`](https://github.com/OrientAbbey/abrip/actions/runs/46425935173)
a été annulé à 5 h 55 **sans qu'aucun collecteur soit finalisé** : le parsing de
tous les fichiers est une barrière dans O5, et la somme du travail CPU
(napafrica 1 h 44 + route-views2 2 h 09 + rrc00 1 h 50 sur quatre cœurs) laisse
moins d'une heure pour les tris. Aucun réglage ne crée de CPU sur un runner de
4 vCPU : le lot 24 répartit donc la curation sur un runner par collecteur, avec
publication HF intermédiaire et un job d'agrégation par jour (voir section 16 de
`docs/analyse-optimisation-pipeline.md`).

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

1. **Vérifier la répartition multi-runners** sur un run complet : un job par
   (jour, collecteur), puis l'agrégation journalière ; confirmer le manifeste
   et l'historique des événements après passage de relais par HF ;
2. **O1** — partager la base d'agrégation des détecteurs ;
3. **O4** — parse unique du RIB ;
4. **O2** — vectoriser `subhour` avant de l'activer ;
5. **O7, O6, O8, O9** — gains de confort, dans l'ordre retenu par le suivi opérationnel du lot 25 ;
6. **O10** — surveillance continue, sans changement de réglage.

O3 est livré au lot 21 et actif par défaut (lecture du cache). O5 est livré au
lot 21, mesuré au lot 23 puis remplacé en cloud par la répartition multi-runners
du lot 24 : la concurrence intra-job reste disponible pour une curation locale
de plusieurs collecteurs.
