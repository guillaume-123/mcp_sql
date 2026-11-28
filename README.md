# mcp_sql

Projet d'apprentissage : un serveur MCP qui interroge en SQL une base construite à partir de données publiques (Parcoursup 2021-2025).

## Installation

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python scripts/build_db.py
```

## Serveur MCP

Le serveur (`mcp_server/`, SDK MCP officiel 2.x, transport stdio) expose trois outils, ce qui permet de comparer deux approches sur les mêmes questions :

| Outil | Approche | Qui écrit le SQL |
|---|---|---|
| `decrire_schema(tables?)` | – | – (renvoie le schéma documenté) |
| `executer_sql(sql, max_lignes=200)` | Option A | le client (ex. Claude Desktop) |
| `poser_question(question, max_lignes=200)` | Option B | le serveur, avec un modèle Claude (une correction automatique en cas d'erreur SQL) |

Sécurité : base ouverte en lecture seule, *authorizer* SQLite qui n'autorise que la lecture, une seule instruction par appel, délai maximal (10 s) et 1000 lignes au plus.

### Moteur de l'option B

`poser_question` peut utiliser deux moteurs :

- **`claude-cli`** : le serveur lance Claude Code en mode non interactif (`claude -p`), sans outils ni serveur MCP, avec un prompt système dédié et une sortie JSON contrainte. Il utilise la connexion de Claude Code, donc un **abonnement Claude** suffit (pas de clé API). Prérequis : Claude Code installé et connecté (`claude`, puis `/login`). La consommation est imputée aux quotas de l'abonnement ; le « coût équivalent API » renvoyé est indicatif et n'est pas facturé.
- **`api`** : appel direct à l'API Anthropic (`ANTHROPIC_API_KEY`, usage facturé). Plus rapide, sans dépendre de Claude Code.

Par défaut (`auto`), le serveur utilise `api` si `ANTHROPIC_API_KEY` est définie, sinon `claude-cli`.

Variables d'environnement :

| Variable | Défaut | Rôle |
|---|---|---|
| `PARCOURSUP_LLM_BACKEND` | `auto` | moteur de `poser_question` : `auto`, `claude-cli` ou `api` |
| `ANTHROPIC_API_KEY` | – | requise seulement pour le moteur `api` |
| `PARCOURSUP_CLI_TIMEOUT` | `300` | délai maximal d'un appel à `claude -p`, en secondes |
| `PARCOURSUP_LLM_MODEL` | `claude-opus-5-5` | modèle utilisé par `poser_question` |
| `PARCOURSUP_LLM_EFFORT` | `medium` | effort du modèle (`low` à `max`) |
| `PARCOURSUP_DB` | `data/parcoursup.db` | chemin de la base |
| `PARCOURSUP_SQL_TIMEOUT` | `10` | délai maximal d'une requête, en secondes |

### Brancher le serveur

Sessions Claude Code ouvertes à la racine du dépôt (y compris dans le cloud) : le fichier `.mcp.json` déclare déjà le serveur, lancé par `scripts/run_mcp_server.sh` avec l'environnement `.venv` du dépôt. Il suffit que les dépendances soient installées et la base construite (voir Installation) ; dans le cloud, le script de préparation de l'environnement s'en charge.

Autre emplacement, Claude Code :

```bash
claude mcp add parcoursup-sql -e PYTHONPATH=/chemin/vers/mcp_sql -- /chemin/vers/mcp_sql/.venv/bin/python -m mcp_server
```

Claude Desktop (`claude_desktop_config.json`) :

```json
{
  "mcpServers": {
    "parcoursup-sql": {
      "command": "/chemin/vers/mcp_sql/.venv/bin/python",
      "args": ["-m", "mcp_server"],
      "env": { "PYTHONPATH": "/chemin/vers/mcp_sql" }
    }
  }
}
```

La clé `cwd` n'est pas prise en compte par Claude Code : `PYTHONPATH` permet à Python de trouver le module. Avec Claude Desktop, le moteur `claude-cli` exige que la commande `claude` soit dans le `PATH` du serveur ; sinon, ajoutez `"PATH"` ou `"ANTHROPIC_API_KEY"` à `env`.

### Test

```bash
.venv/bin/python tests/smoke_test.py         # option A + contrôles de sécurité
.venv/bin/python tests/smoke_test.py --llm   # ajoute l'option B (moteur auto)
```

## Données : Parcoursup 2021-2025

Source : [portail open data du ministère de l'Enseignement supérieur](https://data.enseignementsup-recherche.gouv.fr) (licence Etalab 2.0).

Le script `scripts/build_db.py` (sans dépendance externe) télécharge les fichiers dans `data/raw/` puis crée `data/parcoursup.db` (~125 Mo, non versionnée).

### Tables

| Table | Grain | Contenu |
|---|---|---|
| `etablissement` | un établissement (code UAI) | nom, statut, commune, département, région, académie |
| `formation` | une formation (`cod_aff_form`) | filière, intitulé, localisation, lien Parcoursup, sessions de présence |
| `voeux_admissions` | formation × session | capacité, candidats, classés, propositions, admis, profil des admis (bac, mention, boursiers, origine), taux d'accès, sélectivité |
| `rang_dernier_appele` | formation × session × groupe | rang du dernier appelé par groupe de classement |
| `offre_formation` | formation × session (2020-2026) | apprentissage, internat, aménagements, type d'établissement |
| `specialites_bac_general` | doublette de spécialités × formation (agrégée) × année | candidats, propositions, acceptations des bacheliers généraux |
| `dictionnaire_colonnes` | table × colonne | description de chaque colonne |
| `v_selectivite` (vue) | formation × session | indicateurs de sélectivité prêts à l'emploi |

### Limites connues

- Les noms de colonnes de `voeux_admissions` sont ceux de la source (ex. `acc_tot`, `pct_tb`) ; leur sens est dans `dictionnaire_colonnes`.
- Taux d'accès : `taux_adm_psup` en 2021, `taux_acces_ens` à partir de 2022 (définitions proches, non identiques).
- Les attributs descriptifs de `formation` et `etablissement` sont ceux de la session la plus récente ; le code UAI et la sélectivité propres à chaque session sont dans `voeux_admissions`.
- `specialites_bac_general` n'a pas de clé vers `formation` (agrégats par type de formation).
- Les critères d'examen des vœux (« attendus ») ne sont pas publiés dans ces jeux de données.

## Évaluation : option A contre option B

`eval/questions.json` contient 13 questions de référence (agrégations, jointures, évolutions pluriannuelles, pièges de définition, question hors périmètre), chacune avec une requête SQL de référence vérifiée.

```bash
.venv/bin/python eval/run_eval.py --dry-run                 # vérifie la chaîne, sans appel au modèle
.venv/bin/python eval/run_eval.py --backend claude-cli      # A et B sur l'abonnement Claude
.venv/bin/python eval/run_eval.py --backend api             # A et B sur l'API (payant)
.venv/bin/python eval/run_eval.py --mode b --only q09_pass_evolution_taux
```

- **Option A** : un agent Claude utilise les outils MCP `decrire_schema` et `executer_sql` ; le dernier `executer_sql` réussi est retenu. Avec `claude-cli`, c'est Claude Code lui-même qui est le client MCP (avec son prompt système habituel, complété d'une consigne) ; avec `api`, une boucle d'agent minimale.
- **Option B** : l'outil `poser_question`.
- **Notation** : le résultat est comparé à celui de la référence colonne par colonne (noms ignorés, tolérance numérique de 0,1 ou 0,5 %). Mesures : exactitude, durée, nombre d'appels au modèle, coût (estimé aux tarifs Opus 5.5 pour `api`, équivalent indicatif non facturé pour `claude-cli`).
- **Limites** : 13 questions ne suffisent pas à conclure statistiquement ; une réponse juste sous une autre forme (ex. pourcentage exprimé en fraction) est comptée fausse ; la question hors périmètre n'est notée automatiquement que si aucune requête n'est exécutée.

Les résultats détaillés sont écrits dans `eval/results/` (non versionné).
