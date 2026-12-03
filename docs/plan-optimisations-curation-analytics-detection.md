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

**Premier run de profilage (2026-12-03, [run `47173339063`](https://github.com/OrientAbbey/abrip/actions/runs/47173339063)) :** succès pour
ingestion et curation ; publication des partitions, analytics, détection et
précalcul ignorés. Volumes et durées globales `etl.curate` visibles dans les
logs :

| Charge | Fichiers MRT updates + RIB | Éléments | Lignes RIB | Durée `etl.curate` |
|---|---:|---:|---:|---:|
| Vide (`route-views.jinx`) | 0 | 0 | 0 | 0 s |
| Légère (`rrc19`) | 291 + 3 | 59 650 291 | 35 291 997 | 951,25 s |
| Intermédiaire (`route-views2`) | 108 + RIB | 248 110 920 | 223 131 697 | 3 745,47 s |
| Lourde (`rrc00`) | 288 + 3 | 321 424 822 | 168 127 862 | 6 801,90 s |
| Lourde (`route-views.napafrica`) | 96 + 12 | 405 493 519 | 320 884 406 | 7 484,83 s |

Les messages de fin de parsing/normalisation/écriture situent cette phase à
environ 4 670 s pour `rrc00`, 4 511 s pour `route-views.napafrica`,
2 262 s pour `route-views2` et 622 s pour `rrc19`. Le formatter console texte
masqueait les champs ajoutés uniquement via `extra` : les durées de tri, RIB,
catalogue, inventaire et nettoyage ne sont donc pas récupérables pour ce run.
Le code a été ajusté pour inclure les mesures dans les messages lisibles et
garder les champs structurés.

**Limites et décision :** le job de curation du workflow n’avait pas
`POLARS_MAX_THREADS=4` dans son environnement (contrairement au job agrégé).
Le budget OOC était bien à 1 024 Mo. Les durées de ce run sont des mesures
descriptives, mais ne constituent pas une référence comparable sous les
garde-fous ; aucun gain ni régression ne peut être conclu. Les logs `rrc00` et
`route-views.napafrica` signalent aussi
`POLARS_MAX_BLOCKING_THREAD_COUNT reached (512)` ; à investiguer sans changer
les règles métier. Le workflow de curation fixe maintenant `POLARS_MAX_THREADS=4`.
Relancer le profil avant de choisir une optimisation.

**Validation locale de l’instrumentation précédente :** suite complète
**1 037 réussis, 3 ignorés**, Ruff et mypy ciblés réussis ; tests de curation
parallèle/RIB/déploiement **39 réussis**. Après rendre les durées visibles dans
les logs console, relancer les tests ciblés avant le prochain profil.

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
