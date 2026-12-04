# Plan de suivi — optimisations curation, analytics et détection

## Objectif

Réduire la durée et les ressources des trois étapes les plus coûteuses du
pipeline — **curation, analytics, détection** — sans changer les résultats
métier. Les optimisations doivent s’appliquer au chemin commun et bien se
comporter sur les entrées légères comme sur les cas les plus lourds. Aucun
correctif ne doit être conçu uniquement pour un collecteur particulier.

Le travail commence par la **curation**, qui domine le chemin critique mesuré.
Analytics vient ensuite, puis la détection, dont les calculs ont déjà reçu
plusieurs optimisations mémoire et dont la parité complète sur une journée
cloud n’est pas démontrée.

## Garde-fous obligatoires

- Ne pas modifier les événements, incidents, identifiants, scores, confiances,
  dates, détecteurs, preuves, règles métier ni périmètre des collecteurs.
- Conserver `POLARS_OOC_MEMORY_BUDGET_MB=1024`,
  `POLARS_MAX_THREADS=4` et `subhour_withdrawal` désactivé.
- Ne pas publier de données de test ni de résultats tant qu’une détection
  contrôlée n’a pas réussi.
- Toute optimisation doit comparer le contenu détaillé avant/après, y compris
  les doublons et les types de colonnes ; des volumes identiques ne prouvent pas
  l’équivalence.
- Mesurer le **pire cas** et les non-régressions, pas seulement une moyenne.
  Les seuils seront fixés à partir d’un benchmark de référence et consignés
  avant chaque changement.
- Les tests locaux et cloud doivent utiliser des versions et instantanés de
  données identifiés. Si une référence n’est pas disponible, noter cette limite
  et ne pas déclarer la parité complète.

## Mesures initiales

