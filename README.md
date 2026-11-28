# mcp_sql

Projet d'apprentissage : un serveur MCP qui interroge en SQL une base construite à partir de données publiques.

## Données : Parcoursup 2021-2025

Source : [portail open data du ministère de l'Enseignement supérieur](https://data.enseignementsup-recherche.gouv.fr) (licence Etalab 2.0).

Construction de la base (Python 3.10+, aucune dépendance externe) :

```bash
python scripts/build_db.py
```

Le script télécharge les fichiers dans `data/raw/` puis crée `data/parcoursup.db` (~125 Mo, non versionnée).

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
