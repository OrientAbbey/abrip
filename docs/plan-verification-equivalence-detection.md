# Plan — vérification d’équivalence de la détection sur GitHub

## Objectif et garde-fous

Fournir un contrôle manuel, reproductible et sans publication qui compare la
branche de base à une version candidate sur les mêmes données et le même état
initial. Les sorties comparées sont les Parquet complets d’événements et
d’incidents, pas seulement leurs compteurs.

Ce contrôle vérifie l’équivalence entre deux versions exécutées sur le snapshot
choisi. Il ne reconstitue pas les Parquet historiques des runs `47048512741` et
`47073105780`, qui ne sont pas disponibles.

## Suivi

- [x] Comparateur exact des tables `events` et `incidents` (schéma et multiensemble
  des lignes, doublons inclus), exemples de différences lisibles.
- [x] Workflow manuel avec références Git et jour configurables.
- [x] Figer une révision Hugging Face unique pour les entrées et caches.
- [x] Exécuter les deux versions dans des répertoires séparés, sans étape
  `publish`, `finalize`, notification ni écriture distante.
- [x] Faire échouer le contrôle si le schéma ou une ligne diffère.
- [x] Conserver les journaux et le rapport comme artefacts GitHub, y compris en
  cas d’échec.
- [ ] Exécuter le workflow sur GitHub avec un jour dont la partition curée est
  présente et confirmer son rapport avant d’en faire un contrôle obligatoire.

## Premier lancement GitHub

- `47139388480` : le checkout a échoué car la référence candidate était un hash
  abrégé ; relancé avec le SHA complet.
- `47140860919` : checkout et installation réussis, mais le run n’a pas pu
  comparer les sorties. La détection de base s’est arrêtée car la partition
  `curated/bgp_elements` du jour `2026-12-02` n’était pas présente dans le
  snapshot Hugging Face téléchargé. Aucun résultat métier n’a été produit et
  rien n’a été publié.
- `47141963143` : le snapshot du `2026-11-20` a été téléchargé et la détection
  de base a démarré, mais le processus s’est terminé avec le code `143` avant
  la comparaison. La cause précise du signal n’est pas établie. Correctifs
  prévus avant un nouvel essai : appliquer les garde-fous mémoire du pipeline
  (`POLARS_OOMKILL_THRESHOLD_FRACTION=0.6`, métriques OOC), imposer les
  détecteurs attendus sans `subhour_withdrawal`, et faire échouer le shell dès
  qu’une vérification préalable échoue.
- `47145189241` : snapshot disponible, mais la détection de base a atteint le
  seuil mémoire Polars et s’est arrêtée avant comparaison. Le contrôle chargeait
  inutilement les Parquet historiques d’événements/incidents. Ils sont exclus
  du snapshot du test : seules les sorties générées pour le jour demandé seront
  comparées, sans publier ni altérer les données historiques.
- À faire pour la prochaine tentative : choisir un jour effectivement présent
  dans les données curées, puis relancer avec un SHA candidat complet.

## Utilisation

Lancer **Vérification équivalence détection** depuis Actions. Indiquer le jour,
la branche de base (par défaut `main`) et le commit candidat (par défaut le
commit courant). Le secret `HF_TOKEN` et la variable `HF_DATASET_REPO` doivent
être configurés comme pour le pipeline.

Une différence est un résultat à examiner, pas une autorisation à mettre à jour
automatiquement la référence. Le workflow est volontairement manuel, coûte deux
exécutions de détection, et ne publie jamais les sorties.
