"""Serveur MCP « parcoursup-sql » (option C).

Outils exposés :
- decrire_schema      : schéma documenté de la base (tables, colonnes, descriptions).
- executer_sql        : option A, le client écrit le SQL, le serveur l'exécute.
- poser_question      : option B, le serveur génère le SQL avec Claude puis l'exécute.

Lancement (stdio) : python -m mcp_server
"""

from __future__ import annotations

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from .db import Schema, SQLError, connect, run_query
from .text_to_sql import MAX_ATTEMPTS, GenerationError, TextToSQL

INSTRUCTIONS = """Base SQLite des statistiques Parcoursup 2021-2025 (formations, vœux, admissions, sélectivité).
Deux façons d'interroger la base :
- executer_sql : vous écrivez vous-même la requête SQLite (appelez decrire_schema avant).
- poser_question : vous transmettez la question en langage naturel ; le serveur génère le SQL avec son propre modèle.
Utilisez l'outil que l'utilisateur demande ; à défaut, executer_sql."""

mcp = MCPServer(name="parcoursup-sql", instructions=INSTRUCTIONS)

_con = None
_schema: Schema | None = None
_t2s: TextToSQL | None = None


def _state():
    global _con, _schema, _t2s
    if _con is None:
        boot = connect(restricted=False)
        try:
            _schema = Schema.load(boot)
        finally:
            boot.close()
        _con = connect()
        _t2s = TextToSQL(_schema.as_text())
    return _con, _schema, _t2s


READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True)


@mcp.tool(annotations=READ_ONLY)
def decrire_schema(tables: list[str] | None = None) -> str:
    """Renvoie le schéma de la base Parcoursup : tables, vues, colonnes, types,
    descriptions et clés étrangères. `tables` limite la sortie à certaines tables
    (toutes par défaut)."""
    try:
        _, schema, _ = _state()
    except SQLError as exc:
        return f"Erreur : {exc}"
    return schema.as_text(tables)


@mcp.tool(annotations=READ_ONLY)
def executer_sql(sql: str, max_lignes: int = 200) -> dict:
    """Exécute une requête SQLite en lecture seule (SELECT ou WITH) sur la base
    Parcoursup et renvoie colonnes et lignes. `max_lignes` (1-1000, 200 par défaut)
    limite le nombre de lignes renvoyées ; `tronque` indique s'il y en avait plus."""
    try:
        con, _, _ = _state()
        return {"sql": sql, **run_query(con, sql, max_lignes).as_dict()}
    except SQLError as exc:
        return {"sql": sql, "erreur": str(exc)}


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True))
async def poser_question(question: str, max_lignes: int = 200) -> dict:
    """Répond à une question en langage naturel sur Parcoursup : le serveur génère
    lui-même la requête SQL avec un modèle Claude, l'exécute et renvoie le SQL,
    son explication, les hypothèses retenues et le résultat. Une requête qui échoue
    est corrigée automatiquement une fois."""
    try:
        con, _, t2s = _state()
    except SQLError as exc:
        return {"question": question, "erreur": str(exc)}

    messages: list[dict] = [{"role": "user", "content": question}]
    essais = []
    usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0}
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            gen = await anyio.to_thread.run_sync(t2s.generate, messages)
        except GenerationError as exc:
            return {"question": question, "erreur": str(exc), "essais": essais}
        usage["input_tokens"] += gen.input_tokens
        usage["output_tokens"] += gen.output_tokens
        usage["cache_read_tokens"] += gen.cache_read_tokens
        base = {
            "question": question,
            "sql": gen.sql,
            "explication": gen.explication,
            "hypotheses": gen.hypotheses,
            "modele": gen.model,
            "usage": usage,
        }
        if not gen.sql:
            return {**base, "resultat": None, "essais": essais}
        try:
            result = run_query(con, gen.sql, max_lignes)
            return {**base, "resultat": result.as_dict(), "essais": essais}
        except SQLError as exc:
            essais.append({"sql": gen.sql, "erreur": str(exc)})
            if attempt == MAX_ATTEMPTS:
                return {**base, "erreur": str(exc), "essais": essais}
            messages += [
                {"role": "assistant", "content": f'{{"sql": {gen.sql!r}}}'},
                {
                    "role": "user",
                    "content": f"Cette requête a échoué avec l'erreur : {exc}. "
                    "Corrige-la en respectant le schéma.",
                },
            ]
    raise AssertionError("unreachable")


def main() -> None:
    mcp.run("stdio")


if __name__ == "__main__":
    main()
