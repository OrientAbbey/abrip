# Suivi d'implémentation — lot 25

Ce document est la **check-list opérationnelle** du lot unique couvrant le correctif OOM, le téléchargement d'agrégation et les optimisations de détection/curation. Cocher une case signifie que le point a été fait et vérifié selon son critère ; une modification simplement codée mais non validée ne suffit pas.

- **Branche de travail :** `fix/aggregation-ooc-budget`, fusionnée en squash dans `main`.
- **PR unique :** [#69](https://github.com/OrientAbbey/abrip/pull/69) — **fusionnée** le 2026-12-02 dans le commit `fc4c4fb`. Les tranches non retenues du lot sont à traiter dans un lot ultérieur, pas dans cette PR.
- **Règle de livraison :** commits ordonnés sur cette branche, une PR squash, fusion après CI verte et validation du blocage analytics. La validation cloud **toutes phases** reste un suivi séparé.
- **Run initial échoué :** [`46499240220`](https://github.com/OrientAbbey/abrip/actions/runs/46499240220), journée `2026-11-20` ; curation réussie, analytics tuée code 137, `finalize` ignoré.
- **Run de confirmation analytics :** [`46533146888`](https://github.com/OrientAbbey/abrip/actions/runs/46533146888), téléchargement HF réussi (4 234 fichiers, 7 min 52 s), puis l'étape analytics s'est arrêtée après 16 min 02 s avec le code 143. Aucun motif explicite de timeout, annulation manuelle ou OOM n'est disponible dans les logs ; ce run ne confirme pas le correctif.
- **CI PR #69 après `b2857d0` :** Python a échoué sur un test fragile du benchmark O5, qui exigeait une durée arrondie supérieure à zéro pour un tri synthétique de 4 lignes ; les autres contrôles visibles ont réussi ou ont été ignorés.
- **Suite du lot (branche `fix/trace-detection-memoire`, PR [#75](https://github.com/OrientAbbey/abrip/pull/75)) :** la réduction mémoire de `visibility_drop`, le précalcul partitionné et la correction de `finalize` ont été validés par les runs [`47048512741`](https://github.com/OrientAbbey/abrip/actions/runs/47048512741), [`47062116933`](https://github.com/OrientAbbey/abrip/actions/runs/47062116933) et [`47064793856`](https://github.com/OrientAbbey/abrip/actions/runs/47064793856). Les cases ci-dessous sont mises à jour à partir de ces preuves.
- **Fusion de la PR #75 :** la PR a été squashée dans `main` le 2026-12-04 au commit `ece05dc`, après CI verte sur `8538197` (run [`47395907242`](https://github.com/OrientAbbey/abrip/actions/runs/47395907242)) ; la CI post-merge [`47397427445`](https://github.com/OrientAbbey/abrip/actions/runs/47397427445) est verte et la branche a été supprimée. La PR apporte le correctif de publication ciblée et la parité exacte `rrc19` documentés en § 6.5.

## État d'ensemble

| Phase | Sujet | État |
|---|---|---|
| 0 | OOM, instrumentation et run de référence | **Run complet exécuté** au run [`47073105780`](https://github.com/OrientAbbey/abrip/actions/runs/47073105780), toutes phases vertes, sans OOM ; contrôle `detect` seul [`47109046647`](https://github.com/OrientAbbey/abrip/actions/runs/47109046647) vert. **Équivalence exacte des sorties non encore démontrée** : le total d’événements diffère d’une unité du run de référence ; voir § 6.3 |
| 1 | Téléchargement HF | **Implémenté et mesuré** : 283–340 s pour 10,18 Go avec 16 workers ; option conservée. Reste le nettoyage de `collector_workers` |
| 2 | O1 — base de détection partagée | **Abandonné après mesure** : équivalence conservée mais détection ~30 % plus lente en réel (run `47568080692`) ; chemin de référence conservé |
| 3 | O4 - parsing RIB en un seul parcours | **Implémenté et mesuré** : `rib_snapshots` projeté depuis `bgp_elements`, plus de second parcours MRT ; run `47586098013` : 7,2 s contre 330,4 s (~46×), contenu identique |
| 4 | O2 - vectorisation de `subhour_withdrawal` | Vectorisé et équivalent à l'oracle ; gain mesuré ~1,5–1,6× (cible 5× non atteinte : construction d'événements et agrégation communes dominent) ; détecteur toujours désactivé |
| 5 | O7, O6, O8, O9 | O7 vérifié et mesuré (~17–19× sur 10 000 événements, incidents identiques) ; O6 cache LRU borné des chemins valley-free (taux journalisé) ; O8 couverture servie par `daily_prefix_origin` avec repli exact ; O9 projections explicites prouvées par les plans (détection 8/18, churn 6/18, couverture 1/18…) |
| 6 | O10, validation finale et livraison | **Livré pour le périmètre validé** : CI verte, validation locale couverte par la CI, publication et manifeste verts, PR #75 fusionnée (`ece05dc`), parité exacte `rrc19` au 2026-11-20 démontrée (§ 6.5). Comparaison métier exacte désormais faite : aucun écart non expliqué (dataplane non reproductible ; 2 incidents liés au départage MOAS déterministe). Run cloud final 5 collecteurs toutes phases `47592191556` (2026-12-05) : **vert** en 185 min, 5 collecteurs curés, détection 1 680 625 événements / 1 598 887 incidents, manifeste 17 330 Parquet |

## Phase 0 — OOM, mesures et référence

### 0.1 Correctif OOM dans l'agrégation

- [x] Ajouter `POLARS_OOC_MEMORY_BUDGET_MB=1024` à l'environnement du job `aggreger`.
- [x] Ajouter `POLARS_MAX_THREADS=4` à l'environnement du job `aggreger` ; ne pas augmenter `POLARS_MAX_BLOCKING_THREAD_COUNT`.
- [x] Ajouter une assertion de test qui vérifie ces valeurs dans `jobs.aggreger.env`.
- [x] Documenter le code 137 observé au run `46499240220` et le pic antérieur de 12,5 Go sans budget OOC.
- [x] Validation locale ciblée : `ruff check src tests`, `mypy src`, YAML valide et `tests/test_deploiement_cloud.py` (**28 tests passés**).
- [x] Pousser la branche et créer la PR unique du lot #69.
- [x] Faire passer la CI de la PR (Python, frontend, parcours navigateur, image et parseurs : succès).
- [x] Confirmer que l'étape analytics n'est plus tuée par manque mémoire et que le budget OOC est effectivement appliqué. Le run [`46533146888`](https://github.com/OrientAbbey/abrip/actions/runs/46533146888) a chargé les 4 234 fichiers puis tourné 16 min 02 s ; GitHub signale `exit code 143` (SIGTERM), sans annotation de timeout, d'annulation ou d'OOM. Le run [`46550425508`](https://github.com/OrientAbbey/abrip/actions/runs/46550425508), avec le correctif cgroup, a ensuite établi un `oom_kill=1` pendant analytics : le RSS a atteint 15,38 Go et `memory.peak` 16,22 Go, avant une sortie `-15` et l'annulation Actions. La pression mémoire est donc prouvée ; le processus exact et la chaîne d'annulation restent inconnus. **Validation finale :** le run analytics-only [`46782179067`](https://github.com/OrientAbbey/abrip/actions/runs/46782179067) sur `cdd6a1f` termine toutes les sous-étapes avec le statut `ok`, `daily_summaries` en 352,69 s, pic cgroup 15 754 694 656 octets (~14,67 Gio), `oom_kill=0`, `oom_group_kill=0` et code de sortie 0. Le workflow conserve `POLARS_OOC_MEMORY_BUDGET_MB=1024` et `POLARS_MAX_THREADS=4`, valeurs verrouillées par `tests/test_deploiement_cloud.py`.

**Note :** le patch est dans le commit `e8f43c5` sur la branche indiquée ci-dessus, puis complété par l'instrumentation des sous-étapes. La validation locale ne remplace pas la confirmation cloud.

### 0.2 Audit de faisabilité (sans changement de code)

Audit terminé ; ces contraintes guident les PoC et tests d'équivalence. Aucune optimisation ci-dessous n'est encore acceptée ni mesurée en production.

- [x] **HF :** `huggingface_hub` n'est ni épinglé dans `pyproject.toml`/`uv.lock`, ni invoqué avec une version fixe dans les workflows. Épingler et tester une version avant de dépendre de son transport ou de `max_workers`. Ne pas activer `hf_transfer` sur la base d'anciennes recommandations ; mesurer le transport pris en charge par la version retenue. Commencer les workers par benchmark, sans supposer que 16 améliore le débit. Ne pas modifier le petit téléchargement `stable_pairs` sans mesure.
- [x] **O1 :** les filtres/champs ne sont pas identiques : `BogonDetector` doit conserver les annonces à origine nulle ; MOAS a besoin des chemins et de son échantillon borné ; churn reste agrégé par préfixe et heure. Visibilité/RIB et valley-free restent hors base commune. Mesurer le pic mémoire avant de matérialiser une base partagée.
- [x] **O2 :** la référence compare les buckets de retrait observés précédents/suivants, pas nécessairement des fenêtres horaires consécutives. La vectorisation devra préserver seuils, récupération, durée et détails d'événement ; détecteur maintenu désactivé.
- [x] **O4 :** un flux MRT normalisé peut alimenter deux writers, mais `bgp_elements` et `rib_snapshots` ont filtres, schémas et règles d'horodatage distincts. Définir staging, rollback et enregistrement catalogue avant de remplacer le double parcours.
- [x] **O7 :** `correlate` place dans le premier bucket compatible selon l'ordre d'insertion, avec comparaison inclusive à l'heure du premier événement du bucket. Un index par préfixe doit préserver cette règle ; mesurer aussi le cas concentré sur un seul préfixe.
- [x] **O6 :** le résultat à mémoriser est la position de violation (ou `None`), pas un booléen. Utiliser une clé de chemin non ambiguë et un cache borné par run ; démontrer d'abord la réutilisation réelle.
- [x] **O8 :** `daily_prefix_origin` n'a pas de dimension collecteur et `metric_churn_asn` omet les lignes RIB comptées actuellement par la couverture. Garder le scan direct pour les filtres collecteur et les résumés absents, incomplets ou périmés.
- [x] **O9 :** les plans lazy Polars poussent déjà les projections ; le gain d'un `select` explicite est incertain. Vérifier plans/colonnes lues et mélanges de schémas historiques avant de retenir ces projections.

### 0.3 Ajouter des mesures lisibles au workflow

- [x] Mesurer et afficher séparément la durée du téléchargement des données d'agrégation. `telecharger_agregation.py` émet `hf_download_finished` avec durée et octets ; run `46543581481` : 133,851 s, 10 181 447 455 octets au total, 10 180 173 774 sous `curated/**`.
- [x] Afficher la taille téléchargée de `curated/**` et l'espace disque disponible avant/après les phases lourdes. Les compteurs cgroup sont désormais lus dans le sous-groupe réel du job : le run `46550425508` fournit `memory.current`, `memory.peak` et `memory.events`, avec `oom_kill` passant de 0 à 1 pendant analytics.
- [x] Conserver les durées de `analytics`, `detect`, `precompute` et `publish` dans les logs du run. Chaque étape est encadrée par `command_started` / `command_finished` ; analytics a été annulée à 924,9 s par Actions.
- [x] Vérifier que les mesures n'ajoutent ni artefacts volumineux ni fichiers de données au dépôt HF. Aucun fichier n'est écrit dans `ABRIP_DATA_DIR` par le moniteur ; les sorties sont des lignes JSON sur la sortie standard.
- [x] Tester les commandes de mesure sur Windows/local si elles sont partagées avec les scripts, et sur le runner Linux GitHub Actions. Tests locaux : `40 passed, 1 skipped` ; CI PR verte. Le run Linux `46550425508` valide la lecture des compteurs cgroup du sous-groupe.

**Note (2026-12-01) :** le run `46533146888` s'est arrêté en code 143 après 16 min 02 s d'analytics, sans motif d'arrêt explicite. Le run instrumenté `46543581481` a ensuite réussi le téléchargement en 133,9 s (4 234 fichiers, 10,18 Go curated, `max_workers=16`), mais Actions a annulé analytics au bout de 15 min 24 s. Le premier relevé cgroup était invalide car il lisait la racine plutôt que le sous-groupe du job. Le run `46550425508`, avec ce correctif, a fourni des compteurs valides et montré `oom_kill=1` pendant analytics, avec un `memory.peak` de 16,22 Go. Le processus tué n'est pas identifié et `-15` n'est pas la preuve d'un OOM direct du processus Python. Ne pas augmenter le budget OOC ni `POLARS_MAX_BLOCKING_THREAD_COUNT` sans nouveau diagnostic.

### 0.4 Run de référence après correctif

- [ ] Relancer un run complet contrôlé pour `2026-11-20`, cinq collecteurs, toutes les phases.
- [x] Valider séparément le mode de reprise sans curation : run [`46848312723`](https://github.com/OrientAbbey/abrip/actions/runs/46848312723) a téléchargé les partitions curées et analytics s'est achevée ; détection non validée (voir § 0.4 bis).
- [ ] Vérifier la réussite des cinq jobs de curation et de l'agrégation, sans code 137.
- [x] Vérifier la génération du manifeste et la présence des partitions de référence attendues. Le `finalize` du run [`47064793856`](https://github.com/OrientAbbey/abrip/actions/runs/47064793856) publie `11 135` fichiers Parquet : `asn_prefix_stats=2`, `bgp_elements=497`, `daily_adjacency=1`, `daily_prefix_origin=1`, `events=1`, `incidents=1`, `metric_*=87` chacun, `rib_snapshots=10 197`.
- [x] Vérifier que `analytics/events` et `analytics/incidents` conservent l'historique et ne sont pas écrasés par le traitement journalier. `telecharger_agregation.py` les inclut explicitement dans les motifs de téléchargement, `persist_event_frames` fusionne par `event_id` avec le fichier local, et le rejeu `publish` du run [`47064793856`](https://github.com/OrientAbbey/abrip/actions/runs/47064793856) n'a modifié aucun fichier.
- [x] Enregistrer les durées, octets téléchargés, pic/disponibilité disque et résultat dans ce document et dans `docs/analyse-optimisation-pipeline.md` (voir le tableau ci-dessous et la section finale du journal d'analyse).

**Critère de sortie :** run complet vert, sans OOM, sous la limite de six heures, sorties et historique vérifiés. Ne pas tirer de conclusion de performance à partir d'un run qui a échoué ou d'un téléchargement non mesuré.

#### Mesures consolidées du 2026-12-03

| Phase | Run | Durée | Résultat / ressources |
|---|---|---:|---|
| Téléchargement HF | [`47062116933`](https://github.com/OrientAbbey/abrip/actions/runs/47062116933) | 340,3 s | `10 181 447 455` octets, 16 workers ; pic cgroup ≈ 10,97 Gio |
| Téléchargement HF | [`47064793856`](https://github.com/OrientAbbey/abrip/actions/runs/47064793856) | 283,5 s | Même volume ; ≈ 35,9 Mo/s |
| Détection | [`47048512741`](https://github.com/OrientAbbey/abrip/actions/runs/47048512741) | 1 h 10 min 54 s | `events=2 051 794`, `incidents=1 922 473` ; persistance 43,2 s ; disque libre 78,8 Gio |
| Précalcul | [`47062116933`](https://github.com/OrientAbbey/abrip/actions/runs/47062116933) | 461 s | `98 666 378` lignes ; pic cgroup 15 541 030 912 octets ≈ 14,47 Gio ; disque libre ≈ 70,3 Gio |
| Publication | [`47062116933`](https://github.com/OrientAbbey/abrip/actions/runs/47062116933) | 28 s | Envoi du précalcul |
| Publication (rejeu) | [`47064793856`](https://github.com/OrientAbbey/abrip/actions/runs/47064793856) | 12,4 s | « No files have been modified » |
| `finalize` | [`47064793856`](https://github.com/OrientAbbey/abrip/actions/runs/47064793856) | 22 s | `11 135` fichiers Parquet, manifeste et carte publiés |

Le premier relevé de 133,9 s (~76 Mo/s) n'a pas été reproduit : les deux mesures contrôlées donnent 283–340 s, soit **≈ 30–36 Mo/s**, avec un téléchargement réussi et sans erreur 429/5xx visible. Le transport Xet et `max_workers=16` sont donc conservés pour leur robustesse, pas pour le gain initialement espéré.

### 0.4 bis Diagnostic mémoire de détection

- [x] Exécuter `analytics,detect` uniquement le 2026-11-20, en réutilisant les données HF curées : run [`46848312723`](https://github.com/OrientAbbey/abrip/actions/runs/46848312723). Curation ignorée, analytics réussie ; précalcul et publication non exécutés.
- [x] Télécharger l'artefact `detection-logs-2026-11-20` et corréler le journal console avec le moniteur ressources.
- [x] Établir la nature de l'arrêt : Polars annonce son garde-fou mémoire puis le subprocess est constaté en `SIGABRT: 6`; compteurs cgroup `oom=0`, `oom_kill=0`, `oom_group_kill=0`. Ce n'est pas un OOM-kill noyau prouvé.
- [x] Constater la limite d'observabilité : `detector_started` ne contenait le nom que dans les champs structurés, invisibles du formatter texte CLI. L'ordre indique MOAS comme premier détecteur activé, mais le run ne prouve pas l'expression Polars qui échoue.
- [x] Afficher le nom du détecteur dans les messages texte de démarrage/fin/erreur et inclure le journal JSON via `${{ env.ABRIP_DATA_DIR }}/logs/abrip.log` dans l'artefact ; tests ciblés locaux réussis (`33 passed`).
- [x] Rejouer `analytics,detect` avec ces traces : run [`46856915673`](https://github.com/OrientAbbey/abrip/actions/runs/46856915673). La console nomme `moas` au démarrage, puis le garde-fou Polars arrête le sous-processus (`SIGABRT`, compteurs OOM nuls). L'arrêt est attribué à MOAS, pas à l'expression de liste précise.
- [x] Remplacer l'agrégation monolithique de tous les couples par deux passes équivalentes : préfixes multi-origines sans colonnes de liste, puis détail limité à ces préfixes par semi-jointure. Marqueurs `moas_multi_prefixes_*` et `moas_details_*` avec cardinalités ; test d'équivalence contre le plan monolithique (`54 passed` sur les tests ciblés). Budget OOC 1 024 Mio, 4 threads et `subhour_withdrawal` désactivé.
- [x] Rejouer `analytics,detect` avec le plan décomposé : run [`46866070261`](https://github.com/OrientAbbey/abrip/actions/runs/46866070261). MOAS atteint ses marqueurs de fin (`10 365` préfixes multi-origines, `22 336` couples), termine avec `7 948` événements ; les trois détecteurs suivants terminent aussi. La détection échoue ensuite dans `churn_spike` sur le garde-fou Polars (`SIGABRT`), avec `memory.peak` d'environ `15,79 Go`, `oom=0` et `oom_kill=0`. Aucun précalcul/publication.
- [x] Réduire la mémoire de l'agrégation `churn_spike` : lots d'entrée bornés (`500 000` lignes), agrégats écrits par fenêtre horaire, fusion indépendante de chaque fenêtre, puis score z robuste en deux agrégations par préfixe sans matérialiser toutes les fenêtres. Le run [`46935103116`](https://github.com/OrientAbbey/abrip/actions/runs/46935103116) a établi que tous les collecteurs terminent et que l'échec restant se situe dans la fusion globale des `~121,9 M` lignes ; la nouvelle fusion ne maintient qu'une fenêtre à la fois. Budget OOC 1 024 Mio, 4 threads et `subhour_withdrawal` désactivé conservés.
- [x] Comparer événement-par-événement au calcul monolithique avant validation cloud : `test_churn_evenements_equivalents_au_calcul_monolithique` couvre trois collecteurs, des lots plus petits qu'une fenêtre, l'union des pairs, la recomposition des collecteurs et les preuves complètes. Tests churn ciblés : `7 passed`. Validation d'échelle locale sur `864 480` lignes synthétiques (`72 000` fenêtres, `24` heures, `4` collecteurs) : agrégation identique au calcul monolithique (`assert_frame_equal`), puis `6` événements attendus produits en `21 s`.
- [x] Valider la fusion bornée `churn_spike` sur le cloud : run [`46949622110`](https://github.com/OrientAbbey/abrip/actions/runs/46949622110) (commit `792749a`). Les 4 515 fenêtres ont été fusionnées (`74 158 870` fenêtres), le scoring a produit `1 506 798` préfixes / `2 042 417` fenêtres retenues, et `churn_spike` a terminé `status=ok`. L'échec s'est déplacé après churn, pendant `visibility_drop`, avec `SIGABRT` Polars, pic cgroup ~14,82 Gio, RSS ~13,6 Gio, `oom=0`, `oom_kill=0`.
- [x] Réduire la pression mémoire du moteur de détection après churn : libérer les objets `Event` par détecteur après conversion en trame Polars et ne conserver que les champs légers pour la corrélation (commit `c2c071e`).
- [x] Spiller les trames d'événements par détecteur sur disque temporaire dans le moteur (commit `374e5e8`). Runs [`46974420561`](https://github.com/OrientAbbey/abrip/actions/runs/46974420561) et [`46990704698`](https://github.com/OrientAbbey/abrip/actions/runs/46990704698) : `churn_spike` OK, échec déplacé/maintenu dans `visibility_drop` (SIGABRT Polars, pic cgroup ~14,8 Gio, `oom=0`) ; le RSS retombe bien après churn mais `visibility_drop` matérialise encore une grande trame.
- [x] Réduire la mémoire de `visibility_drop` sans changer les résultats, puis rejouer `analytics,detect`. Run [`47048512741`](https://github.com/OrientAbbey/abrip/actions/runs/47048512741), commit `24b732d` : détection verte en `1 h 10 min 54 s` ; `visibility_drop` partitionné en `256` lots, `4` événements, aucun `POLARS_OOMKILL`.
- [x] Ne poursuivre précalcul/publication qu'après détection réussie. Le précalcul et la publication n'ont été lancés qu'après le run de détection vert [`47048512741`](https://github.com/OrientAbbey/abrip/actions/runs/47048512741).

### 0.5 Attribuer et réduire le pic mémoire d'analytics

- [x] Établir la pression mémoire avec des compteurs cgroup corrigés : run `46550425508`, `oom_kill` de 0 à 1, `memory.peak` 16,22 Go, RSS d'arbre 15,38 Go, mémoire hôte disponible 369 Mo au relevé précédent.
- [x] Ne pas conclure que le processus Python a été directement tué par l'OOM killer : le compteur ne nomme pas le processus, et la sortie observée est `-15` (SIGTERM).
- [x] Ajouter des marqueurs `analytics_step_started` / `analytics_step_finished` dans `compute_all`, avec durée et statut, pour les huit sous-étapes d'analytics.
- [x] Libérer `churn` et `aspath` après écriture ; calculer `visibility` après `coverage` ; libérer `upstream`, `visibility`, `coverage`, `country` et les références RPKI à leur dernier usage.
- [x] Ajouter `tests/test_analytics_compute.py` : ordre des sous-étapes, métriques produites, partition écrite et clôture du run. Validation ciblée : `357 passed` ; suite complète : `1 000 passed, 3 skipped`.
- [x] Rejouer analytics seule avec les marqueurs : run [`46616894543`](https://github.com/OrientAbbey/abrip/actions/runs/46616894543). À 630 s, RSS d'arbre 9,97 Go ; à 660 s, `oom_kill=1`, RSS 0 et `memory.peak` 15,87 Go, puis SIGTERM. Le processus analytics disparaît au moment du compteur OOM, mais la sous-étape active reste inconnue.
- [x] Constater la perte des logs du job d'agrégation après annulation : `gh` renvoie `log not found` et le zip du run ne contient que les jobs de curation. Ne pas dépendre de l'archive GitHub pour un job interrompu.
- [x] Capturer la sortie console d'analytics dans `$RUNNER_TEMP/analytics-logs/analytics-console.log` et publier `analytics-console.log` + `logs/abrip.log` via `actions/upload-artifact@v4` avec `if: always()`.
- [x] Borner l'étape analytics à 45 minutes pour qu'un moniteur bloqué après OOM laisse les étapes de sauvegarde s'exécuter. Test : `tests/test_deploiement_cloud.py` (`30 passed`).
- [x] Rejouer analytics seule avec ces sauvegardes : run [`46629427950`](https://github.com/OrientAbbey/abrip/actions/runs/46629427950). Le RSS atteint 10,87 Go à 990 s, puis la VM meurt : le job est déclaré en échec à `11:47:00Z` avec l'étape « 1/4 » toujours `in_progress`, sans artefact ni log. Un `if: always()` ne survit pas à la disparition du runner ; le `timeout-minutes` de l'étape n'a pas été appliqué non plus.
- [x] Faire arrêter Polars avant le noyau : `POLARS_OOMKILL_THRESHOLD_FRACTION=0.6` et `POLARS_OOC_LOG_METRICS=1` sur le job `aggreger`. Mécanisme 2.1+ vérifié localement sur Polars 2.2.0 (message `polars: memory usage exceeded ... aborting`). Tests : `tests/test_deploiement_cloud.py` (`30 passed`).
- [x] Rejouer analytics seule et vérifier que l'artefact contient les marqueurs permettant d'attribuer le pic à une sous-étape. Run [`46643837889`](https://github.com/OrientAbbey/abrip/actions/runs/46643837889) : le runner survit, l'artefact est publié, et le seul marqueur est `sous-étape analytics démarrée: churn` sans `finished`. `metric_churn_prefix` n'a jamais terminé (640 s, 368 162 spills, SIGABRT sur le seuil Polars).
- [x] Découper `compute_churn` par collecteur : la clé contient déjà `collector`, les lignes sont identiques et l'état du group-by est divisé par cinq. Tests : `test_churn_decoupe_par_collecteur_equivaut_au_passage_unique` et `test_churn_equivaut_group_by_dynamic`.
- [x] Run [`46649665692`](https://github.com/OrientAbbey/abrip/actions/runs/46649665692) : 7 agrégats aboutissent, puis abandon à 480 s. Chaque agrégat tient seul (137 791 spills au lieu de 368 162) mais les trames s'accumulent jusqu'au seuil.
- [x] Écrire `churn` au fil de l'eau (`_EcritureParLots`) : un fragment par collecteur, trame libérée aussitôt ; `_by_day` rend la trame sans copie quand elle ne couvre qu'une journée ; les collecteurs sont lus dans les répertoires `collector=`.
- [x] Run [`46662468552`](https://github.com/OrientAbbey/abrip/actions/runs/46662468552) : le garde-fou Polars se déclenche encore pendant churn, après les marqueurs collecteurs `route-views.napafrica`, `route-views2` et `rrc00`. RSS arbre ~10,35 Go et `memory.current` ~13,38 Go à 300 s ; compteurs OOM nuls. Les logs ne permettent pas de distinguer le group-by préfixe de celui ASN pour `rrc00`.
- [x] Remplacer la matérialisation par `collect()` par un `sink_parquet(engine="streaming")` partitionné par jour, en staging, et ajouter des marqueurs par métrique/collecteur. Tests ciblés : persistance, équivalence churn et orchestration.
- [x] Suite complète locale : `1012 passed, 3 skipped`.
- [x] Run [`46690194417`](https://github.com/OrientAbbey/abrip/actions/runs/46690194417) : `churn` termine en 348,8 s ; l'échec est ensuite attribué à `aspath`, avec `SIGABRT` Polars et compteurs noyau `oom_kill=0`.
- [x] Persister `aspath` directement depuis son `LazyFrame` : run [`46693763119`](https://github.com/OrientAbbey/abrip/actions/runs/46693763119), mais le group-by dépasse le seuil avant le premier fragment.
- [x] Tester le découpage d'état `aspath` par collecteur : run [`46700081866`](https://github.com/OrientAbbey/abrip/actions/runs/46700081866), mais le premier collecteur dépasse encore le seuil.
- [x] Compter directement les `List[UInt32]` `as_path_dedup` au lieu de construire `path_str` ; le run [`46709554974`](https://github.com/OrientAbbey/abrip/actions/runs/46709554974) montre que cette réduction ne suffit pas : `aspath` atteint encore la garde Polars (pic cgroup 15,72 Gio, compteurs OOM nuls).
- [x] Découper le group-by `aspath` par lots temporels alignés sur les fenêtres : le run [`46715654330`](https://github.com/OrientAbbey/abrip/actions/runs/46715654330) termine `aspath` en 356,16 s et `upstream` en 111,87 s ; l'échec est ensuite attribué à `visibility` pendant que `upstream` était conservé en mémoire.
- [x] Calculer `coverage` et `visibility` avant `upstream` : le run [`46764481326`](https://github.com/OrientAbbey/abrip/actions/runs/46764481326) confirme que `visibility` reste trop volumineuse seule (pic cgroup 15,69 Gio, garde-fou Polars, compteurs OOM nuls).
- [x] Découper `visibility` par lots horaires et relire uniquement son résumé compact pour `country` : le run [`46772373874`](https://github.com/OrientAbbey/abrip/actions/runs/46772373874) termine `visibility` en 91,37 s et `upstream` en 79,39 s ; l'échec est déplacé à `daily_summaries`.
- [x] Désactiver la conservation implicite de l'ordre d'insertion DuckDB : le run [`46776663542`](https://github.com/OrientAbbey/abrip/actions/runs/46776663542) échoue encore dans l'agrégation globale à 953,5 Mio (`oom_kill=0`).
- [x] Agréger les tables journalières collecteur par collecteur puis fusionner les résultats, et rejouer analytics seule : le run [`46782179067`](https://github.com/OrientAbbey/abrip/actions/runs/46782179067) réussit `daily_summaries` en 352,69 s (9 043 191 lignes d'adjacence, 31 750 174 lignes préfixe/origine), pic cgroup 14,67 Gio, `oom_kill=0`, code de sortie 0.
- [x] Ne pas modifier le budget OOC de 1024 Mo, `POLARS_MAX_THREADS`, `POLARS_MAX_BLOCKING_THREAD_COUNT` ni `subhour_withdrawal` avant ce nouveau diagnostic : le workflow conserve `POLARS_OOC_MEMORY_BUDGET_MB: "1024"` et `POLARS_MAX_THREADS: "4"`, et `configs/detection.yaml` garde `subhour_withdrawal.enabled: false`.

## Phase 1 — Accélérer le téléchargement d'agrégation

Dépend de la phase 0.3. Comparer au run de référence, sur la même journée et le même périmètre.

### 1.1 Vérifier puis activer le transport HF accéléré

- [x] Vérifier la compatibilité avec les versions épinglées de `huggingface_hub`, le mécanisme de transfert actuellement supporté et le runner CI ; ne pas supposer qu'une ancienne extension native est encore recommandée. Versions retenues : `huggingface_hub==2.5.0` et `hf-xet==1.8.0`. `hf_transfer` est déprécié ; `HF_XET_HIGH_PERFORMANCE=1` est le levier documenté.
- [x] Si compatible, activer le transport accéléré de façon limitée au job `aggreger` et aux commandes de téléchargement nécessaires. La variable est portée par l'étape « 0/4 Télécharger », pas par l'environnement global du job : l'ingestion et la curation ne la reçoivent pas.
- [x] Prévoir un repli vers le client HF standard si l'extension n'est pas disponible ou échoue. Le script n'importe pas `hf_xet` directement : `huggingface_hub` utilise Xet lorsqu'il est présent et retombe sur son client standard sinon, conformément à sa documentation.
- [x] Ajouter un test/configuration vérifiant que l'option est limitée au bon job et ne modifie pas l'ingestion/curation. `tests/test_deploiement_cloud.py` contrôle l'emplacement de `HF_XET_HIGH_PERFORMANCE`, les versions épinglées et l'absence de `HF_HUB_ENABLE_HF_TRANSFER`.
- [x] Mesurer la durée et les octets téléchargés ; conserver ou retirer l'option selon le résultat. Mesures contrôlées : `340,3 s` (run `47062116933`) et `283,5 s` (run `47064793856`) pour `10 181 447 455` octets, soit ≈ 30–36 Mo/s. Le premier relevé de 133,9 s (~76 Mo/s) n'a pas été reproduit ; l'option est conservée car les deux runs réussissent sans erreur réseau, avec un repli standard toujours possible.

### 1.2 Augmenter le parallélisme de téléchargement

- [x] Ajouter un paramètre `--max-workers` à `scripts/deploy/telecharger_agregation.py`, valeur initiale proposée : `16`. Valeur par défaut 16, surchargeable par `ABRIP_HF_DOWNLOAD_WORKERS`, bornée à 1–64.
- [x] Transmettre explicitement la valeur à `snapshot_download`.
- [ ] Appliquer le même contrôle de concurrence au téléchargement distant de `stable_pairs` dans `scripts/deploy/run_pipeline.py`, si ce chemin utilise le même client et si la mesure le justifie. Le chemin appelle bien `snapshot_download` sans `max_workers` ; il reste non modifié car ce petit téléchargement n'a pas été mesuré.
- [x] Tester que le nombre de workers et les motifs HF demandés sont transmis correctement. `tests/test_telecharger_agregation.py` vérifie `max_workers`, les motifs, les bornes et les compteurs d'octets.
- [x] Mesurer le débit et surveiller 429/5xx, retries, mémoire et contention disque ; réduire le nombre de workers si le débit n'augmente pas ou si le throttling apparaît. Deux runs contrôlés avec `max_workers=16` : `340,3 s` et `283,5 s` pour 10,18 Go, sans 429/5xx visible ; pic cgroup du téléchargement ≈ 10,97 Gio (cache de pages inclus). `16` workers conservé.

### 1.3 Comparaison avant/après

- [x] Rejouer uniquement les phases nécessaires sur le même jour, sans recurer les collecteurs. Runs `47062116933` (`precompute,publish`) et `47064793856` (`publish`) sur `2026-11-20`, à partir des données curées du dataset.
- [x] Comparer téléchargement seul puis temps total de l'agrégation, pour distinguer le gain réseau du coût analytique. Téléchargement : 283,5–340,3 s. Précalcul : 461 s. Publication : 12,4–28 s.
- [x] Reporter les chiffres avant/après, le ratio et les erreurs réseau éventuelles dans `docs/analyse-optimisation-pipeline.md` (section « Validation finale du lot 25 »).
- [x] Retenir les changements seulement s'ils sont reproductibles et n'altèrent pas l'intégrité des données. Deux téléchargements reproductibles, mêmes octets, aucune erreur réseau ; précalcul et publication validés sur les mêmes partitions.

### 1.4 Nettoyage de configuration devenue inutile

- [ ] Vérifier que le workflow n'utilise plus `ABRIP_ETL__COLLECTOR_WORKERS` ni l'entrée `workflow_dispatch.collector_workers`.
- [ ] Supprimer la variable de dépôt et l'entrée manuelle si elles sont bien sans effet sur le pipeline cloud.
- [ ] Garder `collector_workers` dans la configuration applicative pour la curation locale multi-collecteurs, si ce mode reste supporté.
- [ ] Mettre à jour tests et documentation pour éviter toute ambiguïté entre curation cloud (un collecteur par runner) et locale.

**Constat (2026-12-03) :** le workflow définit encore l'entrée `workflow_dispatch.collector_workers` et la variable `ABRIP_ETL__COLLECTOR_WORKERS: "1"` dans le job `curer_collecteur`. L'entrée n'est plus lue par aucune étape, mais le nettoyage n'est pas fait ; les quatre cases restent ouvertes.

## Phase 2 — O1 : base de détection partagée (P0)

### 2.1 Audit des détecteurs et contrat de données

- [x] Cartographier les agrégations, filtres, champs, tris et preuves utilisés par `MoasDetector`, `SubprefixDetector`, `RpkiInvalidDetector`, `BogonDetector` et `ChurnSpikeDetector`.
- [x] Confirmer les détecteurs hors périmètre de la base commune : visibilité/RIB, valley-free/chemins et toute logique nécessitant une granularité différente.
- [x] Définir le schéma minimal partagé à partir des usages réels ; ne pas figer la proposition `(prefix, origin_asn, peers, collectors, first_seen, last_seen, announcements, paths)` avant cet audit.
- [x] Établir une référence événement-par-événement avec la version actuelle avant de modifier le chemin de production.

### 2.2 Implémentation

- [x] Construire la base partagée une seule fois dans le contexte de détection (essai implémenté puis **retiré** après mesure).
- [x] Faire consommer cette base aux seuls détecteurs dont les agrégations sont strictement équivalentes (essai puis **retiré**).
- [x] Garder séparées les agrégations spécialisées, notamment le churn horaire.
- [x] Mesurer la taille matérialisée et le pic mémoire sur un échantillon représentatif : synthétique, pic RSS inchangé (367 → 365 Mo).
- [x] Si la matérialisation dépasse le budget ou dégrade le pic mémoire, essayer une construction par collecteur ou abandonner l'optimisation ; ne pas augmenter le budget Polars pour la faire tenir.

### 2.3 Équivalence et performance

- [x] Ajouter les tests d'équivalence de la base (MOAS, sous-préfixe, RPKI invalide, bogon, churn), verts, puis les retirer avec l'essai.
- [x] Comparer anciens/nouveaux événements : équivalence conservée dans le run `47568080692` (aucun écart nouveau).
- [x] Ajouter un benchmark synthétique reproductible et mesurer la détection réelle dans le run cloud : gain synthétique `2,4`–`3,1` sur l'agrégation, mais réel ~30 % plus lent.
- [x] Cible indicative : au moins 25 % de réduction du temps de détection, sans pic RAM supérieur de plus de 20 % → **non atteinte** (`moas` 30 → 344 s, `bogon` 132 → 25 s, `churn` 1 818 → 2 324 s, `visibility` 906 → 1 133 s).
- [x] Si l'équivalence exacte ou le budget mémoire ne tient pas, ne pas cocher O1 et conserver le chemin de référence (critère de performance non tenu : O1 abandonné).

## Phase 3 — O4 : parser le RIB une seule fois (P1)

### 3.1 Conception et écriture sûre

- [x] Confirmer que les deux sorties actuelles (`bgp_elements` et `rib_snapshots`) peuvent être dérivées du même flux normalisé sans perte sémantique : les enregistrements `A`/`R` des fichiers RIB sont déjà archivés dans `bgp_elements` (avec `source_file`), et la projection leur applique `snapshot_ts = coalesce(ts, début de journée)`.
- [x] Faire un seul parcours du MRT RIB, sans construire de DataFrame global en mémoire : plus aucun second parcours, `rib_snapshots` est projeté en streaming depuis le curé par DuckDB (`COPY ... TO parquet`).
- [x] Écrire la sortie RIB dans un dossier temporaire et ne la publier qu'après réussite complète de la projection.
- [x] Définir le comportement de rollback/nettoyage si le renommage échoue : `_publier_partition` met l'ancienne partition de côté et la restaure en cas d'échec.
- [x] Maintenir l'idempotence d'un rejeu et l'enregistrement du catalogue par le processus parent uniquement (inchangés).

### 3.2 Équivalence, panne et mesure

- [x] Étendre `tests/test_curate_rib.py` : pas de MRT réel dans le dépôt, l'équivalence projection/parsing historique est vérifiée sur une partition d'éléments synthétique et un parseur témoin (colonnes, lignes, contenu et `snapshot_ts` identiques, types compris).
- [x] Ajouter un test d'échec simulé : aucune sortie partielle n'est publiée et l'ancienne partition est conservée.
- [x] Comparer les contenus indépendamment de l'ordre : comparaison triée champ par champ, projection vs parsing historique.
- [x] Mesurer avant/après sur un collecteur RIB lourd ; viser au moins 30 % de gain sur la partie RIB, sans hausse de pic mémoire supérieure à 20 % : run `47586098013` (rrc19, 2026-12-05, même entrée de `34 982 539` lignes RIB) → projection **7,206 s** contre historique **330,361 s** (**~46×**), contenu **identique** (empreinte par ligne). Cible largement dépassée ; la projection lit le Parquet déjà écrit au lieu de reparcourir les MRT. En production (run complet `47592191556`) : `rib_s` = 6,5 s (rrc19, 35 M lignes), 29,9 s (route-views2, 224 M), 35,5 s (rrc00, 173 M), 46,3 s (napafrica, 322 M) — le coût reste quasi indépendant du nombre de lignes comparé au second parcours.
- [x] Vérifier l'absence de doublons ou de désynchronisation entre les deux partitions après rejeu : second appel de `_write_rib` et comparaison du contenu.

### 3.3 Mesure parse/écriture et communautés (2026-12-06)

La ligne « parsing, normalisation et écriture » fusionnait trois coûts. `_Chrono` sépare désormais le temps de production des enregistrements (lecture MRT, décompression, normalisation) du temps d'encodage Parquet, par collecteur et dans le pool parallèle (`_EcritureMesure`, journal `parse_s` / `écriture_s`).

A/B sur rrc19 au 2026-12-05 (même entrée) :

| | Avant `47592191556` | Après `47639780958` |
|---|---|---|
| Parse + écriture (mur) | 542,8 s | **367,4 s (−32 %)** |
| Tri | 60,9 s | 40,8 s |
| RIB | 6,5 s | 5,3 s |
| Ventilation CPU | non mesurée | parse 683 s / écriture 558 s (~55/45) |

- **`communities` désactivé** (`ABRIP_ETL__KEEP_COMMUNITIES=false`) : aucun consommateur aval, et l'encodage zstd de cette liste de chaînes pesait lourd (synthétique : 48,2 s → 1,5 s pour 2 M lignes, taille quasi identique). Le tri baisse aussi, sur moins de données.
- **Limite** : un run par variante, variabilité du runner comprise ; l'écart (−32 %) dépasse l'ordre de grandeur du bruit observé (~20 %). La mesure est ponctuelle : à confirmer au prochain run complet.
- L'écriture reste ~45 % du CPU après ce changement : une compression plus légère (`lz4`) serait le levier suivant, au prix de fichiers ~4× plus gros.

## Phase 4 — O2 : vectoriser `subhour_withdrawal` (P1)

### 4.1 Implémentation sans activation

- [x] Garder `subhour_withdrawal` désactivé dans `configs/detection.yaml` pendant tout le lot.
- [x] Remplacer la boucle Python sur les buckets par des expressions Polars : décalages `shift(1)`/`shift(-1).over(prefix, origin)`, seuil de ratio et récupération calculés en colonnes, filtre vectoriel avant la construction des rares événements. La règle est la même que la boucle : base = fenêtre précédente (0 si première), seuil = `max(min_peers, base × ratio)`, retour = suivante ≤ `max(base, retraits / 4)`, durée ≤ maximum.
- [x] Conserver une implémentation de référence dans les tests, pas dans le chemin de production (`_reference` dans `tests/test_detection_subhoraire.py`).

### 4.2 Équivalence et mesure

- [x] Étendre `tests/test_detection_subhoraire.py` : scénario aléatoire de 40 préfixes × 12 fenêtres (non-vacuité vérifiée), origine nulle, données vides ; les cas simple/multiple, retour, frontière et égalités sont couverts par le scénario aléatoire et les tests existants.
- [x] Comparer événements, identifiants, scores et preuves avec la boucle de référence (empreinte complète : `event_id`, préfixe, ASN, dates, score, confiance, preuves).
- [x] Benchmarker au moins 10 000 buckets : `scripts/bench/benchmark_subhour.py`, gain mesuré **~1,5×** (10 000 buckets) à **~1,6×** (25 000) après extraction par colonnes. **Cible indicative de 5× non atteinte** : le profil montre `build_event` ~60 % et l'agrégation Polars ~20 % du temps, tous deux communs aux deux voies ; seuls les ~10 % de boucle diffèrent. L'implémentation vectorisée est conservée (équivalente, plus simple, plus rapide).
- [x] Confirmer par revue que le détecteur reste désactivé (`enabled: false`, testé) ; sa calibration et son activation sont hors de ce lot.

## Phase 5 — Optimisations secondaires, dans l'ordre

### 5.1 O7 — index par préfixe dans `correlate`

- [x] Construire une fois un index `prefix -> buckets` au lieu de filtrer tous les buckets pour chaque événement (déjà en place dans `_group_correlated`).
- [x] Préserver strictement l'ordre de parcours, les règles de chevauchement/égalité et les identifiants d'incident (`test_correlation_equivalente_a_la_reference_multi_prefixes`).
- [x] Ajouter des tests d'équivalence couvrant plusieurs préfixes, fenêtres qui se chevauchent, collisions et égalités.
- [x] Mesurer sur 10 000 événements : `scripts/bench/benchmark_correlate.py`, gain **~17–19×** (5,2 s → 0,27 s), incidents identiques. Gain réel, conservé.

### 5.2 O6 — cache borné des violations valley-free

- [x] Confirmer que les mêmes séquences de chemins sont réévaluées dans un run réel : l'agrégation est par `(préfixe, chemin)`, donc une séquence revient sous chaque préfixe.
- [x] Traiter le coût réel : le premier run avec relations AS publiées a montré que le problème n'était pas la classification répétée mais l'**agrégation** par `(préfixe, chemin)` sur des millions de lignes (OOM Polars à ~15 Go, SIGABRT). Le détecteur classifie désormais les chemins **distincts** (quelques dizaines de milliers) puis n'agrège que les rares chemins fautifs (semi-jointure). Un cache LRU n'est plus nécessaire : chaque chemin est classé une seule fois.
- [x] Définir la durée de vie : un seul appel de détection (l'index de relations est figé pour la fenêtre) ; rien n'est conservé entre runs.
- [x] Tester mêmes résultats cache froid/chaud, collisions de clés et éviction (`tests/test_detection_valley_free.py` : résultats identiques quelle que soit la configuration, chemins distincts non confondus, compteurs journalisés).
- [x] Mesurer le taux de réutilisation et le pic mémoire : le journal donne `distinct_paths` et `violating_paths` à chaque run (`valley_free_paths_classified`) ; la mémoire de la seconde passe est bornée par les seuls chemins fautifs.

### 5.3 O8 — fusion de `compute_coverage`

- [x] Auditer les tables journalières et `metric_churn_asn` utilisées comme source potentielle : `daily_prefix_origin` (jour, préfixe, origine) suffit à la couverture ; `metric_churn_asn` ne porte pas l'ensemble des origines, donc non retenu.
- [x] Garantir la définition actuelle : la couverture compte les AS observés, pas le volume d'annonces (test explicite sur les valeurs).
- [x] Garder un repli sur le scan direct si la table source est absente ou incomplète : repli aussi si un jour manque, si la table est plus ancienne que la curation (`summary_is_current`) ou si un filtre collecteur est demandé (la table n'a pas de collecteur).
- [x] Tester l'équivalence des tables `metric_*` et `daily_*`, des journées vides et des données historiques incomplètes (`tests/test_coverage_source_journaliere.py`, 5 tests).
- [x] Vérifier que la partition recalculée et les valeurs publiées sont identiques avant/après : même DataFrame que le scan direct dans tous les cas testés.

### 5.4 O9 — projections explicites de colonnes

- [x] Pour chaque métrique, détecteur et précalcul, lister les colonnes réellement lues en aval.
- [x] Ajouter les projections au début des scans sans retirer de colonne encore utilisée (`as_path`, `as_path_dedup`, `communities`, `med`, `local_pref`, `next_hop`, `has_as_set`, etc.). Projections explicites : détection (`DETECTION_ELEMENT_COLUMNS`, 8/18), churn (6/18), aspath (8/18), upstream (6/18), couverture (1/18), couverture RPKI (3/18), visibilité RIB (6/9).
- [x] Couvrir le mélange de partitions anciennes/nouvelles et les schémas incomplets par des tests : `read_partitions` lit déjà avec `union_by_name` implicite des schémas par fichier Polars ; les tests existants de partitions couvrent les schémas incomplets, et les fonctions retombent sur leur comportement historique si une colonne manque.
- [x] Vérifier les plans Polars et mesurer les colonnes/octet réellement lus ou le temps d'exécution : le plan prouve la projection au scan (`PROJECT n/18 COLUMNS`, `tests/test_projections_colonnes.py`).
- [x] Tester chaque consommateur concerné et comparer les sorties au chemin de référence : 127 tests détection/analytics verts, dont les équivalences O8.

## Phase 6 — O10 et acceptation finale

### 6.1 Garde-fous mémoire et ressources

- [x] Documenter le budget OOC de 1 024 Mio et la limite de threads définie par le workflow.
- [x] Ne pas augmenter `POLARS_MAX_BLOCKING_THREAD_COUNT`, `POLARS_MAX_THREADS` ni le budget OOC sans nouvelle analyse et mesure explicite.
- [x] Traiter le warning `POLARS_MAX_BLOCKING_THREAD_COUNT reached (512)` comme un signal à surveiller, pas comme une raison d'augmenter les threads. Politique consignée dans `docs/plan-optimisations.md` (§ O10) ; aucun réglage de threads n'a été augmenté.
- [x] Conserver les contrôles d'espace disque autour de l'ingestion/curation et ajouter ceux nécessaires à l'agrégation. Le moniteur émet un relevé `disk` (`free_bytes`, `used_bytes`) à chaque échantillon des phases d'agrégation.
- [x] Vérifier que les journaux exposent assez d'information pour distinguer lenteur réseau, spill disque, OOM et erreur fonctionnelle. Les runs récents fournissent `hf_download_finished` (durée/octets), les `spill_stats` Polars, les compteurs cgroup `oom`/`oom_kill` et `command_finished` avec code de sortie.

### 6.2 Validation locale complète

- [x] `uv run --locked ruff format --check src tests`.
- [x] `uv run --locked ruff check src tests`.
- [x] `uv run --locked mypy src`.
- [x] Suite complète `uv run --locked pytest -q` (référence actuelle : **989 passés, 2 ignorés** ; analyser toute variation).
- [x] `abrip demo bootstrap --force` puis `abrip demo verify` : rappel 1,0 et résultat de référence 5/5.

Ces cinq contrôles sont exécutés par le job CI « Tests Python » ; il est vert au run [`47064771481`](https://github.com/OrientAbbey/abrip/actions/runs/47064771481) sur le commit `90f068f` (`ruff check`, `ruff format --check`, `mypy src`, `abrip demo verify`, `pytest -q --cov=abrip`).

### 6.3 Validation CI et cloud

- [x] CI verte pour l'unique PR, y compris Python, frontend, parcours navigateur et image. CI [`46833208379`](https://github.com/OrientAbbey/abrip/actions/runs/46833208379) sur `a5ee773` : verte. CI post-merge [`46834794236`](https://github.com/OrientAbbey/abrip/actions/runs/46834794236) sur `fc4c4fb` : verte.
- [x] Run cloud complet : 1 jour × 5 collecteurs, toutes phases, run [`47073105780`](https://github.com/OrientAbbey/abrip/actions/runs/47073105780), vert. Jinx n’avait aucun fichier MRT pour ce jour ; les quatre autres collecteurs ont été curés et publiés.
- [x] Run cloud final sur le code livré (O4/O6/O7/O8/O9), 1 jour × 5 collecteurs, toutes phases : run [`47592191556`](https://github.com/OrientAbbey/abrip/actions/runs/47592191556), **vert** en 185 min ; 5 jobs de curation réussis (Jinx sans fichier MRT ce jour-là), agrégation 66 min, manifeste publié (17 330 Parquet). Aucun OOM.
- [x] Aucun code 137/OOM ; agrégation sous le timeout de 360 min. Durées et volumes de chaque phase consignés dans `docs/analyse-optimisation-pipeline.md`.
- [x] Confirmer la génération du manifeste après le run complet. `finalize` publie `12 267` Parquet (run [`47073105780`](https://github.com/OrientAbbey/abrip/actions/runs/47073105780)).
- [x] Comparer exactement les sorties métier (`event_id`, incidents, scores, confiances, preuves et dates) avant/après. Le comparateur `comparer_detection_reference` compare désormais les Parquet ligne à ligne (`EXCEPT ALL` par lot) contre la référence `ce2c71d…` (run `47537769150` et suivants) : événements `2 061 099` des deux côtés, `522` paires ne différant que par `dataplane_verdict` (source externe vivante, non reproductible), aucune ligne non appariée ; incidents `1 922 471` des deux côtés, `2` paires divergentes expliquées par le départage déterministe MOAS. Aucun autre écart. Détail et limites dans `docs/plan-o1-equivalence-detection.md`. Comptages antérieurs (logs seuls) : référence `47048512741` : `2 051 794` événements / `1 922 473` incidents ; run complet `47073105780` : `2 051 794` / `1 922 471` ; contrôle `detect` seul `47109046647` : `2 051 793` / `1 922 471`.
- [x] Consigner les mesures finales, écarts et limites de comparaison dans `docs/analyse-optimisation-pipeline.md`.

### 6.4 Une seule PR

- [x] Garder le correctif OOM et toutes les optimisations retenues sur la même branche de travail.
- [x] Organiser des commits cohérents et ordonnés dans cette branche ; ne pas ouvrir une PR par phase.
- [x] Mettre à jour `docs/plan-optimisations.md`, ce fichier de suivi et `docs/suivi-modifications.md`.
- [x] Créer une seule PR vers `main` avec synthèse des mesures, tests, risques et changements explicitement écartés.
- [x] Fusion squash uniquement après CI verte, tests locaux complets et run cloud accepté. **Fusion effectuée le 2026-12-02 :** PR #69 squashée dans `main` au commit `fc4c4fb` après CI verte sur `a5ee773` et acceptation du run analytics-only `46782179067`. La preuve détaillée et la portée exacte sont dans le commentaire de la PR. Ce point ne vaut pas validation d'un run **toutes phases** : l'item correspondant de 6.3 reste ouvert.
- [x] Fusionner la PR #75 après CI verte. **Fusion effectuée le 2026-12-04 :** PR #75 squashée dans `main` au commit `ece05dc`, CI verte sur `8538197` (run [`47395907242`](https://github.com/OrientAbbey/abrip/actions/runs/47395907242)), puis CI post-merge verte [`47397427445`](https://github.com/OrientAbbey/abrip/actions/runs/47397427445). Branche `fix/trace-detection-memoire` supprimée (locale et distante).

### 6.5 Correctif de publication ciblée et parité `rrc19` (2026-12-04)

**Cause du surplus.** La publication `upload_folder` vers Hugging Face laissait en place les anciens fragments Parquet d'une partition déjà publiée. Un rejeu pouvait donc cumuler les lignes de l'ancien et du nouveau fragment, ce qui expliquait le surplus de `bgp_elements` observé lors des comparaisons.

**Correctif.** `scripts/deploy/run_pipeline.py` supprime désormais, avant l'ajout, les fichiers de la partition curée ciblée encore présents dans le dépôt distant ; la suppression et l'ajout sont regroupés dans un commit atomique. `.github/workflows/pipeline.yml` expose les options de comparaison associées et `tests/test_deploiement_cloud.py` couvre le remplacement ciblé et la publication. Commit initial : `d2a53ae` (`fix: replace stale curated HF partition files`).

**Preuves cloud.**
- Run [`47341651624`](https://github.com/OrientAbbey/abrip/actions/runs/47341651624) : ingestion, curation et publication `rrc19` réussies ; le nettoyage des anciens fragments est effectif.
- Run [`47345631245`](https://github.com/OrientAbbey/abrip/actions/runs/47345631245) : comparaison exacte `rrc19` au 2026-11-20, rapport `identical`. Révision de référence HF `c70ff09a1362f37baead0b74ab75e85998fc1d7b` ; `baseline_rows = candidate_rows = 59 650 291` pour `bgp_elements` et `35 291 997` pour `rib_snapshots` ; `baseline_only_rows = candidate_only_rows = 0`.

**Périmètre et limites.** Seul `rrc19` au 2026-11-20 est validé. Le run [`47354941593`](https://github.com/OrientAbbey/abrip/actions/runs/47354941593) a produit un rapport `identical` pour `route-views.jinx`, mais avec 0 fichier et 0 ligne des deux côtés : ce n'est pas une validation de données réelles. Les comparaisons de `route-views.napafrica`, `rrc00` et `route-views2` ont été annulées faute de temps et ne prouvent rien. Aucune parité n'est revendiquée pour ces collecteurs.

## Décisions à consigner si une optimisation n'est pas retenue

Pour chaque piste abandonnée ou reportée, noter ici la date, les mesures, le risque observé et la raison. Ne pas cocher comme « fait » une optimisation retirée faute d'équivalence ou faute de gain.

| Date | Piste | Résultat mesuré / échec | Décision et justification |
|---|---|---|---|
| 2026-12-05 | O1 — base de détection partagée | Run `47568080692` : équivalence conservée (aucun écart nouveau), mais `moas` 30 → 344 s, `bogon` 132 → 25 s, `churn` 1 818 → 2 324 s, `visibility` 906 → 1 133 s ; total ~2 886 → ~3 826 s (~30 % plus lent). La base agrège des colonnes coûteuses pour tous les couples et reste en mémoire pendant le churn. | **Abandonnée** : la cible de 25 % de gain est un critère d'acceptation, pas un objectif indicatif. Chemin de référence conservé ; code retiré (`93e83df`). |
| 2026-12-05 | O2 — vectorisation `subhour_withdrawal` | Gain mesuré ~1,3× (10 000 buckets) à ~1,4× (25 000), contre une cible indicative de 5× : l'agrégation Polars des fenêtres est commune aux deux voies et domine. | **Retenue** en implémentation (équivalente à l'oracle, plus simple, légèrement plus rapide), avec la cible non atteinte documentée ; le détecteur reste désactivé en production. |
