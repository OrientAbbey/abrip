# Plan d'optimisation de l'étape `detection` — lot 25

Ce fichier suit la remédiation mémoire de la détection sur la journée
`2026-11-20`. Il sert de checklist commune : chaque lot doit être coché avec
sa preuve de validation avant de lancer un nouveau run cloud.

## Contraintes non négociables

- [ ] Aucun changement des événements produit : mêmes `event_id`, détecteurs,
      préfixes, AS, scores, confiances, dates, collecteurs, preuves et
      explications.
- [ ] Aucun changement des incidents produit : mêmes `incident_id`, contenu,
      ordre et références d'événements.
- [ ] Toute optimisation est comparée à l'implémentation de référence, pas
      seulement mesurée en durée ou en mémoire.
- [ ] La validation cloud se fait d'abord en mémoire, puis avec le chemin
      métier complet ; pas de précalcul/publication avant détection verte.
- [ ] `POLARS_OOC_MEMORY_BUDGET_MB=1024`, `POLARS_MAX_THREADS=4` et
      `subhour_withdrawal` désactivé restent les réglages de référence.

## P0 — Bloquants mémoire et correction du diagnostic

### P0.1 — Rendre le spill disque actif aussi avec le dataplane

- [x] Écrire chaque trame de détecteur sur disque, même quand
      `enrichment.dataplane_enabled` est vrai.
- [x] Ne plus conserver la liste complète des objets `Event` en mémoire.
- [x] Garder uniquement les candidats d'enrichissement dataplane bornés par
      `dataplane_max_events`, avec la même priorité de gravité et le même ordre
      d'origine que `enrich_events`.
- [x] Écrire les événements enrichis dans une trame de superposition (overlay)
      qui remplace les versions non enrichies lors de la persistance.
- [x] Corréler à partir des champs légers (`_CorrelationEvent`), pas des objets
      `Event` complets.
- [x] Test d'équivalence : sélection identique à `enrich_events`, overlay
      prioritaire vérifié par le test de persistance.

### P0.2 — `visibility_drop` sans matérialisation complète

- [x] Supprimer le `to_dicts()` sur toute la trame `(snapshot_ts, prefix)`.
- [x] Calculer la baseline médiane et le filtre de candidats en Polars lazy.
- [x] Ne collecter que les lignes candidates.
- [x] Récupérer les collecteurs uniquement pour les clés candidates, par
      jointure semi, sans `is_in` géant.
- [x] Restaurer les accents UTF-8 des commentaires et de `explanation`.
- [x] Test d'équivalence : événements identiques à l'ancienne implémentation
      avec plusieurs collecteurs, des trous d'instantanés et des ratios nuls.
- [x] Constat du run `47017809255` : le seul calcul lazy ne suffit pas, le
      `group_by (snapshot_ts, prefix)` atteint encore le seuil d'abandon mémoire
      de Polars. Partitionner le calcul par préfixe.
- [x] Écrire une projection compacte de la RIB sur disque avant les agrégats.
- [x] Répartir les préfixes en lots avec DuckDB (`PARTITION_BY`), chaque préfixe
      restant entièrement dans un seul lot : médiane, mode et comptes identiques
      au calcul global.
- [x] Matérialiser une seule fois l'ensemble des collecteurs actifs au lieu de
      relancer l'agrégation sur tout le flux d'éléments.
- [x] Test d'équivalence sur 160 préfixes, 8 instantanés, 3 collecteurs et un
      trou de collecteur (plusieurs lots effectifs).

### P0.3 — Corrélation indexée par préfixe

- [x] Remplacer le parcours de tous les `buckets` pour chaque événement par un
      index par préfixe.
- [x] Conserver exactement l'algorithme de fenêtre : premier bucket du même
      préfixe dont le premier événement est à moins de `incident_window_minutes`.
