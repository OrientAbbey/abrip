# Plan - amélioration des sources de données

Audit du 2026-12-08 : la plupart des sources externes du projet sont déjà les
sources canoniques. Ce plan ne retient que les points réellement améliorables,
classés par **rapidité d'application** (1 = le plus rapide).

| Ordre | Point | Gain attendu | Effort | Statut |
|---|---|---|---|---|
| 1 | Réessai des téléchargements RIR (`ref_asn`) | évite un référentiel ASN amputé en silence | faible | fait |
| 2 | Couverture IRR (plafond de préfixes) | plus d'objets `route` pour le repli RPKI | faible | fait |
| 3 | Second validateur RPKI | détecte un retard/écart de validation | moyen | à faire |
| 4 | Points d'observation africains | meilleure visibilité locale (cœur de mission) | moyen-lent | à faire |
| 5 | Horodatage RIPE Atlas | verdict de plan de données exact (L1) | élevé | à faire |

## Sources actuelles

| Usage | Source | Qualité |
|---|---|---|
| Allocations ASN | fichiers `delegated` des 5 RIR | autoritative |
| RPKI | export validé Cloudflare (`rpki.cloudflare.com/rpki.json`) | bonne (instantané d'un validateur) |
| Relations AS / AS2Org | CAIDA publicdata | référence |
| PeeringDB | API officielle | bonne |
| Anycast | catalogue bgp.tools/anycatch | bonne |
| MRT | RouteViews, RIPE RIS, PCH (+ broker bgpkit) | canoniques |
| Temps réel | RIS Live | officielle |
| Plan de données | IODA, RIPE Atlas, Cloudflare Radar | voir point 5 |
| IRR | RADB (WHOIS) | meilleure source mesurée |

## Détail des points

### 1. Réessai des téléchargements RIR - fait

Un RIR avait échoué au run du 2026-12-06 (`source RIR indisponible`) sans que le
référentiel final le signale. `_download_avec_reessai` retente 3 fois avec un
délai croissant avant d'abandonner et de journaliser.

### 2. Couverture IRR - fait

Comparaison sur 16 préfixes réels : RADB 35 objets / 12 origines sans erreur,
API RIPE 6 / 5, WHOIS AFRINIC 3 avec 8 échecs. Le client RADB est utilisé (repli
RIPE), les requêtes IPv6 passent par `route6`, et le plafond de préfixes
interrogés est configurable (`enrichment.irr_max_prefixes`, défaut 2 000 au lieu
de 300 codés en dur).

### 3. Second validateur RPKI

Un seul validateur (Cloudflare) fournit les ROA. Croiser avec un second export
public et signaler les divergences détecterait un retard de validation. À faire :
trouver un endpoint public stable, fusionner, journaliser les écarts.

### 4. Points d'observation africains

Ajouter des collecteurs africains (RouteViews/RIS/PCH) améliore la visibilité
locale. La configuration existe déjà ; le travail est de vérifier ce qui est
réellement publié en amont, puis de valider une journée.

### 5. Horodatage RIPE Atlas

`connectivity_ratio` mesure l'état *actuel* des sondes : le verdict compare un
passé (l'événement) à un présent (la mesure). Passer par des mesures horodatées
ou archivées corrigerait la limite L1 documentée. Touche l'enrichissement et
demande une nouvelle validation d'équivalence.

## Journal

| Date | Action | Résultat |
|---|---|---|
| 2026-12-08 | Audit des sources | 5 points retenus, classés par rapidité |
| 2026-12-08 | Point 1 | Réessai RIR implémenté et testé |
| 2026-12-08 | Point 2 | RADB retenu, IPv6 `route6`, plafond configurable et testé |
