"""
Task 2: sql_generation

Input:  context.question, context.schema, context.dialect,
        context.correction_feedback (from earlier rejected attempts)
Output: context.generated_sql, context.sql_explanation

The LLM is asked for a JSON object. Parsing is deliberately forgiving
(code fences, reasoning tags, surrounding prose) because smaller models
often wrap their answer. An unusable response is a CorrectableTaskError,
so the runner's correction loop asks again with feedback.
"""

import json
import re
from datetime import date

from app.services.llm_service import (
    LLMRequestError,
    LLMTransientError,
    get_llm_service,
)
from app.workflows.context import TextToSQLContext
from app.workflows.exceptions import (
    CorrectableTaskError,
    FatalTaskError,
    RetryableTaskError,
)

DIALECT_NOTES = {
    "sqlite": [
        "BOOLEAN columns store 1 for true and 0 for false.",
        "DATE columns store ISO-8601 text (YYYY-MM-DD); use date(), "
        "strftime() and julianday() for date arithmetic.",
        "Use || for string concatenation.",
    ],
}

SYSTEM_PROMPT = """\
You are an expert {dialect} data analyst. Translate the user's question \
into a single SQL query over the database schema below.

Rules:
- Use only tables and columns that appear in the schema.
- Write exactly one read-only query: a SELECT statement, optionally with \
CTEs (WITH ...). Never write INSERT, UPDATE, DELETE, DROP or any other \
statement that modifies data or schema.
- Use {dialect} syntax and functions.
- When filtering on a column whose values are listed in the schema, use \
those values exactly as written.
- Give result columns readable aliases.
- Today's date is {today}.
{dialect_notes}
If the question cannot be answered with this schema, set "sql" to null \
and say why in "explanation".

Respond with only a JSON object, no other text:
{{"sql": "<the query>", "explanation": "<one or two sentences describing what the query returns>"}}

Schema:
{schema}
"""

PARSE_FEEDBACK = (
    "Your previous response could not be parsed. Respond with only a JSON "
    'object of the form {"sql": "...", "explanation": "..."}.'
)


class UnparseableResponse(ValueError):
    pass


class UnanswerableQuestion(ValueError):
    pass


# --------------------------------------------------
# Prompt
# --------------------------------------------------

def build_messages(context: TextToSQLContext) -> list[dict[str, str]]:
    notes = DIALECT_NOTES.get(context.dialect, [])

    system = SYSTEM_PROMPT.format(
        dialect=context.dialect,
        today=date.today().isoformat(),
        dialect_notes="".join(f"- {note}\n" for note in notes),
        schema=context.schema.to_prompt(),
    )

    user = f"Question: {context.question}"

    if context.correction_feedback:
        attempts = "\n\n".join(
            f"Attempt {i}:\n{feedback}"
            for i, feedback in enumerate(context.correction_feedback, start=1)
        )
        user += (
            "\n\nYour previous attempts were rejected:\n\n"
            f"{attempts}\n\n"
            "Write a corrected query that avoids these problems."
        )

    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


# --------------------------------------------------
# Response parsing
# --------------------------------------------------

_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE = re.compile(r"```(?:json|sql)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)
_SQL_FENCE = re.compile(r"```sql\s*(.*?)```", re.DOTALL | re.IGNORECASE)


def parse_response(content: str) -> tuple[str, str]:
    """Extract (sql, explanation) from the model's reply.

    Raises UnanswerableQuestion if the model says the schema can't answer
    the question, UnparseableResponse if no SQL can be found.
    """
    text = _THINK_BLOCK.sub("", content).strip()

    data = _extract_json(text)

    if data is not None:
        sql = data.get("sql")
        explanation = str(data.get("explanation") or "").strip()

        if sql is None or (isinstance(sql, str) and not sql.strip()):
            if explanation:
                raise UnanswerableQuestion(explanation)
            raise UnparseableResponse("JSON response has no SQL")

        if not isinstance(sql, str):
            raise UnparseableResponse("'sql' must be a string")

        return _normalize_sql(sql), explanation

    # Fallback: a bare ```sql block without JSON
    match = _SQL_FENCE.search(text)
    if match and match.group(1).strip():
        return _normalize_sql(match.group(1)), ""

    raise UnparseableResponse("No JSON object or SQL block in response")


def _extract_json(text: str) -> dict | None:
    candidates = [text]

    fenced = _FENCE.search(text)
    if fenced:
        candidates.append(fenced.group(1))

    # Prose around the object: take the outermost {...}
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        candidates.append(text[start:end + 1])

    for candidate in candidates:
        try:
            data = json.loads(candidate.strip())
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data

    return None


def _normalize_sql(sql: str) -> str:
    return sql.strip().rstrip(";").strip()


# --------------------------------------------------
# Task
# --------------------------------------------------

def generate_sql(context: TextToSQLContext) -> dict:
    context.require("question", "schema")

    try:
        llm = get_llm_service()
        response = llm.complete(build_messages(context))

    except LLMTransientError as exc:
        raise RetryableTaskError(
            "The language model is temporarily unavailable",
            details={"error": str(exc)},
        ) from exc

    except LLMRequestError as exc:
        # Bad API key, unknown model, ... needs a human to fix
        raise FatalTaskError(
            "The language model request failed",
            details={"error": str(exc)},
        ) from exc

    try:
        sql, explanation = parse_response(response.content)

    except UnanswerableQuestion as exc:
        raise FatalTaskError(
            f"This question can't be answered from the available data: {exc}"
        ) from exc

    except UnparseableResponse as exc:
        raise CorrectableTaskError(
            "The language model returned an invalid response",
            feedback=PARSE_FEEDBACK,
            details={"reason": str(exc), "response": response.content[:500]},
        ) from exc

    context.generated_sql = sql
    context.sql_explanation = explanation

    return {
        "sql": sql,
        "explanation": explanation,
        "model": response.model,
        "tokens": response.total_tokens,
    }
