"""
ai_client.py — Unified AsyncOpenAI client for Google AI Studio (Gemini) and OpenRouter.
"""

from openai import AsyncOpenAI
import config


def _is_google_key(key: str) -> bool:
    return key.startswith("AIza") or key.startswith("AQ.")


def get_chat_client_and_model() -> tuple[AsyncOpenAI, str]:
    """Return (AsyncOpenAI client, model_name) for Google AI Studio or OpenRouter."""
    gemini_key = getattr(config, "GEMINI_API_KEY", "") or ""
    or_key = getattr(config, "OPENROUTER_API_KEY", "") or ""
    api_key = (gemini_key or or_key).strip()
    if not api_key:
        raise RuntimeError("API key AI (GEMINI_API_KEY / OPENROUTER_API_KEY) belum dikonfigurasi.")

    configured_model = getattr(config, "OPENROUTER_CHAT_MODEL", "google/gemini-2.5-flash:free") or "gemini-2.5-flash"

    if gemini_key or _is_google_key(api_key):
        model = configured_model.replace("google/", "").replace(":free", "")
        if not model.startswith("gemini") or model == "gemini-2.5-flash":
            model = "gemini-flash-lite-latest"
        client = AsyncOpenAI(
            base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
            api_key=api_key,
        )
        return client, model

    client = AsyncOpenAI(
        base_url="https://openrouter.ai/api/v1",
        api_key=api_key,
    )
    return client, configured_model
