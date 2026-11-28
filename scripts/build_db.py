#!/usr/bin/env python3
"""Télécharge les données publiques Parcoursup (sessions 2021 à 2025) et construit
une base SQLite normalisée : data/parcoursup.db.

Source : portail open data du ministère de l'Enseignement supérieur
(data.enseignementsup-recherche.gouv.fr), licence Etalab 2.0.

Usage :
    python scripts/build_db.py            # télécharge si besoin puis construit
    python scripts/build_db.py --refresh  # force le re-téléchargement
"""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW_DIR = ROOT / "data" / "raw"
DB_PATH = ROOT / "data" / "parcoursup.db"

API = "https://data.enseignementsup-recherche.gouv.fr/api/explore/v2.1/catalog/datasets"

# Jeu « vœux et réponses des formations » : un identifiant par session.
SESSIONS = {
    2021: "fr-esr-parcoursup_2021",
    2022: "fr-esr-parcoursup_2022",
    2023: "fr-esr-parcoursup_2023",
    2024: "fr-esr-parcoursup_2024",
    2025: "fr-esr-parcoursup",
}
CARTO = "fr-esr-cartographie_formations_parcoursup"
SPECIALITES = {
    "2021-2024": "fr-esr-parcoursup-enseignements-de-specialite-bacheliers-generaux-2",
    "2025": "fr-esr-parcoursup-enseignements-de-specialite-bacheliers-generaux-3",
}

csv.field_size_limit(10**9)


# --------------------------------------------------------------------------- #
# Téléchargement
# --------------------------------------------------------------------------- #
def fetch(url: str, dest: Path, retries: int = 6) -> None:
    tmp = dest.with_suffix(dest.suffix + ".part")
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(url, timeout=300) as resp, open(tmp, "wb") as out:
                while chunk := resp.read(1 << 20):
                    out.write(chunk)
            tmp.replace(dest)
            return
        except Exception as exc:  # coupures réseau intermittentes
            if attempt == retries:
                raise
            wait = 3 * attempt
            print(f"  échec ({exc}), nouvel essai dans {wait}s", file=sys.stderr)
            time.sleep(wait)


def download(refresh: bool) -> None:
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    ids = list(SESSIONS.values()) + [CARTO] + list(SPECIALITES.values())
    for ds in ids:
        csv_path = RAW_DIR / f"{ds}.csv"
        meta_path = RAW_DIR / f"{ds}.meta.json"
        if refresh or not csv_path.exists():
            print(f"Téléchargement {ds}")
            fetch(f"{API}/{ds}/exports/csv?delimiter=%3B&use_labels=false", csv_path)
        if refresh or not meta_path.exists():
            fetch(f"{API}/{ds}", meta_path)


def read_csv(ds: str) -> list[dict[str, str]]:
    with open(RAW_DIR / f"{ds}.csv", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f, delimiter=";"))


def read_fields(ds: str) -> list[dict]:
    return json.loads((RAW_DIR / f"{ds}.meta.json").read_text(encoding="utf-8"))["fields"]


# --------------------------------------------------------------------------- #
# Conversion
# --------------------------------------------------------------------------- #
def to_int(v: str):
    if v is None or v == "":
        return None
    try:
        return int(float(v))
    except ValueError:
        return None


def to_float(v: str):
    if v is None or v == "":
        return None
    try:
        return float(v)
    except ValueError:
        return None


def to_text(v: str):
    return v if v not in (None, "") else None


def split_gps(v: str):
    if not v:
        return None, None
    try:
        lat, lon = (float(x) for x in v.split(","))
        return lat, lon
    except ValueError:
        return None, None


