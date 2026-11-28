"""Option B : génération du SQL par le serveur, via l'API Anthropic.

Le modèle reçoit le schéma documenté (mis en cache côté API) et la question ;
il renvoie un objet JSON {sql, explication, hypotheses} contraint par un schéma.
Si la requête échoue à l'exécution, l'erreur lui est renvoyée pour une correction
(nombre d'essais limité).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass

import anthropic

MODEL = os.environ.get("PARCOURSUP_LLM_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("PARCOURSUP_LLM_EFFORT", "medium")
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
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int


class TextToSQL:
    def __init__(self, schema_text: str):
        self.system = [
            {
                "type": "text",
                "text": SYSTEM_PROMPT.format(schema=schema_text),
                "cache_control": {"type": "ephemeral"},
            }
        ]
        self._client: anthropic.Anthropic | None = None

    @property
    def client(self) -> anthropic.Anthropic:
        if self._client is None:
            self._client = anthropic.Anthropic()
        return self._client

    def generate(self, messages: list[dict]) -> Generation:
        try:
            response = self.client.beta.messages.create(
                model=MODEL,
                max_tokens=16000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                system=self.system,
                messages=messages,
                output_config={
                    "effort": EFFORT,
                    "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA},
                },
            )
        except anthropic.AuthenticationError as exc:
            raise GenerationError(
                "Authentification Anthropic impossible : définissez ANTHROPIC_API_KEY "
                "dans l'environnement du serveur MCP."
            ) from exc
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

        usage = response.usage
        return Generation(
            sql=data["sql"].strip(),
            explication=data["explication"],
            hypotheses=list(data.get("hypotheses", [])),
            model=response.model,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_tokens=getattr(usage, "cache_read_input_tokens", 0) or 0,
        )