- [x] Conserver l'ordre d'insertion des buckets et l'ordre de sortie actuel.
- [x] Test d'équivalence : incidents identiques à l'implémentation de référence
      sur des événements multi-préfixes, multi-fenêtres et avec des trous.

## P1 — Réduction des pics de persistance

### P1.1 — Persistance des événements en flux

- [x] Remplacer `read_parquet` + `concat` + `unique` + `sort` en mémoire par
      un scan paresseux et `sink_parquet` streaming.
- [x] Gérer la priorité : nouveaux événements > overlay enrichi > existant.
- [x] Écrire de façon atomique et ne supprimer l'ancien fichier qu'après succès.
- [x] Test : fusion existant + nouveaux + overlay, déduplication et tri
      identiques au comportement actuel.

### P1.2 — Persistance des incidents en flux

- [x] Ajouter un itérateur d'incidents pour ne pas construire 2 M d'objets
      `Incident` d'un coup.
- [x] Écrire les incidents par lots avec `ParquetBatchWriter`.
- [x] Conserver le même contenu, les mêmes listes `event_ids` et le même ordre.
- [x] Test : contenu, schéma et remplacement de l'ancienne partition vérifiés.

### P1.3 — Conversion des événements par lots

- [x] Ajouter une écriture de trames d'événements par lots de lignes.
- [x] Éviter la liste de plusieurs millions de dictionnaires Python.
- [x] Garder `events_to_frame()` pour les usages de petite taille et les tests.
- [x] Test : contenu et schéma identiques à `events_to_frame()`.

### P1.4 — `bogon` sans colonne liste globale

- [x] Retirer `collectors=pl.col("collector").unique()` de l'agrégation
      complète.
- [x] Ne récupérer les collecteurs que pour les préfixes/origines retenus.
- [x] Test : événements `bogon` identiques à l'implémentation actuelle.

## P2 — Robustesse et reprises

### P2.1 — Cache `stable_pairs` et couverture pour les runs `detect` seuls

- [x] Vérifier explicitement la présence du cache `stable_pairs` téléchargé.
- [x] Télécharger aussi `analytics/metric_coverage/**` pour qu'un run
      `stages=detect` garde le plafonnement de confiance L2.
- [x] Documenter que `stages=detect` n'est équivalent que si la couverture du
      jour est disponible.

> Note : le téléchargement d'agrégation inclut désormais
> `analytics/metric_coverage/**` (partitions `date=…/part-*.parquet`). Le cache
> `stable_pairs` reste téléchargé par `etape_detect`, qui avertit explicitement
> s'il est absent.

### P2.2 — Nettoyage des trames temporaires

- [x] Nettoyer les répertoires de trames après succès.
- [x] Prévoir un nettoyage de secours pour les arrêts normaux.
- [x] Vérifier l'espace disque disponible dans les logs.

### P2.3 — Encodage et non-régression des textes

- [x] Corriger les accents corrompus dans `detectors.py`.
- [x] Ajouter un test qui refuse les `?` de remplacement dans les explications
      métier générées.

## Validation finale

- [x] Ruff format/check sur les fichiers modifiés.
- [x] mypy sur les fichiers modifiés.
- [x] Tests ciblés détection/équivalence/persistance.
- [x] Suite complète verte (CI Linux, run `47017787550`).
- [x] Commit `2b6c572` et push sur `fix/trace-detection-memoire`.
- [x] Run cloud `analytics,detect` sur `2026-11-20`, suivi jusqu'à conclusion :
      run `47048512741`, commit `24b732d`, job vert en `1h10m54s`.