# --------------------------------------------------------------------------- #
# Schéma
# --------------------------------------------------------------------------- #
# Colonnes descriptives d'une formation (dimension), renommées pour la lisibilité.
FORMATION_COLS = {
    # nom SQLite : (colonne source, description)
    "cod_uai": ("cod_uai", "Code UAI de l'établissement (session la plus récente)"),
    "filiere_tres_agregee": ("fili", "Filière très agrégée : BTS, BUT, Licence, CPGE, PASS, IFSI, Ecole d'Ingénieur…"),
    "filiere": ("form_lib_voe_acc", "Filière de formation (ex. « Licence - Sciences - technologies - santé »)"),
    "filiere_detaillee": ("fil_lib_voe_acc", "Filière de formation détaillée (ex. mention ou spécialité)"),
    "libelle": ("lib_for_voe_ins", "Intitulé de la formation"),
    "libelle_complet": ("lib_comp_voe_ins", "Intitulé complet : établissement + formation"),
    "detail": ("detail_forma", "Filière de formation très détaillée (parcours, option)"),
    "concours": ("detail_forma2", "Concours communs et banques d'épreuves"),
    "liste_appel_commune": ("list_com", "Indique si la liste d'appel est commune à plusieurs formations"),
    "tri": ("tri", "Catégorie de tri Parcoursup (ex. « 1_universités »)"),
    "lien_parcoursup": ("lien_form_psup", "Lien vers la fiche de la formation sur Parcoursup"),
}

ETAB_COLS = {
    "nom": ("g_ea_lib_vx", "Nom de l'établissement"),
    "statut": ("contrat_etab", "Statut : Public, Privé sous contrat d'association, Privé enseignement supérieur, Privé hors contrat"),
    "commune": ("ville_etab", "Commune de l'établissement"),
    "code_departement": ("dep", "Code du département"),
    "departement": ("dep_lib", "Nom du département"),
    "region": ("region_etab_aff", "Région"),
    "academie": ("acad_mies", "Académie"),
    "id_paysage": ("etablissement_id_paysage", "Identifiant de l'établissement dans le référentiel Paysage du MESR"),
}

# Colonnes non reprises dans la table de faits (portées par les dimensions ou normalisées ailleurs).
NOT_IN_FACTS = {
    "session", "cod_aff_form", "g_olocalisation_des_formations",
    "lib_grp1", "ran_grp1", "lib_grp2", "ran_grp2", "lib_grp3", "ran_grp3",
    "composante_id_paysage",
} | {src for src, _ in FORMATION_COLS.values()} | {src for src, _ in ETAB_COLS.values()}
# On garde dans la table de faits les attributs qui peuvent varier d'une session à l'autre.
KEEP_IN_FACTS = {"cod_uai", "select_form"}