Valeurs de référence issues du run complet du 20 novembre 2026
([`47073105780`](https://github.com/OrientAbbey/abrip/actions/runs/47073105780)).
Elles servent à orienter le profilage, pas à comparer seules les sorties ni à
conclure qu’un collecteur est représentatif de tous les cas.

| Étape / sous-étape | Mesure initiale | Interprétation |
|---|---:|---|
| Curation — `route-views.napafrica` | 7 241 s | Durée la plus élevée observée ; signal de cas lourd à reproduire |
| Curation — `rrc00` | 5 059 s | Second signal de charge élevée |
| Curation — `route-views2` | 3 649 s | Cas intermédiaire |
| Curation — `rrc19` | 779 s | Charge plus légère |
| Curation — `route-views.jinx` | 0 ligne RIB | Entrée vide ; garder ce cas dans la matrice de non-régression |
| Analytics (total) | 1 062,49 s ; 189 731 942 lignes | Proche de la référence précédente |
| Analytics — `churn` | ~366 s | Une des sous-étapes les plus longues |
| Analytics — `aspath` | ~277 s | Une des sous-étapes les plus longues |
| Détection (total) | 2 970,94 s | Étape longue ; `churn_spike` et `visibility_drop` dominent |
| Détection — `churn_spike` | ~1 818 s | Première cible de profilage, sans modifier son calcul métier |
| Détection — `visibility_drop` | ~906 s | Deuxième cible de profilage |
| Pic cgroup global du job | 15 716 610 048 octets | Pic du job entier ; ne pas l’attribuer à une sous-étape sans mesure dédiée |

## Ordre et état du travail

### Phase 0 — Protocole de mesure et jeux de test

- [x] Établir un point de référence documentaire : run complet
  `47073105780`, jour `2026-11-20`, et garde-fous d’exécution consignés dans ce
  plan. Pour chaque nouvelle comparaison, capturer également le commit et le
  snapshot propres au run.
- [ ] Définir une matrice d’entrées qui couvre : petit volume, grand volume,
  grand nombre de fichiers, partitions déséquilibrées, valeurs/nulls rares et
  partitions vides. La sélection se fait par caractéristiques de charge, pas
  par nom de collecteur.
- [ ] Pour chaque scénario, enregistrer durée, lignes, fichiers, octets lus et
  écrits, pic mémoire, disque temporaire et erreurs/reprises.
- [ ] Conserver les Parquet de référence nécessaires à la comparaison avant de
  lancer une optimisation sur un jeu complet.
- [ ] Ajouter un résumé lisible des différences : lignes ajoutées/supprimées,
  clés concernées, différences par colonne et différences de schéma.

**Sortie attendue :** protocole reproductible, entrées identifiées, sorties
référence préservées et rapport de mesure initial.

**Limite actuelle :** les Parquet de référence complets ne sont pas disponibles ;
le premier run fournit des volumes et compteurs, mais pas une référence ligne
par ligne. Sa parité complète reste non démontrée.

### Phase 1 — Curation (priorité P0)

**But :** réduire le coût du chemin commun de curation pour toutes les formes
d’entrée, et pas seulement accélérer le collecteur le plus lent.

- [x] Instrumenter l’inventaire d’entrée, la phase combinée
  parsing/normalisation/écriture, le tri, la génération RIB, l’enregistrement du
  catalogue et le nettoyage du cache dérivé. Les logs incluent durées, fichiers,
  octets et volumes de sortie.
- [ ] Séparer parsing, normalisation et écriture si les nouveaux relevés
  montrent que le bloc combiné est limitant ; ne pas ajouter d’instrumentation
  coûteuse par enregistrement sans preuve.
- [ ] Identifier la sous-phase limitante à partir des mesures de tous les jobs
  de curation ; distinguer CPU, débit d’entrée, accès disque, tri et pression
  mémoire.
- [ ] Reproduire le pire cas mesuré selon la taille/fragmentation/volume, ainsi
  qu’un cas intermédiaire, un petit cas et un cas vide.
- [ ] Choisir une seule transformation générique à la fois : projection de
  colonnes, réduction d’une passe ou d’une matérialisation, meilleure lecture
  en lots, ou écriture plus efficace. Ne pas ajuster un collecteur à la main.
- [ ] Comparer exactement les sorties curées : schéma, types, lignes,
  multiplicité, valeurs, horodatages, attributs et ordre si celui-ci fait partie
  du contrat.
- [ ] Vérifier absence de régression mémoire/disque et de ralentissement
  significatif sur les cas intermédiaire, léger, déséquilibré et vide.
- [ ] Répéter les mesures cloud à configuration constante avant de conclure à
  un gain.

- [x] Tests de non-régression du chemin de curation après instrumentation :
  `tests/test_curate_parallele.py` et `tests/test_curate_rib.py` — 7 réussis.
- [x] Renforcer le test de parité parallèle/séquentiel : comparer le contenu
  détaillé Parquet pour les trois partitions du scénario factice, et non les
  seuls compteurs.
- [ ] Séparer parsing, normalisation et écriture si les nouveaux relevés
  montrent que le bloc combiné est limitant ; ne pas ajouter d’instrumentation
  coûteuse par enregistrement sans preuve.

**Critères de sortie :** parité détaillée prouvée sur la matrice, pire cas
amélioré ou inchangé, aucun scénario dégradé au-delà du seuil préétabli, suite
de tests ciblée et run de contrôle vert.

**Décision après phase :** documenter l’optimisation et ses mesures ; ne passer
à l’analytics qu’après satisfaction de ces critères.

**Limite de profilage actuelle :** `data/raw` local est vide et aucun snapshot
MRT de production n’est disponible dans le workspace. Les données synthétiques
valident l’orchestration et la parité, mais ne représentent pas un pire cas
réel en volume ; aucune durée locale n’est présentée comme référence.

**Premier run (`47173339063`) :** les logs donnaient les volumes, mais pas les
durées par sous-phase, et le job curation ne fixait pas `POLARS_MAX_THREADS=4`.
Il est conservé comme mesure historique non comparable.

**Run de profilage sous configuration contrôlée (2026-12-03, [run `47198223457`](https://github.com/OrientAbbey/abrip/actions/runs/47198223457)) :** succès. Les logs effectifs confirment `POLARS_OOC_MEMORY_BUDGET_MB=1024`, `POLARS_MAX_THREADS=4` et `STAGES=ingest,curate`. Publication ignorée ; dans le job agrégé, analytics, détection, précalcul et publication sont aussi ignorés. Les durées globales ci-dessous sont le temps de l’étape GitHub « Curation » ; les durées de phases viennent des logs de l’application.

| Charge | Fichiers inventoriés | Octets bruts | Éléments | Lignes RIB | Curation |
|---|---:|---:|---:|---:|---:|
| Vide (`route-views.jinx`) | 0 | 0 | 0 | 0 | < 1 s |
| Légère (`rrc19`) | 291 | 472 382 266 | 59 650 291 | 35 291 997 | 18 min 11 s |
| Intermédiaire (`route-views2`) | 108 | 1 099 494 655 | 248 110 920 | 223 131 697 | 1 h 40 min 10 s |
| Lourde (`rrc00`) | 291 | 2 850 045 147 | 321 424 822 | 168 127 862 | 1 h 22 min 21 s |
| Lourde (`route-views.napafrica`) | 108 | 2 006 366 080 | 405 493 519 | 320 884 406 | 2 h 20 min 15 s |

Durées mesurées par sous-phase (secondes) :

| Collecteur | Parsing + normalisation + écriture | Tri | RIB | Catalogue |
|---|---:|---:|---:|---:|
| `rrc19` | 711,879 | 90,333 | 287,756 | 0,037 |
| `route-views2` | 3 648,426 | 346,693 | 2 014,605 | 0,031 |
| `rrc00` | 3 313,470 | 444,666 | 1 182,753 | 0,072 |
| `route-views.napafrica` | 5 072,523 | 852,729 | 2 488,446 | 0,116 |

**Lecture et limites :** parsing/normalisation/écriture est le plus gros bloc
pour trois collecteurs sur quatre ; pour `rrc00`, le RIB est également
substantiel. Les durées des sous-phases s’additionnent presque au temps de
l’étape GitHub ; inventaire et catalogue sont négligeables à cette échelle.
Les deux jobs les plus lourds ont encore émis
`POLARS_MAX_BLOCKING_THREAD_COUNT reached (512)` malgré la configuration
contrôlée : à investiguer avant de conclure sur le parallélisme. Ce run donne
un profil de référence descriptif avec la configuration attendue, mais pas
encore une mesure répétée ni une preuve de gain par rapport à l’historique.
Les sorties de ce run ne sont pas conservées ; le prochain mode de comparaison
utilisera la partition déjà publiée, à une révision HF épinglée. La filiation
entre cette référence publiée et les fichiers MRT réingérés devra être prise
en compte à l’interprétation. Aucune optimisation n’est choisie avant
comparaison et attribution des coûts.

**Validation de l’instrumentation :** suite ciblée curation parallèle/RIB/
déploiement **39 réussis**, Ruff et mypy ciblés réussis. La suite complète
antérieure avait **1 037 réussis, 3 ignorés**.

### Exécution du plan après profilage

- [x] Vérifier les artefacts du run `47198223457` : aucun artefact n’a été
  conservé. Les partitions écrites par la curation étaient éphémères ; la
  comparaison détaillée avant/après n’est donc pas possible avec ce run.
- [x] Vérifier l’environnement réel et les étapes : OOC 1 024 Mo, 4 threads
  Polars, ingestion/curation seules ; aucune publication, analytics ou
  détection.
- [x] Examiner le warning de threads : `docs/plan-optimisations.md` § O10 le
  documente déjà comme symptôme connu du tri out-of-core ; ne pas augmenter
  `POLARS_MAX_BLOCKING_THREAD_COUNT` ni modifier les garde-fous. Son émission
  après le log parsing/écriture et avant la fin des phases est compatible avec
  le tri, sans établir à elle seule l’opération exacte.
- [x] Ajouter un mécanisme opt-in de conservation temporaire des partitions
  curées, distinct de la publication métier : option manuelle désactivée par
  défaut, refus explicite d’analytics/détection/précalcul/publication, manifeste
  par collecteur, artefacts de trois jours. L’option reste désactivée pour la
  comparaison en cours.
- [x] Conserver cette option d’artefact, mais ne pas l’utiliser pour le run de
  comparaison. Le chemin retenu télécharge la référence HF directement sur le
  runner et ne publie qu’un petit rapport JSON ; le téléchargement est limité
  à **5 Gio par collecteur**.
- [x] Ajouter le comparateur sur le runner : validation de la révision et des
  tailles avant curation, SHA-256 si les fichiers physiques correspondent,
  sinon comparaison DuckDB `EXCEPT ALL` exacte en lignes, doublons et nulls.
  DuckDB est borné à **4 Gio RAM, 4 threads et 16 Gio de disque temporaire** ;
  le job de comparaison est limité à 45 minutes.
- [x] Ajouter les garde-fous mémoire/disque : curation surveillée par cgroup,
  référence limitée à 5 Gio, arrêt avant curation si les entrées/référence ne
  concordent pas ou si le disque libre ne couvre pas deux sorties de taille
  référence et 18 Gio de marge (16 Gio de spill et 2 Gio libres). Les runners
  du run précédent avaient 86 Gio libres avant curation ; le contrôle est
  néanmoins recalculé par job.
- [x] Éviter le téléchargement agrégé inutile : le job `aggreger` est ignoré
  lorsque seules ingestion/curation sont demandées.
- [x] Vérifications locales du mode de comparaison : **48 tests réussis**,
  Ruff et mypy ciblés réussis. Les tests couvrent partitions vides, fichiers
  identiques, différences sémantiques avec nulls/doublons, limite de 5 Gio,
  manifeste épinglé et garde-fous du workflow.
- [ ] Incident du run `47236507849` : la curation et ses précontrôles ont
  réussi pour quatre collecteurs, mais les comparaisons ont atteint le plafond
  temporaire DuckDB de 2 Gio ; `route-views.jinx`, sans référence publiée pour
  cette partition, a échoué pendant l’évaluation paresseuse de l’itérateur HF.
  Les deux causes sont corrigées localement : plafond temporaire relevé à
  16 Gio avec précontrôle ajusté, et itérateur consommé dans la portée qui
  traite les entrées HF absentes. Refaire une comparaison contrôlée avant de
  considérer la parité démontrée.
- [ ] Exécuter le run contrôlé de bout en bout sur les cinq catégories
  (vide, léger, intermédiaire, lourds), sans publication, puis vérifier
  l’artefact de rapport et les mesures mémoire/disque. Le workflow et les tests
  locaux sont prêts ; le run cloud n’a pas encore été déclenché.
- [ ] Décomposer le bloc parsing/normalisation/écriture avec une mesure bornée
  (sans chronométrage par enregistrement), puis choisir la seule sous-phase à
  optimiser sur la base des mesures.
- [ ] Pour chaque changement candidat, comparer exactement les Parquet de
  référence et de test (schéma, types, multiplicité et valeurs), et mesurer
  mémoire, disque temporaire et durée sur la matrice complète. Ne passer à
  analytics qu’après ces critères.

### Phase 2 — Analytics (priorité P1)

**But :** réduire les quelque 1 062 s mesurées sans modifier les séries
temporelles ni les valeurs calculées.

- [x] Vérifier les marqueurs de durée/statut par sous-étape déjà présents dans
  `src/abrip/analytics/metrics.py` : churn, aspath, coverage, visibility,
  upstream, country, rpki_coverage et daily_summaries.
- [ ] Compléter les relevés par calcul avec mémoire, fichiers temporaires et
  lignes intermédiaires lors des prochains runs.
- [ ] Profiler en premier `churn` et `aspath`, puis revoir le classement selon
  les mesures actualisées, plutôt que supposer que le classement reste stable.
- [ ] Vérifier les scans répétés, colonnes lues, tris, conversions de types,
  fenêtres temporelles et matérialisations. N’optimiser que le coût démontré.
- [ ] Tester les changements sur plusieurs fenêtres, jours, tailles et
  partitions déséquilibrées.
- [ ] Comparer toutes les sorties analytiques par clé et valeur exacte, y
  compris les cas limites, les nulls et les fenêtres sans données.
- [ ] Répéter les benchmarks à configuration identique et attribuer chaque gain
  à une sous-étape mesurée.

**Critères de sortie :** comparaison détaillée identique, absence de
régression sur les pires cas, durée et ressources mesurées, tests et contrôle
cloud réussis.

### Phase 3 — Détection (priorité P2)

**But :** améliorer le temps et la mémoire sans changer les événements,
incidents ni leur corrélation.

- [x] Vérifier les marqueurs de durée déjà présents dans
  `src/abrip/anomaly/engine.py` pour le contexte, chaque détecteur,
  l’enrichissement, la corrélation et la persistance.
- [ ] Corréler les marqueurs aux relevés mémoire pour attribuer le pic à la
  sous-phase responsable.
- [ ] Reprofiler `churn_spike` et `visibility_drop` après les changements
  existants ; établir le vrai pic de chaque sous-phase plutôt que réutiliser le
  pic cgroup du job entier.
- [ ] Respecter les garde-fous mémoire (budget OOC 1 024 Mo, 4 threads) et
  conserver `subhour_withdrawal` désactivé.
- [ ] Pour chaque modification, utiliser des tests d’équivalence exacts sur
  références déterministes : événements, `event_id`, incidents, `incident_id`,
  scores, confiances, dates, preuves et ordre contractuel.
- [ ] Pour un contrôle complet, préserver une référence de sortie avant
  exécution. Ne pas comparer en exécutant une version de base qui dépasse les
  limites du runner : un OOM de la référence n’est ni une preuve de différence
  métier, ni un résultat de parité.
- [ ] Ne jamais publier sur la base d’un run de comparaison ni d’une détection
  échouée.

**Critères de sortie :** toutes les comparaisons détaillées réussissent ; aucun
OOM ; mêmes paramètres métier ; mesures par détecteur consignées ; détection
contrôlée réussie avant toute publication.

## Fiche de suivi par changement

Copier ce bloc pour chaque expérimentation :

```text
ID / titre :
Phase : curation | analytics | détection
Hypothèse (coût mesuré visé) :
Fichiers et commit :
Instantané / scénario / taille des entrées :
Configuration (threads, budget mémoire, options métier) :
Mesure avant : durée / mémoire / disque / lignes / fichiers
Changement d’exécution seulement :
Mesure après : durée / mémoire / disque / lignes / fichiers
Parité détaillée : résultat, méthode, artefact/rapport
Cas léger / médian / pire cas / vide : résultats
Tests exécutés :
Décision : garder | corriger | abandonner
Lien du run / artefact :
Notes et limites :
```

## Journal des exécutions

| Date | Phase | Commit | Jeu / scénario | Résultat métier | Durée avant → après | Pic mémoire / disque | Run / artefact | Décision |
|---|---|---|---|---|---:|---:|---|---|
| 2026-12-03 | Référence initiale | `47073105780` (run) | 1 jour, cinq collecteurs configurés ; Jinx sans MRT | Compteurs seulement ; parité détaillée non démontrée | Voir tableau initial | Pic cgroup global : 15 716 610 048 o | [run complet](https://github.com/OrientAbbey/abrip/actions/runs/47073105780) | Profilage ciblé à effectuer |

## Résumé des décisions

- **Point de départ : curation**, avec instrumentation générale du chemin
  commun et une matrice de cas de charge incluant le pire cas.
- Analytics ensuite, en suivant le classement mesuré des sous-étapes.
- Détection en troisième, avec priorité à la preuve de parité et aux mesures
  isolées ; aucune conclusion fondée sur les seuls compteurs.
- Aucun changement n’est validé sur le seul fait qu’il accélère le scénario le
  plus lourd : les cas légers, intermédiaires, vides et déséquilibrés doivent
  rester corrects et ne pas régresser.
