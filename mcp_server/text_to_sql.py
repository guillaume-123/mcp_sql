"""Option B : génération du SQL par le serveur, avec un modèle Claude.

Deux moteurs, au choix (variable PARCOURSUP_LLM_BACKEND) :
- « claude-cli » : appelle Claude Code en mode non interactif (`claude -p`), connecté
  à l'abonnement Claude de l'utilisateur. Aucune clé API nécessaire ; la consommation
  est imputée aux quotas de l'abonnement.
- « api » : appelle l'API Anthropic (ANTHROPIC_API_KEY requise, usage facturé).
- « auto » (défaut) : « api » si ANTHROPIC_API_KEY est définie, sinon « claude-cli ».

Dans les deux cas, le modèle reçoit le schéma documenté et la question, et renvoie un
objet JSON {sql, explication, hypotheses} contraint par un schéma. Si la requête échoue
à l'exécution, les essais précédents et leurs erreurs lui sont renvoyés pour correction.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass

MODEL = os.environ.get("PARCOURSUP_LLM_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("PARCOURSUP_LLM_EFFORT", "medium")
BACKEND = os.environ.get("PARCOURSUP_LLM_BACKEND", "auto")
CLI_TIMEOUT_S = float(os.environ.get("PARCOURSUP_CLI_TIMEOUT", "300"))
MAX_ATTEMPTS = 2

SYSTEM_PROMPT = """Tu traduis des questions en français sur les données Parcoursup en une requête SQLite.

Règles :
- Une seule requête de lecture (SELECT ou WITH ... SELECT), dialecte SQLite.
- N'utilise que les tables, vues et colonnes du schéma ci-dessous.
- Préfère la vue v_selectivite pour les questions de sélectivité, et joins voeux_admissions / formation / etablissement pour le reste.
- Filtre la session quand la question porte sur une année ; sans précision, utilise la session la plus récente (2025) et dis-le dans les hypothèses.
- Les filtres sur du texte libre (intitulés, noms) se font avec LIKE et des jokers, insensibles à la casse (LIKE l'est en SQLite pour l'ASCII).
- Pour les classements, ajoute ORDER BY et une LIMIT raisonnable (20 par défaut). Évite de renvoyer des milliers de lignes.
- Les colonnes pct_* et taux_* sont déjà en pourcentage (0-100).
- Écarte les formations à faible effectif (ex. capa_fin < 10) quand un classement par taux serait faussé, et signale-le.
- Si la question ne peut pas être traitée avec ces données, renvoie sql vide et explique pourquoi.

Schéma de la base :

