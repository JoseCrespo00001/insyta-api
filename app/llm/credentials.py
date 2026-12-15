"""Credencial de la organización, aislada por contexto y sin clave de plataforma."""

from contextvars import ContextVar

_deepseek: ContextVar[str | None] = ContextVar("deepseek_key", default=None)

DEEPSEEK_BASE_URL = "https://api.deepseek.com"
DEEPSEEK_MODEL = "deepseek-flash"
DEEPSEEK_OPTIONS = {"thinking": {"type": "disabled"}}


def set_llm_keys(*, deepseek: str | None = None) -> None:
    _deepseek.set(deepseek)


def get_deepseek_key() -> str | None:
    return _deepseek.get()
