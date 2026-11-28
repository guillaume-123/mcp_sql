#!/usr/bin/env python3
"""Compare les options A et B du serveur MCP sur les questions de eval/questions.json.

- Option A : un agent Claude reçoit les outils MCP `decrire_schema` et `executer_sql`
  (exposés par le serveur, appelés via un vrai client MCP) et écrit lui-même le SQL.
  Le résultat retenu est celui du dernier `executer_sql` réussi.
- Option B : l'outil MCP `poser_question` génère et exécute le SQL côté serveur.

Chaque résultat est comparé à celui de la requête de référence, colonne par colonne
(noms de colonnes ignorés, tolérance numérique), ce qui accepte des formulations SQL
différentes tant que les valeurs sont les mêmes.

Usage :
    python eval/run_eval.py --mode b            # option B seule
    python eval/run_eval.py --mode both         # A et B
    python eval/run_eval.py --dry-run           # vérifie la chaîne sans appel à l'API
    python eval/run_eval.py --only q01_filieres_2025 q09_pass_evolution_taux

Chaque appel réel à l'API Anthropic est facturé (ANTHROPIC_API_KEY requise).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import anyio
from mcp import Client, StdioServerParameters

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from mcp_server.db import connect, run_query  # noqa: E402

MODEL = os.environ.get("PARCOURSUP_LLM_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("PARCOURSUP_LLM_EFFORT", "medium")
MAX_TURNS_A = 10
# Tarifs indicatifs Claude Opus 5.5, en $ par million de tokens (à ajuster si le modèle change).
PRICE = {"input": 4.0, "output": 20.0, "cache_read": 0.2, "cache_write": 5.0}

AGENT_SYSTEM = (
    "Tu réponds à des questions sur une base SQLite Parcoursup à l'aide des outils fournis. "
    "Consulte le schéma avec decrire_schema, puis exécute ta requête avec executer_sql. "
    "La dernière requête exécutée doit être celle qui répond à la question. "
    "Si les données ne permettent pas de répondre, dis-le sans exécuter de requête de réponse. "
    "Termine par une réponse courte en français."
)


# --------------------------------------------------------------------------- #
# Comparaison des résultats
# --------------------------------------------------------------------------- #
def _close(a, b) -> bool:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) <= max(0.11, 0.005 * abs(a))
    return str(a).strip() == str(b).strip()


def _sort_key(v):
    return (0, float(v), "") if isinstance(v, (int, float)) else (1, 0.0, str(v))


def compare(ref: dict, cand: dict | None, ordered: bool, keys: list[str] | None = None) -> tuple[bool, str]:
    if cand is None:
        return False, "aucun résultat"
    ref_rows, cand_rows = ref["lignes"], cand["lignes"]
    if len(ref_rows) != len(cand_rows):
        return False, f"{len(cand_rows)} lignes au lieu de {len(ref_rows)}"
    if not ref_rows:
        return True, "vide des deux côtés"
    ncand = len(cand_rows[0])
    for j, name in enumerate(ref["colonnes"]):
        if keys and name not in keys:
            continue
        ref_col = [r[j] for r in ref_rows]
        found = False
        for k in range(ncand):
            cand_col = [r[k] for r in cand_rows]
            a, b = (ref_col, cand_col) if ordered else (
                sorted(ref_col, key=_sort_key), sorted(cand_col, key=_sort_key))
            if all(_close(x, y) for x, y in zip(a, b)):
                found = True
                break
        if not found:
            return False, f"colonne de référence « {name} » introuvable dans le résultat"
    return True, "identique"


# --------------------------------------------------------------------------- #
# Exécution des options
# --------------------------------------------------------------------------- #
def payload(res):
    if res.structured_content is not None:
        return res.structured_content.get("result", res.structured_content)
    text = res.content[0].text
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _add_usage(total: dict, usage) -> None:
    total["input_tokens"] += usage.input_tokens
    total["output_tokens"] += usage.output_tokens
    total["cache_read_tokens"] += getattr(usage, "cache_read_input_tokens", 0) or 0
    total["cache_write_tokens"] += getattr(usage, "cache_creation_input_tokens", 0) or 0


def cost(u: dict) -> float:
    return (
        u.get("input_tokens", 0) * PRICE["input"]
        + u.get("output_tokens", 0) * PRICE["output"]
        + u.get("cache_read_tokens", 0) * PRICE["cache_read"]
        + u.get("cache_write_tokens", 0) * PRICE["cache_write"]
    ) / 1e6


async def run_b(client: Client, question: str) -> dict:
    r = payload(await client.call_tool("poser_question", {"question": question}))
    if not isinstance(r, dict):
        return {"erreur": str(r)}
    return {
        "sql": r.get("sql"),
        "resultat": r.get("resultat"),
        "erreur": r.get("erreur"),
        "reponse": r.get("explication"),
        "usage": {**{"cache_write_tokens": 0}, **r.get("usage", {})},
        "nb_appels_api": 1 + len(r.get("essais", [])),
        "nb_sql": 1 + len(r.get("essais", [])) if r.get("sql") else 0,
    }


async def run_a(client: Client, anthropic_client, tools: list[dict], question: str) -> dict:
    import anthropic

    messages: list = [{"role": "user", "content": question}]
    usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}
    last_ok = None
    last_sql = None
    nb_sql = 0
    final_text = ""
    for turn in range(1, MAX_TURNS_A + 1):
        try:
            response = await anyio.to_thread.run_sync(lambda: anthropic_client.beta.messages.create(
                model=MODEL,
                max_tokens=16000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                system=[{"type": "text", "text": AGENT_SYSTEM}],
                tools=tools,
                cache_control={"type": "ephemeral"},
                output_config={"effort": EFFORT},
                messages=messages,
            ))
        except anthropic.APIError as exc:
            return {"erreur": f"API : {exc}", "usage": usage, "nb_appels_api": turn, "nb_sql": nb_sql}
        _add_usage(usage, response.usage)
        messages.append({"role": "assistant", "content": response.content})
        if response.stop_reason == "refusal":
            return {"erreur": "refus du modèle", "usage": usage, "nb_appels_api": turn, "nb_sql": nb_sql}
        tool_uses = [b for b in response.content if b.type == "tool_use"]
        final_text = "\n".join(b.text for b in response.content if b.type == "text")
        if response.stop_reason != "tool_use" or not tool_uses:
            break
        results = []
        for tu in tool_uses:
            r = payload(await client.call_tool(tu.name, dict(tu.input)))
            if tu.name == "executer_sql":
                nb_sql += 1
                if isinstance(r, dict) and "erreur" not in r:
                    last_ok, last_sql = r, r.get("sql")
            results.append({
                "type": "tool_result",
                "tool_use_id": tu.id,
                "content": r if isinstance(r, str) else json.dumps(r, ensure_ascii=False),
                **({"is_error": True} if isinstance(r, dict) and "erreur" in r else {}),
            })
        messages.append({"role": "user", "content": results})
    return {
        "sql": last_sql,
        "resultat": last_ok,
        "reponse": final_text,
        "usage": usage,
        "nb_appels_api": turn,
        "nb_sql": nb_sql,
    }


# --------------------------------------------------------------------------- #
def score(q: dict, ref: dict | None, out: dict) -> tuple[bool | None, str]:
    if q["sql_reference"] is None:
        if out.get("sql") in (None, ""):
            return True, "aucune requête : réponse attendue"
        return None, "requête exécutée sur une question hors périmètre : à vérifier à la main"
    if out.get("erreur"):
        return False, out["erreur"]
    return compare(ref, out.get("resultat"), q.get("ordre_compte", False), q.get("colonnes_cles"))


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", choices=["a", "b", "both"], default="both")
    ap.add_argument("--only", nargs="*", help="identifiants de questions à exécuter")
    ap.add_argument("--dry-run", action="store_true", help="utilise la requête de référence comme candidate")
    args = ap.parse_args()

    questions = json.loads((ROOT / "eval" / "questions.json").read_text(encoding="utf-8"))
    if args.only:
        questions = [q for q in questions if q["id"] in args.only]
    modes = ["a", "b"] if args.mode == "both" else [args.mode]

    con = connect()
    refs = {q["id"]: run_query(con, q["sql_reference"], 1000).as_dict() if q["sql_reference"] else None
            for q in questions}

    anthropic_client = None
    if not args.dry_run:
        if not os.environ.get("ANTHROPIC_API_KEY"):
            print("ANTHROPIC_API_KEY absente : utilisez --dry-run ou définissez la clé.", file=sys.stderr)
            return 2
        import anthropic
        anthropic_client = anthropic.Anthropic()

    params = StdioServerParameters(command=sys.executable, args=["-m", "mcp_server"], cwd=str(ROOT))
    rows = []
    async with Client(params) as client:
        listed = await client.list_tools()
        tools_a = [
            {"name": t.name, "description": t.description or "", "input_schema": t.input_schema}
            for t in listed.tools if t.name in ("decrire_schema", "executer_sql")
        ]
        for q in questions:
            for mode in modes:
                t0 = time.monotonic()
                if args.dry_run:
                    out = {"sql": q["sql_reference"], "resultat": refs[q["id"]],
                           "usage": {}, "nb_appels_api": 0, "nb_sql": 1 if q["sql_reference"] else 0}
                elif mode == "b":
                    out = await run_b(client, q["question"])
                else:
                    out = await run_a(client, anthropic_client, tools_a, q["question"])
                out["duree_s"] = round(time.monotonic() - t0, 1)
                ok, detail = score(q, refs[q["id"]], out)
                out.update(id=q["id"], mode=mode.upper(), correct=ok, detail=detail, cout_usd=round(cost(out.get("usage", {})), 4))
                rows.append(out)
                mark = {True: "OK ", False: "KO ", None: "?? "}[ok]
                print(f"{mark} {mode.upper()} {q['id']:34s} {out['duree_s']:6.1f}s ${out['cout_usd']:.4f}  {detail}", flush=True)

    print("\n| Option | Correctes | À vérifier | Durée moy. (s) | Coût total ($) | Appels API moy. |")
    print("|---|---|---|---|---|---|")
    for mode in modes:
        rs = [r for r in rows if r["mode"] == mode.upper()]
        n = len(rs)
        print(f"| {mode.upper()} | {sum(r['correct'] is True for r in rs)}/{n} | {sum(r['correct'] is None for r in rs)} "
              f"| {sum(r['duree_s'] for r in rs) / n:.1f} | {sum(r['cout_usd'] for r in rs):.3f} "
              f"| {sum(r['nb_appels_api'] for r in rs) / n:.1f} |")

    out_dir = ROOT / "eval" / "results"
    out_dir.mkdir(exist_ok=True)
    path = out_dir / f"{datetime.now():%Y%m%d-%H%M%S}{'-dry' if args.dry_run else ''}.json"
    path.write_text(json.dumps({"modele": MODEL, "effort": EFFORT, "resultats": rows},
                               ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(f"\nDétail : {path.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(anyio.run(main))
