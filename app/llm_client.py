import json
import logging
from typing import List, Dict, Any

import requests
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

from app.config import settings

logger = logging.getLogger(__name__)

VALID_CATEGORIES = [
    "Food",
    "Shopping",
    "Travel",
    "Transport",
    "Utilities",
    "Cash Withdrawal",
    "Entertainment",
    "Other",
]

_model = None


def _get_model():
    global _model
    if _model is not None:
        return _model
    if not settings.gemini_api_key:
        return None
    import google.generativeai as genai

    genai.configure(api_key=settings.gemini_api_key)
    _model = genai.GenerativeModel(settings.llm_model)
    return _model


class LLMCallError(Exception):
    pass


def _call_gemini(prompt: str) -> str:
    model = _get_model()
    if model is None:
        raise LLMCallError("No Gemini API key configured")
    try:
        response = model.generate_content(prompt)
        return response.text
    except Exception as exc:
        raise LLMCallError(str(exc)) from exc


def _call_openrouter(prompt: str) -> str:
    if not settings.openrouter_api_key:
        raise LLMCallError("No OpenRouter API key configured")
    try:
        resp = requests.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={"Authorization": f"Bearer {settings.openrouter_api_key}"},
            json={
                "model": settings.openrouter_model,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        return data["choices"][0]["message"]["content"]
    except Exception as exc:
        raise LLMCallError(str(exc)) from exc


@retry(
    reraise=True,
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=10),
    retry=retry_if_exception_type(LLMCallError),
)
def _call_llm(prompt: str) -> str:
    if settings.llm_provider == "openrouter":
        return _call_openrouter(prompt)
    return _call_gemini(prompt)


def _fallback_categorize(rows: List[Dict[str, Any]]) -> Dict[str, str]:
    keyword_map = {
        "swiggy": "Food",
        "zomato": "Food",
        "flipkart": "Shopping",
        "amazon": "Shopping",
        "ola": "Transport",
        "irctc": "Travel",
        "makemytrip": "Travel",
        "jio": "Utilities",
        "hdfc atm": "Cash Withdrawal",
        "bookmyshow": "Entertainment",
    }
    result = {}
    for row in rows:
        merchant = (row.get("merchant") or "").lower()
        category = "Other"
        for key, val in keyword_map.items():
            if key in merchant:
                category = val
                break
        result[str(row["txn_id"])] = category
    return result


def classify_transactions_batch(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Batch-classify transactions lacking a category. Returns mapping txn_id -> category,
    and llm_failed flag for the batch."""
    if not rows:
        return {"categories": {}, "llm_failed": False}

    prompt_rows = [
        {"txn_id": r["txn_id"], "merchant": r.get("merchant"), "notes": r.get("notes")}
        for r in rows
    ]
    prompt = (
        "Classify each transaction into exactly one of these categories: "
        f"{', '.join(VALID_CATEGORIES)}.\n"
        "Return ONLY a JSON object mapping txn_id to category, no extra text.\n"
        f"Transactions: {json.dumps(prompt_rows)}"
    )

    try:
        text = _call_llm(prompt)
        cleaned = text.strip().strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:]
        categories = json.loads(cleaned)
        valid = {
            txn_id: (cat if cat in VALID_CATEGORIES else "Other")
            for txn_id, cat in categories.items()
        }
        return {"categories": valid, "llm_failed": False}
    except Exception as exc:
        logger.warning("LLM classification failed after retries, using fallback: %s", exc)
        return {"categories": _fallback_categorize(rows), "llm_failed": True}


def _fallback_summary(stats: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "total_spend_by_currency": stats.get("total_spend_by_currency", {}),
        "top_merchants": stats.get("top_merchants", []),
        "anomaly_count": stats.get("anomaly_count", 0),
        "narrative": (
            "Spending summary generated via fallback heuristics because the LLM "
            "service was unavailable. Review the per-category breakdown for details."
        ),
        "risk_level": "medium" if stats.get("anomaly_count", 0) > 0 else "low",
        "llm_failed": True,
    }


def generate_narrative_summary(stats: Dict[str, Any]) -> Dict[str, Any]:
    prompt = (
        "You are a financial analyst. Given these aggregated transaction stats, "
        "produce ONLY a JSON object with keys: total_spend_by_currency, top_merchants "
        "(list of up to 3 merchant names), anomaly_count, narrative (2-3 sentences), "
        f"risk_level (one of low/medium/high).\nStats: {json.dumps(stats)}"
    )
    try:
        text = _call_llm(prompt)
        cleaned = text.strip().strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:]
        result = json.loads(cleaned)
        result["llm_failed"] = False
        return result
    except Exception as exc:
        logger.warning("LLM narrative summary failed after retries, using fallback: %s", exc)
        return _fallback_summary(stats)
