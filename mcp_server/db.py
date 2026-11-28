"""Accès en lecture seule à la base SQLite Parcoursup.

Trois protections cumulées contre l'écriture ou les requêtes abusives :
1. ouverture de la base en mode `ro` (URI SQLite) + `PRAGMA query_only` ;
2. un *authorizer* SQLite qui n'autorise que la lecture (SELECT, fonctions, CTE) ;
3. une limite de temps d'exécution et de nombre de lignes renvoyées.
SQLite refuse par ailleurs d'exécuter plusieurs instructions en un seul appel.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "parcoursup.db"
DB_PATH = Path(os.environ.get("PARCOURSUP_DB", DEFAULT_DB))

MAX_ROWS_HARD = 1000
TIMEOUT_S = float(os.environ.get("PARCOURSUP_SQL_TIMEOUT", "10"))
_LOCK = threading.Lock()  # une seule requête à la fois sur la connexion partagée

_ALLOWED_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    getattr(sqlite3, "SQLITE_RECURSIVE", 33),
}
# PRAGMA en lecture utiles à l'introspection ; une affectation (PRAGMA x = y) reste refusée.
_ALLOWED_PRAGMAS = {"table_info", "table_xinfo", "foreign_key_list", "index_list", "index_info"}


class SQLError(Exception):
    """Erreur renvoyée à l'appelant (requête refusée ou invalide)."""


def _authorizer(action, arg1, arg2, dbname, source):
    if action in _ALLOWED_ACTIONS:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA and arg1 in _ALLOWED_PRAGMAS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def connect(restricted: bool = True) -> sqlite3.Connection:
    """Ouvre la base en lecture seule. `restricted=False` n'est utilisé qu'en interne,
    pour lire le schéma au démarrage (sqlite_master, COUNT)."""
    if not DB_PATH.exists():
        raise SQLError(
            f"Base introuvable : {DB_PATH}. Lancez d'abord `python scripts/build_db.py`."
        )
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, check_same_thread=False)
    con.execute("PRAGMA query_only = ON")
    if restricted:
        con.set_authorizer(_authorizer)
    return con


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[list]
    truncated: bool
    duration_ms: int

    def as_dict(self) -> dict:
        return {
            "colonnes": self.columns,
            "lignes": self.rows,
            "nb_lignes": len(self.rows),
            "tronque": self.truncated,
            "duree_ms": self.duration_ms,
        }


def run_query(con: sqlite3.Connection, sql: str, max_rows: int = 200) -> QueryResult:
    sql = sql.strip().rstrip(";").strip()
    if not sql:
        raise SQLError("Requête vide.")
    max_rows = max(1, min(int(max_rows), MAX_ROWS_HARD))

    with _LOCK:
        return _run_locked(con, sql, max_rows)


def _run_locked(con: sqlite3.Connection, sql: str, max_rows: int) -> QueryResult:
    deadline = time.monotonic() + TIMEOUT_S
    con.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)
    start = time.monotonic()
    try:
        cur = con.execute(sql)
        if cur.description is None:
            raise SQLError("Seules les requêtes de lecture (SELECT / WITH) sont autorisées.")
        columns = [d[0] for d in cur.description]
        fetched = cur.fetchmany(max_rows + 1)
    except sqlite3.DatabaseError as exc:
        msg = str(exc)
        if "interrupted" in msg:
            msg = f"Requête interrompue : durée supérieure à {TIMEOUT_S:.0f} s."
        elif "not authorized" in msg or "prohibited" in msg:
            msg = "Requête refusée : seules les lectures (SELECT / WITH) sont autorisées."
        raise SQLError(msg) from exc
    except sqlite3.ProgrammingError as exc:  # ex. plusieurs instructions
        raise SQLError(str(exc)) from exc
    finally:
        con.set_progress_handler(None, 0)

    truncated = len(fetched) > max_rows
    return QueryResult(
        columns=columns,
        rows=[list(r) for r in fetched[:max_rows]],
        truncated=truncated,
        duration_ms=int((time.monotonic() - start) * 1000),
    )


@dataclass
class Schema:
    """Description textuelle du schéma, construite une fois au démarrage."""

    tables: dict[str, dict] = field(default_factory=dict)

    @classmethod
    def load(cls, con: sqlite3.Connection) -> "Schema":
        desc: dict[tuple[str, str], str] = {
            (t, c): d
            for t, c, d in con.execute(
                "SELECT table_name, column_name, description FROM dictionnaire_colonnes"
            )
        }
        tables: dict[str, dict] = {}
        for name, kind, sql in con.execute(
            "SELECT name, type, sql FROM sqlite_master WHERE type IN ('table','view') "
            "AND name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ):
            cols = [
                {"nom": r[1], "type": r[2] or "", "description": desc.get((name, r[1]), "")}
                for r in con.execute(f"PRAGMA table_info('{name}')")
            ]
            fks = [
                f"{r[3]} -> {r[2]}.{r[4]}"
                for r in con.execute(f"PRAGMA foreign_key_list('{name}')")
            ] if kind == "table" else []
            count = con.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
            tables[name] = {"type": kind, "nb_lignes": count, "colonnes": cols, "cles_etrangeres": fks}
        return cls(tables)

    def as_text(self, only: list[str] | None = None) -> str:
        out = []
        for name, t in self.tables.items():
            if only and name not in only:
                continue
            out.append(f"## {t['type'].upper()} {name}  ({t['nb_lignes']} lignes)")
            for c in t["colonnes"]:
                d = f" -- {c['description']}" if c["description"] else ""
                out.append(f"- {c['nom']} {c['type']}{d}")
            for fk in t["cles_etrangeres"]:
                out.append(f"  FK: {fk}")
            out.append("")
        return "\n".join(out)
