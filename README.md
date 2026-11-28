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
| `poser_question(question, max_lignes=200)` | Option B | le serveur, via l'API Anthropic (une correction automatique en cas d'erreur SQL) |

Sécurité : base ouverte en lecture seule, *authorizer* SQLite qui n'autorise que la lecture, une seule instruction par appel, délai maximal (10 s) et 1000 lignes au plus.

Variables d'environnement :

| Variable | Défaut | Rôle |
|---|---|---|
| `ANTHROPIC_API_KEY` | – | requise pour `poser_question` |
| `PARCOURSUP_LLM_MODEL` | `claude-opus-5-5` | modèle utilisé par `poser_question` |
| `PARCOURSUP_LLM_EFFORT` | `medium` | effort du modèle (`low` à `max`) |
| `PARCOURSUP_DB` | `data/parcoursup.db` | chemin de la base |
| `PARCOURSUP_SQL_TIMEOUT` | `10` | délai maximal d'une requête, en secondes |

### Brancher le serveur

Claude Code :

```bash
claude mcp add parcoursup-sql -e ANTHROPIC_API_KEY=sk-ant-... -- /chemin/vers/mcp_sql/.venv/bin/python -m mcp_server
```

Claude Desktop (`claude_desktop_config.json`) :

```json
{
  "mcpServers": {
    "parcoursup-sql": {
      "command": "/chemin/vers/mcp_sql/.venv/bin/python",
      "args": ["-m", "mcp_server"],
      "cwd": "/chemin/vers/mcp_sql",
      "env": { "ANTHROPIC_API_KEY": "sk-ant-..." }
    }
  }
}
```

### Test

```bash
.venv/bin/python tests/smoke_test.py         # option A + contrôles de sécurité
.venv/bin/python tests/smoke_test.py --llm   # ajoute l'option B (appel payant à l'API)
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
.venv/bin/python eval/run_eval.py --dry-run          # vérifie la chaîne, sans appel à l'API
.venv/bin/python eval/run_eval.py --mode both        # A et B (payant, ANTHROPIC_API_KEY requise)
.venv/bin/python eval/run_eval.py --mode b --only q09_pass_evolution_taux
```

- **Option A** : un agent Claude utilise les outils MCP `decrire_schema` et `executer_sql` via un vrai client MCP ; le dernier `executer_sql` réussi est retenu.
- **Option B** : l'outil `poser_question`.
- **Notation** : le résultat est comparé à celui de la référence colonne par colonne (noms ignorés, tolérance numérique de 0,1 ou 0,5 %). Mesures : exactitude, durée, nombre d'appels à l'API, coût estimé (tarifs Opus 5.5).
- **Limites** : 13 questions ne suffisent pas à conclure statistiquement ; une réponse juste sous une autre forme (ex. pourcentage exprimé en fraction) est comptée fausse ; la question hors périmètre n'est notée automatiquement que si aucune requête n'est exécutée.

Les résultats détaillés sont écrits dans `eval/results/` (non versionné).