- [x] Analyse des artefacts du run vert :
      - `visibility_drop` : `256` lots, `1 572 952` préfixes estimés,
        `1 951 330` instantanés estimés, `879 s`, `4` événements.
      - pic RSS du processus : `7,77 Gio` ; pic cgroup : `14,66 Gio` ;
        aucun abandon `POLARS_OOMKILL`.
      - disque libre minimal pendant la détection : `61,56 Gio`.
      - `churn_spike` : `2 042 417` événements en `1 793 s`.
      - enrichissement dataplane : `10,2 s`, `500` événements enrichis,
        `2 051 294` laissés sans verdict par le plafond.
      - corrélation : `8,4 s`.
      - persistance : `43,2 s`, `2 061 099` lignes d'événements et
        `1 922 473` incidents ; aucun `SIGABRT`, `ERROR` ni `OOM`.
      - `1 000` avertissements IODA (`404`/`503`) : API externe indisponible
        pour certains ASN, sans incidence sur la détection ni la persistance.
- [x] Run cloud `precompute,publish` sur `2026-11-20` :
      run `47062116933` vert, précalcul en `461 s` (`98 666 378` lignes),
      publication en `28 s`.
- [x] Run `47064793856` de republication et finalisation vert :
      publication en `5m05s`, `finalize` en `22 s`, manifeste et carte générés.
- [x] Vérifier les événements/incidents publiés et le manifeste final.
- [ ] Vérification CI/PR et fusion.

> Le run `47060156995` (`precompute,publish`) a confirmé un second pic
> indépendant : DuckDB a atteint sa limite interne de `1 Gio` pendant le
> `GROUP BY` du précalcul (`947,8/953,6 Mio`). La publication a été
> correctement ignorée. Le précalcul est maintenant partitionné par hash de
> préfixe, puis fusionné atomiquement.

## Constat non bloquant à instruire séparément

- [ ] La colonne `snapshot_ts` de `rib_snapshots` pour `2026-11-20` porte
      environ `1,95 M` valeurs distinctes, proche du nombre de lignes RIB et
      non du nombre de fichiers d'instantanés attendus. Le partitionnement
      reste **exact** (chaque préfixe dans un seul lot), mais le détecteur
      raisonne peut-être sur des horodatages par enregistrement plutôt que par
      photographie. À vérifier après la publication, sans changer la sémantique
      du détecteur dans ce lot.

## Journal

- [x] Plan créé.
- [x] Run cloud `47005622393` annulé avant la nouvelle série de correctifs.
- [x] P0/P1/P2 implémentés localement : dataplane sur disque, `visibility_drop`
      lazy, corrélation indexée, persistance streamée, `bogon` ciblé, accents.
- [x] Ruff, mypy et 112 tests ciblés verts.
- [x] CI complète verte : 1038 tests, lint, types, frontend et parcours navigateur
      (run `47017787550`).
- [x] Commit `2b6c572` poussé sur `fix/trace-detection-memoire`.
- [x] Run `47017809255` : échec `SIGABRT` Polars dans `visibility_drop` malgré le
      calcul lazy, pic cgroup ~`16 Gio`. Diagnostic : le `group_by
      (snapshot_ts, prefix)` matérialise encore trop de groupes d'un coup.
- [x] Correctif de partitionnement par préfixe (DuckDB + Polars par lot),
      projection compacte et collecteurs actifs matérialisés une seule fois.
- [x] Ruff, mypy et 33 tests ciblés verts ; CI du commit `24b732d` verte
      (run `47048467209`).
- [x] Commit `24b732d` poussé sur `fix/trace-detection-memoire`.
- [x] Run `47048512741` (`analytics,detect`, `2026-11-20`) vert en `1h10m54s`.
- [x] Run `47060156995` arrêté au précalcul avant publication : DuckDB OOM
      interne à `947,8/953,6 Mio`, sans publication partielle.
- [x] Précalcul partitionné par hash de préfixe (`128` lots), avec test
      d'équivalence forcé sur `2` lots.
- [x] Run `47062116933` (`precompute,publish`) après le correctif : vert.
- [x] Correctif `finalize` (`90f068f`) : le manifeste est généré après une
      publication réussie.
- [x] Run `47064793856` (`publish`) : publication et `finalize` verts.
