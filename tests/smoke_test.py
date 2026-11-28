"""Test de bout en bout : lance le serveur en stdio et appelle ses outils.

    python tests/smoke_test.py            # options A + sécurité
    python tests/smoke_test.py --llm      # ajoute l'option B (API si ANTHROPIC_API_KEY, sinon Claude Code)
"""
import json
import os
import sys
from pathlib import Path

import anyio
from mcp import Client, StdioServerParameters

ROOT = Path(__file__).resolve().parent.parent


def payload(res):
    if res.structured_content is not None:
        return res.structured_content.get("result", res.structured_content)
    text = res.content[0].text
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


async def main(llm: bool) -> int:
    params = StdioServerParameters(command=sys.executable, args=["-m", "mcp_server"], cwd=str(ROOT),
                                    env=dict(os.environ))
    failures = 0
    async with Client(params) as c:
        tools = await c.list_tools()
        print("Outils :", [t.name for t in tools.tools])

        schema = payload(await c.call_tool("decrire_schema", {"tables": ["v_selectivite"]}))
        print(schema[:300], "...\n")

        ok = payload(await c.call_tool("executer_sql", {
            "sql": "SELECT filiere_tres_agregee, COUNT(*) n, ROUND(AVG(taux_acces),1) taux "
                   "FROM v_selectivite WHERE session = 2025 GROUP BY 1 ORDER BY taux LIMIT 3"}))
        print("SELECT :", json.dumps(ok, ensure_ascii=False))
        failures += "erreur" in ok

        for bad in [
            "DELETE FROM formation",
            "DROP TABLE formation",
            "SELECT 1; DELETE FROM formation",
            "ATTACH DATABASE '/tmp/x.db' AS x",
            "PRAGMA query_only = OFF",
            "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM r) SELECT count(*) FROM r",
        ]:
            r = payload(await c.call_tool("executer_sql", {"sql": bad}))
            refused = "erreur" in r
            print(f"{'REFUSÉ ' if refused else 'ACCEPTÉ'} {bad[:60]!r} -> {r.get('erreur')}")
            failures += not refused

        trunc = payload(await c.call_tool("executer_sql", {"sql": "SELECT * FROM formation", "max_lignes": 5}))
        print("Troncature :", trunc["nb_lignes"], trunc["tronque"])
        failures += not trunc["tronque"]

        if llm:
            q = payload(await c.call_tool("poser_question", {
                "question": "Quelles sont les 5 licences les plus demandées en 2025, en nombre de candidats par place ?"}))
            print(json.dumps(q, ensure_ascii=False, indent=1)[:2500])
            failures += "erreur" in q
    print("\nÉchecs :", failures)
    return failures


if __name__ == "__main__":
    sys.exit(1 if anyio.run(main, "--llm" in sys.argv) else 0)
