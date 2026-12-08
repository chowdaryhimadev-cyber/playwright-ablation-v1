"""
utils/fast_llm.py
==================
Groq-first LLM client.  Groq runs llama-3.3-70b at ~700 tok/s — a 1500-token
TypeScript response arrives in ~3 seconds vs ~12s on other providers.

Priority:
  1. Groq  (GROQ_API_KEY in env)   — fastest
  2. call_llm fallback              — existing provider (OpenRouter / Anthropic)

Usage:
    from utils.fast_llm import fast_call
    code = fast_call(prompt)
"""

from __future__ import annotations
import os
from utils.llm_client import call_llm   # existing fallback

_groq_client = None

def _get_groq():
    global _groq_client
    if _groq_client is None:
        api_key = os.getenv("GROQ_API_KEY", "")
        if not api_key:
            return None
        try:
            from openai import OpenAI
            _groq_client = OpenAI(
                api_key  = api_key,
                base_url = "https://api.groq.com/openai/v1",
                timeout  = 30.0,
            )
        except Exception:
            return None
    return _groq_client


def fast_call(prompt: str, model: str | None = None) -> str:
    """
    Delegates directly to call_llm() to maintain unified OpenRouter cheap model selection (Gemini/Llama).
    """
    return call_llm(prompt)
