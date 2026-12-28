# homeOS — Vigie

*Vigie* (anciennement *threat_detection*) veille sur le logement : elle repère ce qui
s'écarte des habitudes, applique des règles de menace et de rappel, gère le mode Absent
et répond dans le chat.

**Détection d'évènements anormaux dans un logement, à partir de capteurs binaires**
(ouvert/fermé, actif/inactif, détecté/non détecté). Le module apprend les habitudes de
chaque porte et de chaque fenêtre, et signale ce qui s'en écarte : une porte ouverte à 3 h
du matin, une fenêtre encore ouverte à 22 h 30 par 4 °C.

Module de l'écosystème homeOS, utilisable seul. **Tout fonctionne en local** ; les
services externes (météo, Telegram, modèles de langage hébergés) sont optionnels.

C'est aussi un projet **pédagogique** : une intégration ML complète, menée avec les outils
du métier (MLflow, Prefect, ONNX, CI/CD), dimensionnée pour un Raspberry Pi et un
ordinateur portable.

- [Présentation](#présentation)
- [Détails techniques et choix d'implémentation](#détails-techniques-et-choix-dimplémentation)
- [Installation et paramétrage](#installation-et-paramétrage)
- [Documentation](#documentation)

---

## Présentation

### Ce que fait le module

Pour chaque capteur, à chaque ouverture puis toutes les cinq minutes tant que c'est
ouvert, trois couches de décision s'appliquent, par priorité décroissante :

1. **Modes override.** En mode « Absent », toute ouverture alerte immédiatement.
2. **Règles.** Des conditions combinées par ET, OU, NON, sur les capteurs, les mesures
   (température du réfrigérateur…), la météo et l'heure : « à 21 h, si les fenêtres de la
   chambre sont toutes fermées », « réfrigérateur au-dessus de 8 °C depuis 30 min », « la
   sauvegarde n'a rien envoyé depuis 26 h ».
   Chaque règle est une **menace** (relancée jusqu'à ce qu'on réponde « vu ») ou un
   **rappel** (un seul message).
3. **Modèle.** Un ensemble de modèles produit un score d'anomalie entre 0 et 1, seuillé
   pour ne pas dépasser un budget d'alertes par jour (3 par défaut).

Les alertes arrivent dans un canal de chat (Synology Chat, Telegram). À une alerte du
modèle, on répond « normal » ou « anormal » : chaque réponse est un **label** qui sert à
réentraîner les modèles. Une alerte sans réponse ne vaut rien ; elle attend dans la file de
classification. À une alerte de règle ou de mode, on répond « vu ».

### Les interfaces

| Interface | Usage |
|---|---|
| **Page web** | Ajouter des sources et des capteurs, suivre l'état du logement, classer les situations, gérer règles et modes, suivre les modèles et le MLOps |
| **Application Android** | État des capteurs, mode Absent, et classification par balayage : à gauche anormal, à droite normal |
| **Chat** | Alertes et réponses ; commandes (`/etat`, `/ouverts`, `/mode absent on`) ; langage naturel avec l'assistant (« des fenêtres sont-elles ouvertes ? », « préviens-moi si… ») |
| **API REST** | Le contrat commun ([openapi.json](openapi.json)) |

### Où en est le projet

| Bloc | État |
|---|---|
| Ingestion (Zigbee2MQTT, tout message MQTT, Datasette, fichier SQLite), modes, règles, alertes | Fait |
| Modèle intégré (écart aux habitudes) et classification manuelle | Fait |
| Page web (7 écrans) | Fait |
| Synology Chat | Fait, vérifié sur un NAS réel |
| Assistant du chat : Ollama en local ; Anthropic, OpenAI, Meta, Microsoft au choix | Fait, essayé avec Llama 3.2 3B en local |
| Lab d'entraînement : bag-of-models, ONNX, MLflow, Prefect, mode fantôme, dérive | Fait, essayé sur données réelles (palier 0) |
| Application Android | Fait, essayée sur émulateur Android 17 |
| Telegram | Fait, testé contre une fausse API seulement |
| Prometheus, Grafana, Evidently | À faire |
| Essai sur Raspberry Pi 3 | À faire : tout tourne pour l'instant sur une seule machine |

---

## Détails techniques et choix d'implémentation

Cette section résume. Le raisonnement complet, les alternatives écartées et les mesures
sont dans le rapport technique (`RAPPORT_TECHNIQUE.md`, dans la documentation de Vigie :
voir [Documentation](#documentation)).

### Architecture

```
              Hôte permanent (RPi 3)                        Machine de calcul (portable)
 Zigbee2MQTT ─MQTT──► ┌──────────────────────────────┐  export   ┌───────────────────────────────┐
 Datasette  ──HTTP──► │ vigie_edge                      │ ◄──pull── │ vigie_lab                        │
 Open-Meteo ──HTTP──► │  ingestion → épisodes        │           │  bag-of-models → ONNX         │
                      │  features · scoring ONNX     │ ◄──push── │  MLflow · Prefect · dérive    │
                      │  modes · règles · alertes    │  bundle   ├───────────────────────────────┤
                      │  API REST + SSE · page web   ├─message──►│ vigie_agents (Pydantic AI)       │
                      │  SQLite vigie.db                │ ◄─réponse─│  Ollama ou API externe        │
                      └──────────────────────────────┘           └───────────────────────────────┘
        ▲ page web        ▲ app Android         ▲▼ Synology Chat / Telegram
```

**Ce qui doit marcher 24 h/24 tourne sur l'hôte permanent ; le reste sur une machine
qui peut s'éteindre.** Fermer le portable n'arrête ni la détection, ni les alertes, ni le
mode Absent : le dernier modèle installé continue de servir, et le chat retombe sur ses
commandes. Le lab appelle l'edge, jamais l'inverse.

| Paquet | Rôle |
|---|---|
| [`packages/vigie_core`](packages/vigie_core) | Bibliothèque pure : signal, habitudes, features, règles, exécution des bundles. **Seule implémentation des features**, partagée par l'entraînement et le service |
| [`packages/vigie_edge`](packages/vigie_edge) | Le service : connecteurs, moteur de décision, alertes, chat, API, page web |
| [`packages/vigie_lab`](packages/vigie_lab) | Le lab d'entraînement : bag-of-models, ensemble, export ONNX, MLflow, Prefect |
| [`packages/vigie_agents`](packages/vigie_agents) | Les agents du chat, service séparé et facultatif |
| [`web/`](web) | Page web React + TypeScript, servie par `vigie_edge` |
| Dépôt `homeOS-vigie-android` | Application Kotlin / Jetpack Compose (dépôt séparé) |

### Données

- **Une base propre au module** (`vigie.db`, SQLite en mode WAL, migrations Alembic). La base
  source purge à 90 jours ; il faut plus d'un an pour apprendre les saisons. Les sources
  (MQTT, Datasette) sont lues en **lecture seule**.
- **Du signal brut à l'épisode** : normalisation, suppression des battements de cœur,
  *debounce* de 2 s (les contacts rebondissent dans la même seconde), puis épisodes
  ouverture → fermeture. Un capteur a une source temps réel (MQTT) et peut prendre son
  historique dans une autre (Datasette).
- **Messages MQTT retenus** : la source générique relit à chaque connexion le dernier message
  de chaque topic. Elle le date par son propre champ (`at`, `timestamp`…), donc un résultat
  manqué pendant un arrêt est rattrapé et un résultat déjà connu ne réalerte pas. Sans date,
  il donne l'état courant, mais ne compte pas comme signe de vie.
- **Rattrapage au démarrage** : un flux MQTT ne rejoue pas le passé ; chaque capteur relit
  son historique depuis son dernier point connu, sinon une fenêtre fermée pendant un arrêt
  resterait « ouverte ».

### Système ML

- **L'unité scorée est l'observation** (un capteur à un instant), créée à chaque ouverture
  *et* toutes les 5 minutes tant que c'est ouvert. « Encore ouverte à 22 h 30 » est une
  anomalie de durée, qu'un score par transition manquerait.
- **36 features indépendantes de l'installation** : heure locale, élévation du soleil,
  habitudes du capteur sur 168 créneaux de la semaine, état du reste de la maison, météo.
  Pas de colonne par capteur : un capteur ajouté fonctionne sans réentraînement.
- **Bag-of-models** : une vingtaine de candidats réentraînés à chaque fois. Profil
  d'habitudes, forêts d'isolement, LOF, SVM à une classe, mélanges gaussiens ; puis, avec
  des labels, régression logistique, arbres, forêts, SVM, k-NN, Naive Bayes, petit réseau
  de neurones.
- **Sélection et pondération, par paliers** selon le nombre de labels :

  | Palier | Labels | Combinaison |
  |---|---|---|
  | 0 | moins de 30 | Moyenne des membres retenus (doublons et instables écartés) |
  | 1 | 30 et plus | Moyenne pondérée par la performance, ramenée vers l'uniforme |
  | 2 | 150 et plus, dont 25 anormaux | Méta-modèle : régression logistique à poids positifs, sur prédictions hors-pli |

  Apprendre une couche de pondération dès les premiers labels mémoriserait le bruit.
- **Évaluation** : PR-AUC et rappel à budget d'alertes fixé, jamais l'accuracy (« toujours
  normal » obtiendrait 99 %). Découpage temporel uniquement. Sans label, des anomalies
  synthétiques injectées servent de mesure de substitution.

### MLOps

- **Entraîner et servir sont séparés.** Le lab entraîne avec scikit-learn et exporte chaque
  modèle en **ONNX** ; l'edge l'exécute avec `onnxruntime` et `numpy`, sans scikit-learn ni
  pandas (1 Go de RAM sur un RPi 3). Un test de parité ONNX ↔ scikit-learn est rejoué à
  chaque entraînement ; un candidat qui échoue, ou trop lent pour le RPi, est écarté.
- **Bundle** : modèles ONNX, calibrations, poids, seuil et vecteurs de référence, **signé
  par HMAC**. L'edge le refuse s'il n'est pas signé, si son schéma de features diffère, ou
  si son auto-test échoue.
- **Champion / challenger** : MLflow (suivi, registre, alias). Un candidat qui ne fait pas
  au moins aussi bien que le champion tourne en **mode fantôme** : il score sans alerter,
  et la page web montre ce qu'il aurait signalé.
- **Entraînement continu** : Prefect vérifie toutes les 30 minutes s'il faut réentraîner
  (nouveaux labels, demande manuelle, dérive, ancienneté). Dérive mesurée par PSI.
- **Mesuré sur les données réelles** : 1 min 20 d'entraînement sur 90 jours ; un bundle de
  93 Ko qui score une observation en 0,3 ms.

### Agents du chat

- **Pydantic AI** : sorties typées et validées, plusieurs fournisseurs, testable sans LLM.
- **Le modèle traduit, il ne décide pas.** Il classe un message (question, règle, réponse
  d'alerte, départ) ; c'est le code qui écrit les réponses à partir des données, et toute
  règle ou changement de mode attend un « oui ». Un modèle de 3 milliards de paramètres
  invente des heures et affirme des portes ouvertes ; ces garde-fous en viennent.
- **Le modèle en dernier recours.** Les tournures sans ambiguïté sont reconnues sans lui :
  la plupart des questions reçoivent une réponse en quelques millisecondes.
- **Local par défaut, externe au choix, agent par agent.** Un fournisseur externe ne reçoit
  que les données des agents qui lui sont affectés.

### Interfaces, sécurité, qualité

- **Page web** React 19 + TypeScript, Vite, Tailwind, TanStack Query/Router, client typé
  généré depuis le contrat OpenAPI. Servie par l'edge : pas de Node sur le RPi.
- **Android** Kotlin / Compose, `targetSdk 37`. Android 17 exige la permission
  d'**accès au réseau local** ; l'application la demande et la vérifie. Pas de Firebase :
  rien ne sort du réseau local. Classifications hors ligne gardées et rejouées.
- **Sécurité** : jetons à portées (admin, application, lab, agents), stockés hachés ;
  secrets des sources chiffrés en base ; certificat du NAS épinglé ; accès distant par VPN
  uniquement. Aucune donnée du logement dans le dépôt ni dans les images.
- **CI/CD** (GitHub Actions) : `ruff`, `mypy --strict`, `pytest` (109 tests, sans réseau ni
  base réelle), frontières d'import (l'edge n'embarque pas la pile d'entraînement), contrat
  OpenAPI à jour, tests web, images Docker multi-architecture. L'application Android a sa
  propre CI, dans son dépôt.

---

## Installation et paramétrage

Deux façons de faire tourner le module :

- **Tout sur une machine**, pour développer ou essayer : sections 1 à 9.
- **Production** : le service sur un hôte allumé en permanence, le lab et l'assistant sur
  une autre machine, en Docker : section 10.

Les exemples utilisent `192.168.1.10` pour la machine qui porte le service et
`192.168.1.30` pour le NAS Synology : remplace-les par tes adresses.

### 1. Prérequis

| Outil | Pour quoi |
|---|---|
| [uv](https://docs.astral.sh/uv/) | Python 3.12 et les dépendances |
| Node.js 20.19 ou plus | Construire la page web |
| Une source de capteurs | Zigbee2MQTT (MQTT), une base Datasette ou un fichier SQLite au schéma homeOS |
| *Optionnel* : [Ollama](https://ollama.com) | Assistant du chat en local |
| *Optionnel* : JDK 17 et SDK Android (plateforme 37) | Application Android (dépôt `homeOS-vigie-android`) |
| *Optionnel* : Docker | Production |

### 2. Récupérer et construire

```bash
git clone <url-du-dépôt> vigie && cd vigie
uv sync                                  # environnement Python
(cd web && npm ci && npx vite build)     # page web, copiée dans le paquet vigie_edge
cp .env.example .env
```

### 3. Configurer l'infrastructure (`.env`)

Le fichier `.env` ne porte que l'infrastructure et les secrets ; tout le reste se règle
dans la page web.

```bash
# Clé qui chiffre les secrets en base (vide : créée dans data/secret.key)
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# Jeton administrateur, secret de signature des bundles, jeton des agents
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

| Variable | Valeur |
|---|---|
| `VIGIE_SECRET_KEY` | La clé Fernet générée. **À sauvegarder** : sans elle, les secrets en base sont illisibles |
| `VIGIE_BOOTSTRAP_TOKEN` | Un jeton généré. Vide : il est créé et affiché **une seule fois** dans le terminal au premier démarrage |
| `VIGIE_TZ` | Ton fuseau horaire, par exemple `Europe/Paris` |
| `VIGIE_BUNDLE_HMAC_KEY` | Un secret généré, si tu utiliseras le lab (section 8). Vide : tout bundle est refusé |
| `VIGIE_AGENTS_URL`, `VIGIE_AGENTS_TOKEN` | Si tu utiliseras l'assistant (section 7) |

Ces réglages peuvent aussi venir d'un fichier `config.yml` (modèle commenté :
[config.example.yml](config.example.yml)), celui que pose l'installateur du portail homeOS
(section 10) : mêmes noms sans le préfixe (`tz`, `secret_key`…). Chemin :
`HOMEOS_CONFIG_FILE`, sinon `/app/config/config.yml` ; absent, le service démarre avec ses
valeurs par défaut et le signale. **Une variable d'environnement non vide prime sur
`config.yml`.** Une clé inconnue ou mal typée arrête le démarrage avec un message qui la
nomme. Le port, le dossier de données et l'annonce au portail restent des variables
d'environnement.

### 4. Démarrer le service

```bash
uv run vigie-edge serve           # http://192.168.1.10:8090
```

Un seul `vigie-edge serve` à la fois : il est le seul à écrire dans la base. Avant d'en
relancer un, vérifie que le précédent est bien arrêté (`pgrep -af "vigie-edge serve"`).

Ouvre la page, colle le jeton administrateur, puis :

1. **Sources et capteurs.**
   - Ajoute la source qui porte l'**historique** (Datasette ou fichier SQLite).
   - Ajoute la source **temps réel** (Zigbee2MQTT).
   - Clique sur « Découvrir les capteurs » sur la source temps réel. Les capteurs sont
     classés par catégorie : sécurité (fumée, gaz, fuite d'eau, bouton d'urgence),
     ouvertures, présence, éclairage, environnement (température, humidité…), énergie.
     Coche ceux à suivre ; vérifie la pièce et le type des ouvertures, ce qui donne au
     modèle un a priori juste (une porte-fenêtre qu'on traverse est une porte). Les mesures
     ne sont pas cochées d'office : choisis celles qui comptent (réfrigérateur, congélateur).
     Chaque capteur est apparié à sa série d'historique, importée dans la foulée.
   - Un **capteur de sécurité** reçoit automatiquement une règle de menace : il alerte à
     chaque activation, quel que soit le mode, sans passer par le modèle.
2. **Paramètres → Localisation et météo.** Latitude, longitude, fuseau, puis l'origine de
   la météo : Open-Meteo, ou des séries de ta base.
3. **Paramètres → Alertes.** Budget d'alertes par jour (1 à 5), délais de relance.
4. **Un capteur que la découverte ne propose pas** (sonde de température, alarme…) :
   **Sources et capteurs → Paramétrer à la main**. Choisis la source et la clé
   (`appareil/propriété` pour Zigbee2MQTT, nom de série pour la base homeOS), la nature :
   - **Mesure** (température, humidité…), avec son unité : elle sert aux règles ;
   - **Binaire**, avec si besoin les valeurs qui valent 1 et 0, ou un seuil (luminosité au-dessus
     de 50 → allumé) : il sert aux règles et au modèle.

   Pour un capteur Zigbee2MQTT, indique aussi la série d'historique de la base homeOS : le
   passé est importé, et un arrêt du service est rattrapé. Une description (« sonde du
   réfrigérateur ; au-dessus de 8 °C la nourriture se gâte ») aide l'assistant du chat.
5. **Suivre un service ou n'importe quel message du broker** (sauvegardes, autre appareil…).
   Ajoute une source **MQTT, tous les messages** (hôte du broker ; `homeos-events/#` limite la
   découverte aux résultats des services homeOS), puis **Découvrir les capteurs**. L'écoute
   dure quelques secondes : un topic qui n'a rien publié pendant ce temps et n'a pas de message
   retenu se saisit à la main.
   - `homeos-events/<id>/<tâche>::state` : résultat d'une tâche, « en erreur » ou « en ordre » ;
   - `homeos-registry/<id>/state` : service en ligne ou non ;
   - tout autre topic : une valeur, un état, ou la seule arrivée des messages. La clé
     `topic::champ` (`cave/sonde::air.temp`) lit un champ d'un message JSON ; les jokers `+` et
     `#` conviennent aux capteurs de nature « Message ».

   Ces capteurs ne servent qu'aux règles : ni modèle, ni modes, ni mode Absent. Deux règles
   couvrent une sauvegarde : le capteur « en erreur », et **Aucun message depuis…** 26 heures.
   Des erreurs qui se suivent font une seule alerte, jusqu'au prochain succès.

   « Aucun message depuis » vaut aussi pour une sonde ou un contact Zigbee (pile vide), mais pas
   pour un topic publié seulement quand il change, comme `homeos-registry/<id>/state`. Après un
   démarrage, ou quand la liaison avec la source est coupée ou rétablie, Vigie attend avant de
   juger : la durée de la règle, une heure au plus. Un broker injoignable finit donc par
   déclencher la règle, et l'alerte le précise.
6. **Règles et modes** (facultatif). Crée le mode « Absent » et tes règles. L'éditeur combine
   des conditions sur les capteurs, les mesures, la température extérieure, la pluie et
   l'heure, en groupes ET / OU, chacune inversable (NON) ; le type de chaque condition se
   change sur place (« Capteur (ouvert / fermé) », « Mesure (température…) »…). Les capteurs y
   sont nommés « Pièce-Nom » (Frigo-Température). Il affiche la règle reformulée en français
   avant l'enregistrement. Pour une mesure, indique une durée (« au-dessus de 8 °C
   depuis plus de 30 min ») : une porte de réfrigérateur ouverte fait monter la sonde
   quelques minutes. Si une mesure surveillée par une menace se tait plus de 3 h, une alerte
   « capteur silencieux » le signale.

Le tableau de bord montre alors l'état des capteurs en temps réel. Le modèle intégré
commence à scorer immédiatement à partir de l'historique importé.

### 5. Synology Chat

Synology nomme ses webhooks **du point de vue du NAS** :

| Dans Synology Chat | Sens | Ce qui va où |
|---|---|---|
| **Webhook entrant** | service → canal | Synology donne une URL, à coller dans la page web |
| **Webhook sortant** | canal → service | Tu donnes à Synology l'URL du service ; Synology donne un jeton, à coller dans la page web |

1. **Ouvre le port du service au NAS**, si l'hôte a un pare-feu :
   ```bash
   sudo ufw allow from 192.168.1.30 to any port 8090 proto tcp
   ```
2. Dans Synology Chat, **crée un canal dédié** et invites-y les membres du foyer : tous
   recevront les alertes, et la première réponse fait foi.
3. **Webhook entrant** : avatar → *Intégration* → *Webhooks entrants* → *Créer*, sur le
   canal dédié. Copie l'URL dans **Paramètres → Synology Chat → Webhook entrant du canal**.
4. **Webhook sortant** : *Intégration* → *Webhooks sortants* → *Créer* :
   - canal : le canal dédié ;
   - mot déclencheur : **vide**, pour que tous les messages du canal soient transmis ;
   - URL : `http://192.168.1.10:8090/api/v1/chat/synology/webhook`, avec l'adresse
     réseau du service, pas `localhost` ;
   - copie le jeton affiché dans **Jeton du webhook sortant**.
5. **Lire et épingler le certificat** du NAS, depuis ton réseau local. Seul ce certificat
   sera accepté.
6. **Activer**, enregistrer, puis **Envoyer un message de test**.
7. Écris `/etat` dans le canal : l'état du logement doit s'afficher. Les autres commandes :
   `/ouverts`, `/regles`, `/mode absent on|off`, `/aide` ; `normal` ou `anormal` pour une
   alerte du modèle ; `vu` pour une alerte de règle ou de mode.

| Symptôme | Cause probable |
|---|---|
| Le message de test échoue sur le certificat | Certificat non épinglé, ou changé sur le NAS : l'épingler de nouveau |
| Rien ne se passe quand on écrit dans le canal | Pare-feu, URL en `localhost`, ou mot déclencheur non vide |
| Le terminal du service affiche `403` | Le jeton collé n'est pas celui du webhook sortant |

**Profils homeOS.** Si le service connaît le portail (`HOMEOS_PORTAL_URL`, posé par homeOS),
l'auteur d'un message est rapproché du profil homeOS dont le champ « Synology Chat » porte
son pseudo : l'accusé « vu » et le label posé depuis le chat gardent ce profil
(`homeos_profile_id` des alertes et des labels), en plus du pseudo. Auteur inconnu ou
portail injoignable : pas de profil, le chat répond comme avant. Le rapprochement est gardé
5 min en mémoire (1 min pour un auteur inconnu). Telegram n'a pas d'équivalent.

Réserve dans ta box une adresse fixe pour la machine du service : si elle change, le NAS
ne la joint plus.

### 6. Telegram (optionnel)

Les messages passent par les serveurs de Telegram : c'est le seul canal qui sort du réseau
local, désactivé par défaut. Aucun port n'est à ouvrir.

1. Crée un bot avec @BotFather et colle son jeton dans **Paramètres → Telegram**.
2. Ajoute le bot au groupe du foyer, puis envoie-y `/aide`.
3. La discussion apparaît sous « On écrit au bot sans être autorisées » : autorise-la.
4. Enregistre, puis **Envoyer un message de test**.

Les alertes du modèle portent deux boutons, **Normal** et **Anormal**. Pour parler
librement au bot dans un groupe, désactive son mode *privacy* (`/setprivacy` auprès de
@BotFather).

### 7. Assistant du chat (optionnel)

Sans lui, le chat ne comprend que les commandes. Avec lui, il comprend aussi « c'est moi,
j'aère », « préviens-moi si la chambre est encore ouverte à 22 h 30 » ou « quelqu'un
est-il passé par l'entrée cette nuit ? ».

```bash
ollama pull llama3.2:3b
uv run vigie-agents serve                   # http://127.0.0.1:8091
```

Dans le `.env` du service : `VIGIE_AGENTS_URL=http://127.0.0.1:8091`, puis relance
`vigie-edge serve`. Si l'assistant tourne sur une autre machine, donne le même
`VIGIE_AGENTS_TOKEN` aux deux (voir [deploy/lab/.env.example](deploy/lab/.env.example)).

Dans **Paramètres → Assistant du chat**, choisis le modèle par défaut et, si tu veux, un
modèle par agent (routeur, réponses d'alerte, règles, questions). Un modèle se désigne par
`fournisseur:nom` :

| Fournisseur | Exemple | Variables d'environnement de `vigie_agents` |
|---|---|---|
| Ollama (local) | `ollama:llama3.2:3b` | aucune |
| Anthropic | `anthropic:claude-opus-5-5` | `ANTHROPIC_API_KEY` |
| OpenAI | `openai:<modèle>` | `OPENAI_API_KEY` |
| Meta | `meta:<modèle>` | `META_API_KEY` |
| Microsoft (Azure OpenAI) | `azure:<déploiement>` | `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`, `OPENAI_API_VERSION` |

Dans le chat, l'assistant accuse réception par « Un instant, je regarde… » quand la
réponse se calcule à partir des données, ou « Un instant, je réfléchis… » quand un modèle
de langage est consulté, puis publie sa réponse.

L'assistant comprend aussi les mesures (« quelle est la température du frigo ? ») et
propose des règles simples : « rappelle-moi d'aérer si toutes les fenêtres sont fermées à
21 h », « préviens-moi si le frigo dépasse 8 degrés pendant plus de 30 minutes ». Les règles
plus complexes (OU, NON, plusieurs mesures) se créent dans la page web.

Pour comparer des modèles : `uv run vigie-agents eval --model ollama:llama3.2:3b` (44 énoncés
français ; Llama 3.2 3B : 43 intentions sur 44, 12 règles sur 12). Avec
`--judge anthropic:claude-opus-5-5`, un modèle externe note en plus les réponses libres
(appels facturés).

### 8. Lab d'entraînement (optionnel)

Le lab tire les données du service, entraîne le bag-of-models, compare le résultat au
modèle en service et renvoie un bundle signé.

Le lab tourne sur une machine de calcul, pas forcément celle du service : il appelle le
service par le réseau, jamais l'inverse.

1. Dans la page web du service, **Paramètres → Jetons d'accès** : crée un jeton de portée
   **Lab**.
2. Côté service, `VIGIE_BUNDLE_HMAC_KEY=<secret>` dans son `.env` (ou son `env_file` en
   conteneur), puis redémarre-le pour qu'il le prenne en compte.
3. Côté lab, dans le `.env` à la racine de ce dépôt :
   ```bash
   VIGIE_LAB_BUNDLE_HMAC_KEY=<même secret>
   VIGIE_LAB_EDGE_URL=http://<hôte-du-service>:8090   # le port publié par le service
   VIGIE_LAB_EDGE_TOKEN=<jeton Lab>
   ```
4. Lance le lab **depuis la racine du dépôt** : il lit le `.env` du dossier courant, et
   range tout (instantanés, base MLflow, artefacts, bundles) dans `lab_data/`.

| Commande | Effet |
|---|---|
| `uv run vigie-lab train` | Entraîne tout de suite, compare au champion et envoie le bundle |
| `uv run vigie-lab train --no-push` | Entraîne et enregistre dans MLflow, sans rien envoyer |
| `uv run vigie-lab check` | Réentraîne seulement si un déclencheur le justifie (nouveaux labels, demande depuis la page web, dérive, ancienneté) ; sinon ne fait rien |
| `uv run vigie-lab drift` | Mesure la dérive et l'envoie au service |
| `uv run vigie-lab snapshot` | Prend un instantané des données |
| `uv run vigie-lab serve` | Relève les demandes en attente au démarrage, puis planifié par Prefect : contrôle toutes les 30 min, dérive chaque jour ; tourne tant que le terminal reste ouvert |

Pour parcourir les entraînements dans MLflow :

```bash
uv run mlflow ui --backend-store-uri sqlite:///lab_data/mlflow.db   # http://127.0.0.1:5000
```

**Déplacer le dossier du dépôt casse le registre MLflow** : la base `lab_data/mlflow.db` et
les fichiers `MLmodel` des modèles gardent des chemins absolus. Symptôme : `vigie-lab train`
entraîne, puis échoue au chargement du champion (`MlflowException: No such artifact`), et
rien n'arrive au service. Remède : `tools/relocate_lab_data.py` (ci-dessous),
vers une copie, avec
`--root <chemin final de lab_data> --db mlflow.db` ; la copie remplace ensuite `lab_data/`.

**Installer le lab par homeOS** : fiche **Vigie Lab** du store, sur le portail de la machine de
calcul (PC amd64). Mêmes trois conteneurs (MLflow, Prefect, lab) et même fonctionnement ;
adresse de Vigie, jeton et secret se saisissent dans l'assistant. Pour garder l'historique et le
champion, prépare d'abord une copie de `lab_data/` (l'original n'est pas modifié) et choisis-la à
l'étape « Données » :

```bash
uv run python tools/relocate_lab_data.py lab_data ~/homeos/imports/vigie_lab
```

Sans cette reprise, le lab repart sans champion, et son premier modèle peut remplacer celui en
service. Un entraînement coupé par un arrêt est perdu ; la demande est relevée au démarrage suivant.

L'onglet **MLOps** de la page web montre l'état du lab, le champion et le challenger, la
dérive. On peut y promouvoir le challenger, remettre en service une version précédente ou
revenir au modèle intégré. Pour y afficher les liens vers MLflow et Prefect, renseigne
**Paramètres → Lab d'entraînement**.

### 9. Application Android

L'application vit dans son propre dépôt, `homeOS-vigie-android` : construction, installation
et tests y sont décrits. Ses modèles réseau suivent le contrat `openapi.json` de ce dépôt.

L'application affiche les mesures (température du réfrigérateur…) avec l'heure du dernier
relevé, signale en rouge un détecteur de sécurité actif, et distingue menaces, rappels et
capteurs muets dans les alertes.

Dans la page web, **Paramètres → Jetons d'accès** : crée un jeton **Application**. Un QR
code s'affiche ; scanne-le depuis l'application. À la première connexion, Android 17
demande l'**accès au réseau local** : sans lui, le téléphone ne peut pas joindre le service.
Hors du domicile, l'application passe par le VPN.

Dans homeOS, `GET /api/v1/state` donne aussi l'adresse du portail (`homeos_portal_url`) :
l'application y lit les profils du foyer et demande « Qui êtes-vous ? ». Le profil choisi
accompagne ses réponses aux alertes et ses classifications (`homeos_profile_id`).

### 10. Production (Docker)

**Hôte permanent** (RPi 3 ou autre), image multi-architecture :

```bash
cd deploy/edge
cp ../../.env.example .env && $EDITOR .env
mkdir -p vigie_data && sudo chown 1000:1000 vigie_data
docker compose up -d
```

Tout l'état vit dans `vigie_data` : `vigie.db`, ses sauvegardes quotidiennes et,
si `VIGIE_SECRET_KEY` est vide, la clé de chiffrement. C'est ce dossier qu'il faut sauvegarder.

Le compose publie l'edge sur le port **8110** de l'hôte (8090 reste le port du conteneur),
8090 étant souvent déjà pris sur un hôte homeOS : les adresses des sections 5, 8 et 9
deviennent `http://<hôte>:8110`. Le service s'annonce au portail homeOS
(`VIGIE_REGISTRY_MQTT_HOST`, `VIGIE_PUBLIC_URL`, `HOMEOS_PUBLIC_HOST` dans le compose).

**Par le store homeOS** (installation neuve) : la fiche `vigie` du catalogue du portail
publie le même port 8110, monte `config/` (le `config.yml` édité dans l'installateur) et
`data/`, et pose l'annonce et `HOMEOS_PORTAL_URL`. Pour reprendre une installation
existante : verser l'ancien `vigie_data/` dans `data/` (reprise de données du portail) et
convertir l'ancien `.env` :

```bash
python tools/convert_env.py ancien/vigie.env config.yml   # ne montre aucune valeur
```

Sans l'ancienne `VIGIE_SECRET_KEY` (ou `data/secret.key`), les secrets rangés en base
(jetons des sources, webhooks du chat) sont illisibles.

**Machine de calcul** (lab et assistant) :

```bash
cd deploy/lab
cp .env.example .env && $EDITOR .env
docker compose --profile mlops up -d     # MLflow (:5000), Prefect (:4200), lab planifié
docker compose --profile llm up -d       # assistant du chat (:8091) ; Ollama installé sur l'hôte
```

### Récapitulatif des services

| Service | Commande en développement | Port | Indispensable |
|---|---|---|---|
| Service principal | `uv run vigie-edge serve` | 8090 | Oui |
| Assistant du chat | `uv run vigie-agents serve` | 8091 | Non |
| Lab planifié | `uv run vigie-lab serve` | — | Non |
| MLflow, Prefect | profil Docker `mlops` | 5000, 4200 | Non |
| Page web en rechargement à chaud | `cd web && npm run dev` | 5173 | Développement seulement |

---

## Tests et qualité

```bash
uv run pytest                                             # Python : 162 tests, sans réseau
uv run ruff check packages && uv run ruff format --check packages
uv run mypy packages/vigie_core/src packages/vigie_edge/src packages/vigie_agents/src packages/vigie_lab/src
(cd web && npm run typecheck && npm test)
```

Après un changement d'API, régénérer le contrat et le client typé :

```bash
uv run vigie-edge openapi --out openapi.json
(cd web && npm run api)
```

## Documentation
Le contrat de l'API, [openapi.json](openapi.json) : le serveur le
produit, la CI vérifie qu'il est à jour et la page web en tire son client typé.

## Vie privée

Ce module manipule un historique de présence : savoir quand la porte s'ouvre, c'est savoir
quand le logement est vide. Rien n'est versionné ni embarqué dans les images (`data/`,
`.env`, bases exclues), et les tests n'utilisent que des données synthétiques. L'API parle
HTTP en clair : elle est prévue pour un réseau domestique de confiance, et l'accès depuis
l'extérieur passe par un VPN, jamais par l'ouverture du port.

## Licence

Apache-2.0, comme les autres modules homeOS (fichier `LICENSE` à ajouter avant publication).