{schema}"""

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "sql": {"type": "string", "description": "Requête SQLite, ou chaîne vide si impossible"},
        "explication": {"type": "string", "description": "Ce que calcule la requête, en une ou deux phrases"},
        "hypotheses": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Interprétations ou choix faits (année, filtres, seuils)",
        },
    },
    "required": ["sql", "explication", "hypotheses"],
    "additionalProperties": False,
}


class GenerationError(Exception):
    pass


@dataclass
class Generation:
    sql: str
    explication: str
    hypotheses: list[str]
    model: str
    backend: str
    usage: dict
    cout_equivalent_api_usd: float | None = None


def _user_prompt(question: str, essais: list[dict]) -> str:
    """Question, suivie des essais ratés à corriger (format commun aux deux moteurs)."""
    if not essais:
        return question
    lines = [f"Question : {question}", "", "Tes essais précédents ont échoué :"]
    for e in essais:
        lines += [f"- Requête : {e['sql']}", f"  Erreur : {e['erreur']}"]
    lines.append("Corrige la requête en respectant le schéma.")
    return "\n".join(lines)


def _parse_output(data: dict) -> tuple[str, str, list[str]]:
    try:
        return data["sql"].strip(), data["explication"], list(data.get("hypotheses", []))
    except (KeyError, AttributeError, TypeError) as exc:
        raise GenerationError(f"Réponse du modèle mal formée : {str(data)[:200]}") from exc


# --------------------------------------------------------------------------- #
# Moteur « api » : API Anthropic
# --------------------------------------------------------------------------- #
class _ApiBackend:
    name = "api"

    def __init__(self, system_text: str):
        import anthropic

        self._anthropic = anthropic
        self.client = anthropic.Anthropic()
        self.system = [{"type": "text", "text": system_text, "cache_control": {"type": "ephemeral"}}]

    def generate(self, question: str, essais: list[dict]) -> Generation:
        anthropic = self._anthropic
        try:
            response = self.client.beta.messages.create(
                model=MODEL,
                max_tokens=16000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                system=self.system,
                messages=[{"role": "user", "content": _user_prompt(question, essais)}],
                output_config={
                    "effort": EFFORT,
                    "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA},
                },
            )
        except anthropic.AuthenticationError as exc:
            raise GenerationError("Authentification Anthropic impossible : vérifiez ANTHROPIC_API_KEY.") from exc
        except anthropic.RateLimitError as exc:
            raise GenerationError("Limite de débit de l'API Anthropic atteinte, réessayez plus tard.") from exc
        except anthropic.APIStatusError as exc:
            raise GenerationError(f"Erreur de l'API Anthropic ({exc.status_code}) : {exc.message}") from exc
        except anthropic.APIConnectionError as exc:
            raise GenerationError(f"API Anthropic injoignable : {exc}") from exc

        if response.stop_reason == "refusal":
            raise GenerationError("Le modèle a refusé de répondre à cette question.")
        if response.stop_reason == "max_tokens":
            raise GenerationError("Réponse du modèle tronquée (max_tokens atteint).")
        text = next((b.text for b in response.content if b.type == "text"), None)
        if text is None:
            raise GenerationError("Réponse du modèle sans contenu texte.")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise GenerationError(f"Réponse du modèle non JSON : {text[:200]}") from exc
        sql, expl, hyp = _parse_output(data)
        u = response.usage
        return Generation(sql, expl, hyp, response.model, self.name, {
            "input_tokens": u.input_tokens,
            "output_tokens": u.output_tokens,
            "cache_read_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
            "cache_write_tokens": getattr(u, "cache_creation_input_tokens", 0) or 0,
        })


# --------------------------------------------------------------------------- #
# Moteur « claude-cli » : Claude Code non interactif, sur l'abonnement
# --------------------------------------------------------------------------- #
class _ClaudeCliBackend:
    name = "claude-cli"

    def __init__(self, system_text: str):
        self.exe = shutil.which("claude")
        if self.exe is None:
            raise GenerationError(
                "Commande `claude` introuvable : installez Claude Code et connectez-vous "
                "(`claude` puis /login), ou définissez ANTHROPIC_API_KEY."
            )
        self.system_text = system_text
        # Répertoire vide : évite que Claude Code charge un CLAUDE.md ou des réglages de projet.
        self.workdir = tempfile.mkdtemp(prefix="parcoursup-t2s-")

    def generate(self, question: str, essais: list[dict]) -> Generation:
        cmd = [
            self.exe, "-p", _user_prompt(question, essais),
            "--system-prompt", self.system_text,
            "--tools", "",                     # aucun outil intégré (ni Bash, ni fichiers)
            "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',  # aucun serveur MCP
            "--no-session-persistence",
            "--output-format", "json",
            "--json-schema", json.dumps(OUTPUT_SCHEMA),
            "--model", MODEL,
            "--effort", EFFORT,
        ]
        env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
        try:
            proc = subprocess.run(
                cmd, cwd=self.workdir, env=env, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=CLI_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired as exc:
            raise GenerationError(f"Claude Code n'a pas répondu en {CLI_TIMEOUT_S:.0f} s.") from exc
        try:
            out = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            detail = (proc.stderr or proc.stdout).strip()[-400:]
            raise GenerationError(f"Sortie de Claude Code illisible (code {proc.returncode}) : {detail}") from exc
        if out.get("is_error") or out.get("subtype") != "success":
            raise GenerationError(
                f"Claude Code a échoué ({out.get('subtype')}, {out.get('api_error_status')}) : "
                f"{str(out.get('result'))[:300]}"
            )
        data = out.get("structured_output")
        if data is None:
            raise GenerationError(f"Claude Code n'a pas renvoyé de sortie structurée : {str(out.get('result'))[:300]}")
        sql, expl, hyp = _parse_output(data)
        u = out.get("usage", {})
        models = list(out.get("modelUsage", {}).keys())
        return Generation(
            sql, expl, hyp, models[0] if models else MODEL, self.name,
            {
                "input_tokens": u.get("input_tokens", 0),
                "output_tokens": u.get("output_tokens", 0),
                "cache_read_tokens": u.get("cache_read_input_tokens", 0),
                "cache_write_tokens": u.get("cache_creation_input_tokens", 0),
            },
            # Prix public équivalent calculé par Claude Code ; non facturé sur un abonnement.
            cout_equivalent_api_usd=out.get("total_cost_usd"),
        )


# --------------------------------------------------------------------------- #
class TextToSQL:
    def __init__(self, schema_text: str):
        self.system_text = SYSTEM_PROMPT.format(schema=schema_text)
        self._backend = None

    @property
    def backend_name(self) -> str:
        if BACKEND == "auto":
            return "api" if os.environ.get("ANTHROPIC_API_KEY") else "claude-cli"
        return BACKEND

    def _get_backend(self):
        if self._backend is None:
            name = self.backend_name
            if name == "api":
                self._backend = _ApiBackend(self.system_text)
            elif name == "claude-cli":
                self._backend = _ClaudeCliBackend(self.system_text)
            else:
                raise GenerationError(f"PARCOURSUP_LLM_BACKEND inconnu : {name!r} (api, claude-cli ou auto).")
        return self._backend

    def generate(self, question: str, essais: list[dict]) -> Generation:
        return self._get_backend().generate(question, essais)
