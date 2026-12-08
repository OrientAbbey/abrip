# Plan - amélioration des sources de données

Audit du 2026-12-08 : la plupart des sources externes du projet sont déjà les
sources canoniques. Ce plan ne retient que les points réellement améliorables,
classés par **rapidité d'application** (1 = le plus rapide).

| Ordre | Point | Gain attendu | Effort | Statut |
|---|---|---|---|---|
| 1 | Réessai des téléchargements RIR (`ref_asn`) | évite un référentiel ASN amputé en silence | faible | fait |
| 2 | Couverture IRR (plafond de préfixes) | plus d'objets `route` pour le repli RPKI | faible | fait |
| 3 | Second validateur RPKI | détecte un retard/écart de validation | moyen | fait |
| 4 | Points d'observation africains | meilleure visibilité locale (cœur de mission) | moyen-lent | fait (validation) |
| 5 | Horodatage RIPE Atlas | verdict de plan de données exact (L1) | élevé | fait (retrait d'Atlas) |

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
| Plan de données | IODA, Cloudflare Radar | fenêtrés sur l'événement |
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

### 3. Second validateur RPKI - fait

Un seul validateur (Cloudflare) fournissait les ROA. Le second export retenu est
celui d'**rpki-client** (`console.rpki-client.org/vrps.json`, public, ~104 Mo,
1,04 M de VRP, format `asn/prefix/maxLength/ta`). `sync_rpki` télécharge ce
fichier en best-effort et journalise `comparer_roas` : objets communs, présents
d'un seul côté, et quelques exemples. Aucun écart ne bloque la synchronisation
et la table publiée (`ref_roa`) reste celle du validateur principal ; un écart
supérieur à 10 % des objets communs déclenche un avertissement.

### 4. Points d'observation africains - fait (validation)

Disponibilité vérifiée sur `archive.routeviews.org` (updates et RIB au
2026-12-05) puis curation réelle validée collecteur par collecteur (run
`48143849578`) :

- `route-views.kixp` (Nairobi, activé), `route-views.mwix` (Malawi, 53 s),
  `ixpn.los` (Lagos, 10 min), `decix.jhb` (Johannesburg, 9 min), 13 min pour
  KIXP ;
- `route-views.gixa` reste désactivé : aucun fichier publié au 2026-12-05.

La configuration est poussée : le prochain run complet du pipeline les curera et
les publiera dans le dataset avec les autres collecteurs.

### 5. Horodatage RIPE Atlas - fait (retrait)

`connectivity_ratio` mesurait l'état *actuel* des sondes : le verdict comparait
un passé (l'événement) à un présent (la mesure), et pouvait donc confirmer ou
contredire à tort. Aucune source historique fiable et gratuite n'étant
disponible, RIPE Atlas a été **retiré** : le verdict repose sur IODA (fenêtré sur
l'événement) et, si une clé est fournie, Cloudflare Radar (fenêtré aussi).
`RipeAtlasClient`, `ripe_atlas_base_url` et `atlas_connected_floor` sont
supprimés ; les tests de plan de données sont adaptés.

## Journal

| Date | Action | Résultat |
|---|---|---|
| 2026-12-08 | Audit des sources | 5 points retenus, classés par rapidité |
| 2026-12-08 | Point 1 | Réessai RIR implémenté et testé |
| 2026-12-08 | Point 2 | RADB retenu, IPv6 `route6`, plafond configurable et testé |
| 2026-12-08 | Point 3 | Croisement Cloudflare / rpki-client journalisé, jamais bloquant, testé. Mesure CI : 1 044 386 objets communs, 41 seulement Cloudflare, 1 seulement rpki-client (0,004 %) |
| 2026-12-08 | Point 4 | IXPN Lagos, MWIX, DE-CIX JHB ajoutés et KIXP activé (GIXA sans données) ; curation réelle validée sur les 4 collecteurs |
| 2026-12-08 | Point 5 | RIPE Atlas retiré : état actuel incompatible avec la fenêtre de l'événement ; IODA (et Radar si clé) restent seuls décideurs, client et réglages supprimés |