def build(con: sqlite3.Connection) -> None:
    cur = con.cursor()
    cur.executescript(
        """
        PRAGMA foreign_keys = ON;
        DROP VIEW IF EXISTS v_selectivite;
        DROP TABLE IF EXISTS dictionnaire_colonnes;
        DROP TABLE IF EXISTS specialites_bac_general;
        DROP TABLE IF EXISTS offre_formation;
        DROP TABLE IF EXISTS rang_dernier_appele;
        DROP TABLE IF EXISTS voeux_admissions;
        DROP TABLE IF EXISTS formation;
        DROP TABLE IF EXISTS etablissement;
        """
    )
    dico: list[tuple[str, str, str]] = []

    # ---- lecture des 5 sessions -------------------------------------------
    sessions = {y: read_csv(ds) for y, ds in SESSIONS.items()}
    labels: dict[str, str] = {}
    types: dict[str, str] = {}
    for y in sorted(SESSIONS):  # labels les plus récents l'emportent
        for f in read_fields(SESSIONS[y]):
            labels[f["name"]] = f["label"]
            types[f["name"]] = f["type"]

    fact_cols = [c for c in labels if c not in NOT_IN_FACTS or c in KEEP_IN_FACTS]
    fact_cols = [c for c in fact_cols if c != "session"]

    # ---- établissement ----------------------------------------------------
    etabs: dict[str, dict] = {}
    for y in sorted(sessions):
        for r in sessions[y]:
            etabs[r["cod_uai"]] = {k: to_text(r.get(src, "")) for k, (src, _) in ETAB_COLS.items()}
    cur.execute(
        "CREATE TABLE etablissement (cod_uai TEXT PRIMARY KEY, "
        + ", ".join(f"{k} TEXT" for k in ETAB_COLS)
        + ")"
    )
    cur.executemany(
        f"INSERT INTO etablissement VALUES (?, {', '.join('?' * len(ETAB_COLS))})",
        [(uai, *v.values()) for uai, v in etabs.items()],
    )
    dico.append(("etablissement", "cod_uai", "Code UAI de l'établissement (identifiant national)"))
    dico += [("etablissement", k, d) for k, (_, d) in ETAB_COLS.items()]

    # ---- formation ---------------------------------------------------------
    forms: dict[str, dict] = {}
    seen: dict[str, list[int]] = {}
    for y in sorted(sessions):
        for r in sessions[y]:
            code = r["cod_aff_form"]
            lat, lon = split_gps(r.get("g_olocalisation_des_formations", ""))
            forms[code] = {
                **{k: to_text(r.get(src, "")) for k, (src, _) in FORMATION_COLS.items()},
                "latitude": lat,
                "longitude": lon,
            }
            seen.setdefault(code, []).append(y)
    cur.execute(
        "CREATE TABLE formation ("
        "cod_aff_form TEXT PRIMARY KEY, "
        + ", ".join(f"{k} TEXT" for k in FORMATION_COLS)
        + ", latitude REAL, longitude REAL, premiere_session INTEGER, derniere_session INTEGER, nb_sessions INTEGER, "
        "FOREIGN KEY (cod_uai) REFERENCES etablissement(cod_uai))"
    )
    ncols = len(FORMATION_COLS) + 6
    cur.executemany(
        f"INSERT INTO formation VALUES ({', '.join('?' * ncols)})",
        [
            (code, *v.values(), min(seen[code]), max(seen[code]), len(seen[code]))
            for code, v in forms.items()
        ],
    )
    dico.append(("formation", "cod_aff_form", "Identifiant Parcoursup de la formation (stable d'une session à l'autre)"))
    dico += [("formation", k, d) for k, (_, d) in FORMATION_COLS.items()]
    dico += [
        ("formation", "latitude", "Latitude de la formation"),
        ("formation", "longitude", "Longitude de la formation"),
        ("formation", "premiere_session", "Première session (2021-2025) où la formation apparaît"),
        ("formation", "derniere_session", "Dernière session (2021-2025) où la formation apparaît"),
        ("formation", "nb_sessions", "Nombre de sessions 2021-2025 où la formation apparaît"),
    ]

    # ---- voeux_admissions (faits) ----------------------------------------
    def sqltype(c: str) -> str:
        t = types.get(c, "text")
        return {"int": "INTEGER", "double": "REAL"}.get(t, "TEXT")

    def conv(c: str, v: str):
        t = types.get(c, "text")
        return to_int(v) if t == "int" else to_float(v) if t == "double" else to_text(v)

    cur.execute(
        "CREATE TABLE voeux_admissions (cod_aff_form TEXT NOT NULL, session INTEGER NOT NULL, "
        + ", ".join(f"{c} {sqltype(c)}" for c in fact_cols)
        + ", PRIMARY KEY (cod_aff_form, session), "
        "FOREIGN KEY (cod_aff_form) REFERENCES formation(cod_aff_form), "
        "FOREIGN KEY (cod_uai) REFERENCES etablissement(cod_uai))"
    )
    rows = []
    rangs = []
    for y, data in sessions.items():
        for r in data:
            rows.append((r["cod_aff_form"], y, *(conv(c, r.get(c, "")) for c in fact_cols)))
            for g in (1, 2, 3):
                lib, ran = to_text(r.get(f"lib_grp{g}", "")), to_int(r.get(f"ran_grp{g}", ""))
                if lib is not None or ran is not None:
                    rangs.append((r["cod_aff_form"], y, g, lib, ran))
    cur.executemany(
        f"INSERT INTO voeux_admissions VALUES ({', '.join('?' * (len(fact_cols) + 2))})", rows
    )
    dico.append(("voeux_admissions", "cod_aff_form", "Identifiant de la formation (clé vers formation)"))
    dico.append(("voeux_admissions", "session", "Année de la session Parcoursup (2021 à 2025)"))
    for c in fact_cols:
        desc = labels[c]
        if c == "cod_uai":
            desc = "Code UAI de l'établissement pour cette session"
        elif c == "select_form":
            desc = "Sélectivité de la formation pour cette session : « formation sélective » ou « formation non sélective »"
        elif c.startswith("taux_adm_psup"):
            desc += " [renseigné uniquement en 2021]"
        elif c in ("taux_acces_ens", "part_acces_gen", "part_acces_tec", "part_acces_pro"):
            desc += " [renseigné à partir de 2022, en %]"
        dico.append(("voeux_admissions", c, desc))

    # ---- rang_dernier_appele ---------------------------------------------
    cur.execute(
        "CREATE TABLE rang_dernier_appele (cod_aff_form TEXT NOT NULL, session INTEGER NOT NULL, "
        "num_groupe INTEGER NOT NULL, libelle_groupe TEXT, rang_dernier_appele INTEGER, "
        "PRIMARY KEY (cod_aff_form, session, num_groupe), "
        "FOREIGN KEY (cod_aff_form, session) REFERENCES voeux_admissions(cod_aff_form, session))"
    )
    cur.executemany("INSERT INTO rang_dernier_appele VALUES (?, ?, ?, ?, ?)", rangs)
    dico += [
        ("rang_dernier_appele", "cod_aff_form", "Identifiant de la formation"),
        ("rang_dernier_appele", "session", "Année de la session"),
        ("rang_dernier_appele", "num_groupe", "Numéro du groupe de classement (1 à 3)"),
        ("rang_dernier_appele", "libelle_groupe", "Regroupement de candidats utilisé pour le classement (ex. « Tous les candidats », « Bacheliers généraux »)"),
        ("rang_dernier_appele", "rang_dernier_appele", "Rang du dernier candidat ayant reçu une proposition d'admission dans ce groupe"),
    ]

    # ---- offre_formation (cartographie) ----------------------------------
    carto = read_csv(CARTO)
    cur.execute(
        "CREATE TABLE offre_formation (session INTEGER NOT NULL, cod_aff_form TEXT NOT NULL, "
        "cod_uai TEXT, nom_etablissement TEXT, type_etablissement TEXT, type_formation TEXT, "
        "nom_formation TEXT, nom_court TEXT, mention_specialite TEXT, apprentissage INTEGER, "
        "internat TEXT, amenagements TEXT, infos_complementaires TEXT, region TEXT, departement TEXT, "
        "commune TEXT, latitude REAL, longitude REAL, lien_fiche TEXT, site_etablissement TEXT, "
        "PRIMARY KEY (session, cod_aff_form))"
    )
    crows = {}
    for r in carto:
        lat, lon = split_gps(r.get("etab_gps", ""))
        key = (to_int(r["annee"]), r["gta"])
        crows[key] = (
            *key, to_text(r["etab_uai"]), to_text(r["etab_nom"]), to_text(r["tc"]), to_text(r["tf"]),
            to_text(r["nm"]), to_text(r["nmc"]), to_text(r["fl"]), 1 if r["app"] else 0,
            to_text(r["int"]), to_text(r["amg"]), to_text(r["aut"]), to_text(r["region"]),
            to_text(r["departement"]), to_text(r["commune"]), lat, lon, to_text(r["fiche"]),
            to_text(r["etab_url"]),
        )
    cur.executemany(f"INSERT INTO offre_formation VALUES ({', '.join('?' * 20)})", crows.values())
    dico += [
        ("offre_formation", "session", "Session (2020 à 2026) de l'offre publiée sur la carte Parcoursup"),
        ("offre_formation", "cod_aff_form", "Code Parcoursup de la formation ; se joint à formation.cod_aff_form (pas de contrainte : l'offre inclut des formations, dont l'apprentissage, absentes des statistiques)"),
        ("offre_formation", "cod_uai", "Code UAI de l'établissement"),
        ("offre_formation", "nom_etablissement", "Nom de l'établissement"),
        ("offre_formation", "type_etablissement", "Type d'établissement : Publics, Privés, Privés en contrat avec l'Etat / EESC"),
        ("offre_formation", "type_formation", "Type(s) de formation, séparés par des virgules"),
        ("offre_formation", "nom_formation", "Nom long de la formation"),
        ("offre_formation", "nom_court", "Nom court de la formation"),
        ("offre_formation", "mention_specialite", "Mention ou spécialité"),
        ("offre_formation", "apprentissage", "1 si la formation est proposée en apprentissage, 0 sinon"),
        ("offre_formation", "internat", "Type d'internat disponible (NULL si aucun)"),
        ("offre_formation", "amenagements", "Modalités et aménagements (présentiel, distance, sportifs de haut niveau…), séparés par des virgules"),
        ("offre_formation", "infos_complementaires", "Informations complémentaires"),
        ("offre_formation", "region", "Région"),
        ("offre_formation", "departement", "Département (nom)"),
        ("offre_formation", "commune", "Commune"),
        ("offre_formation", "latitude", "Latitude de l'établissement"),
        ("offre_formation", "longitude", "Longitude de l'établissement"),
        ("offre_formation", "lien_fiche", "Lien vers la fiche formation Parcoursup"),
        ("offre_formation", "site_etablissement", "Site internet de l'établissement"),
    ]

    # ---- specialites_bac_general -----------------------------------------
    cur.execute(
        "CREATE TABLE specialites_bac_general (annee_bac INTEGER NOT NULL, doublette TEXT NOT NULL, "
        "niveau_agregation INTEGER NOT NULL, regroupement TEXT, formation TEXT NOT NULL, "
        "nb_candidats INTEGER, nb_propositions INTEGER, nb_acceptations INTEGER)"
    )
    srows = []
    for r in read_csv(SPECIALITES["2021-2024"]):
        srows.append((to_int(r["annee_du_bac"]), r["doublette"], 1, r["formation"], r["formation"],
                      to_int(r["voeux"]), to_int(r["propositions_d_admissions"]), to_int(r["acceptations"])))
    for r in read_csv(SPECIALITES["2025"]):
        niveau = to_int(r["niveau_d_agregation"])
        regroupement = to_text(r["regroupement_de_formations"])
        # En 2025, le niveau 1 porte le libellé générique « Ensemble regroupement de
        # formations » : on y met le nom du regroupement, comme en 2021-2024.
        formation = regroupement if niveau == 1 and regroupement else r["formation"]
        srows.append((to_int(r["annee_du_bac"]), r["doublette"], niveau, regroupement, formation,
                      to_int(r["voeux"]), to_int(r["propositions_d_admissions"]), to_int(r["acceptations"])))
    cur.executemany("INSERT INTO specialites_bac_general VALUES (?, ?, ?, ?, ?, ?, ?, ?)", srows)
    dico += [
        ("specialites_bac_general", "annee_bac", "Année du bac = session Parcoursup (2021 à 2025)"),
        ("specialites_bac_general", "doublette", "Couple d'enseignements de spécialité de terminale, séparés par une virgule (ex. « Mathématiques Spécialité,Physique-Chimie Spécialité »). Libellés longs et non normalisés : filtrer avec LIKE."),
        ("specialites_bac_general", "niveau_agregation", "0 = ensemble des bacheliers ; 1 = regroupement de formations ; 2 = formation détaillée (niveau 2 disponible seulement en 2025). Ne pas additionner des niveaux différents."),
        ("specialites_bac_general", "regroupement", "Regroupement de formations (ex. « BTS Production », « CPGE S »). Pas de clé vers formation : jointure seulement par libellé, approximative."),
        ("specialites_bac_general", "formation", "Libellé de la formation (niveau 2) ou du regroupement (niveau 1, identique à regroupement)"),
        ("specialites_bac_general", "nb_candidats", "Nombre de bacheliers généraux ayant confirmé au moins un vœu"),
        ("specialites_bac_general", "nb_propositions", "Nombre ayant reçu au moins une proposition d'admission"),
        ("specialites_bac_general", "nb_acceptations", "Nombre ayant accepté une proposition d'admission"),
    ]

    # ---- vue d'aide : indicateurs de sélectivité -------------------------
    cur.executescript(
        """
        CREATE VIEW v_selectivite AS
        SELECT v.session,
               v.cod_aff_form,
               f.libelle,
               f.filiere_tres_agregee,
               e.nom          AS etablissement,
               e.statut,
               e.region,
               e.academie,
               v.select_form,
               v.capa_fin     AS capacite,
               v.voe_tot      AS nb_candidats,
               v.prop_tot     AS nb_propositions,
               v.acc_tot      AS nb_admis,
               ROUND(1.0 * v.voe_tot / NULLIF(v.capa_fin, 0), 2) AS candidats_par_place,
               COALESCE(v.taux_acces_ens, v.taux_adm_psup) AS taux_acces,
               v.pct_tb + v.pct_tbf AS pct_admis_mention_tb,
               v.pct_bours    AS pct_admis_boursiers,
               v.pct_bg, v.pct_bt, v.pct_bp
        FROM voeux_admissions v
        JOIN formation f ON f.cod_aff_form = v.cod_aff_form
        LEFT JOIN etablissement e ON e.cod_uai = v.cod_uai;
        """
    )
    dico += [
        ("v_selectivite", "candidats_par_place", "voe_tot / capa_fin"),
        ("v_selectivite", "taux_acces", "Taux d'accès en % : taux_acces_ens (2022+) ou taux_adm_psup (2021). Plus il est bas, plus la formation est sélective."),
        ("v_selectivite", "pct_admis_mention_tb", "% d'admis néo-bacheliers avec mention TB ou TB avec félicitations"),
    ]

    # ---- dictionnaire ------------------------------------------------------
    cur.execute(
        "CREATE TABLE dictionnaire_colonnes (table_name TEXT NOT NULL, column_name TEXT NOT NULL, "
        "description TEXT, PRIMARY KEY (table_name, column_name))"
    )
    cur.executemany("INSERT INTO dictionnaire_colonnes VALUES (?, ?, ?)", dico)

    cur.executescript(
        """
        CREATE INDEX idx_va_session ON voeux_admissions(session);
        CREATE INDEX idx_va_uai ON voeux_admissions(cod_uai);
        CREATE INDEX idx_form_uai ON formation(cod_uai);
        CREATE INDEX idx_form_fili ON formation(filiere_tres_agregee);
        CREATE INDEX idx_offre_form ON offre_formation(cod_aff_form);
        CREATE INDEX idx_spe ON specialites_bac_general(annee_bac, niveau_agregation);
        """
    )
    con.commit()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--refresh", action="store_true", help="re-télécharger les fichiers source")
    args = ap.parse_args()

    download(args.refresh)
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = DB_PATH.with_suffix(".db.tmp")
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(tmp)
    try:
        build(con)
        con.execute("VACUUM")
    finally:
        con.close()
    tmp.replace(DB_PATH)

    con = sqlite3.connect(DB_PATH)
    for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
        print(f"{t:28s} {con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]:>8} lignes")
    con.close()
    print(f"Base créée : {DB_PATH}")


if __name__ == "__main__":
    main()
