"""Answer phrasing and optional tool calls.

Groq is used when a key is set and no provider was chosen. Deterministic mode
never calls the network, which is what CI and the eval suite run.
"""

from __future__ import annotations

import json
import os

import httpx

from app.config import load_local_env

_PROMPT = (
    "Rewrite the answer as clear sentences for an accountant. "
    "Use only facts already present. Do not add numbers, names, dates, or clients.\n\n"
    "ANSWER:\n{answer}"
)
GROQ_PRIMARY = "openai/gpt-oss-120b"
GROQ_FALLBACK = "openai/gpt-oss-20b"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"


class LocalLLM:
    name = "local-deterministic"
    provider = "local"

    def phrase(self, answer: str, context: str) -> str:
        return answer


class ChatLLM:
    def __init__(self, *, provider: str, model: str, url: str, api_key: str) -> None:
        self.provider = provider
        self.name = model
        self.url = url
        self.api_key = api_key

    def _models(self, model: str) -> list[str]:
        if self.provider == "groq" and model != GROQ_FALLBACK:
            return [model, GROQ_FALLBACK]
        return [model, model]

    def _post(self, payload: dict) -> dict:
        if self.provider != "ollama" and not self.api_key:
            raise RuntimeError(f"{self.provider} needs an API key")
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        last_error: Exception | None = None
        for model in self._models(str(payload.get("model") or self.name)):
            body = dict(payload)
            body["model"] = model
            try:
                response = httpx.post(self.url, json=body, headers=headers, timeout=20.0)
                response.raise_for_status()
                self.name = model
                return response.json()
            except Exception as exc:
                last_error = exc
        raise RuntimeError(f"{self.provider} request failed") from last_error

    def phrase(self, answer: str, context: str) -> str:
        payload = {
            "model": self.name,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": "You only rephrase the supplied answer."},
                {"role": "user", "content": _PROMPT.format(answer=answer)},
            ],
        }
        data = self._post(payload)
        return data["choices"][0]["message"]["content"].strip()

    def choose_route(self, message: str) -> str | None:
        payload = {
            "model": self.name,
            "temperature": 0,
            "messages": [
                {
                    "role": "system",
                    "content": 'Reply with JSON {"route":"rag"} or {"route":"sql"} or {"route":"ops"} only.',
                },
                {"role": "user", "content": message[:2000]},
            ],
        }
        data = self._post(payload)
        content = data["choices"][0]["message"]["content"]
        try:
            route = json.loads(content).get("route")
        except json.JSONDecodeError:
            return None
        return route if route in {"rag", "sql", "ops"} else None

    def complete_tools(self, system: str, user: str, tools: list[dict]) -> dict | None:
        payload = {
            "model": self.name,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user[:2000]},
            ],
            "tools": [{"type": "function", "function": tool} for tool in tools],
            "tool_choice": "auto",
        }
        data = self._post(payload)
        message = data["choices"][0]["message"]
        calls = message.get("tool_calls") or []
        if not calls:
            return None
        function = calls[0].get("function") or {}
        arguments = function.get("arguments") or "{}"
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments or "{}")
            except json.JSONDecodeError:
                arguments = {}
        name = function.get("name")
        if not name:
            return None
        return {"name": name, "arguments": arguments}


class GeminiLLM:
    def __init__(self, model: str, api_key: str) -> None:
        self.provider = "gemini"
        self.name = model
        self.api_key = api_key

    def phrase(self, answer: str, context: str) -> str:
        if not self.api_key:
            raise RuntimeError("Gemini needs GEMINI_API_KEY or GOOGLE_API_KEY")
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.name}:generateContent?key={self.api_key}"
        )
        body = {"contents": [{"parts": [{"text": _PROMPT.format(answer=answer)}]}]}
        last_error: Exception | None = None
        for _ in range(2):
            try:
                response = httpx.post(url, json=body, timeout=20.0)
                response.raise_for_status()
                parts = response.json()["candidates"][0]["content"]["parts"]
                return parts[0]["text"].strip()
            except Exception as exc:
                last_error = exc
        raise RuntimeError("gemini phrasing failed") from last_error


def selected_provider() -> str:
    load_local_env()
    explicit = os.environ.get("LLM_PROVIDER", "").strip().lower()
    if not explicit:
        explicit = os.environ.get("FIRMOPS_LLM_PROVIDER", "").strip().lower()
    if explicit in {"deterministic", "local"}:
        return "local"
    if explicit:
        return explicit
    if os.environ.get("GROQ_API_KEY", "").strip():
        return "groq"
    return "local"


def get_llm():
    provider = selected_provider()
    model = os.environ.get("LLM_MODEL", "").strip() or os.environ.get("FIRMOPS_LLM_MODEL", "").strip()
    if provider == "local":
        return LocalLLM()
    if provider == "openai":
        base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        return ChatLLM(
            provider="openai",
            model=model or "gpt-4o-mini",
            url=base + "/chat/completions",
            api_key=os.environ.get("OPENAI_API_KEY", ""),
        )
    if provider == "groq":
        if not os.environ.get("GROQ_API_KEY", "").strip():
            return LocalLLM()
        return ChatLLM(
            provider="groq",
            model=model or GROQ_PRIMARY,
            url=GROQ_URL,
            api_key=os.environ.get("GROQ_API_KEY", ""),
        )
    if provider == "ollama":
        base = (
            os.environ.get("OLLAMA_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or "http://127.0.0.1:11434/v1"
        ).rstrip("/")
        return ChatLLM(
            provider="ollama",
            model=model or "llama3.2",
            url=base + "/chat/completions",
            api_key=os.environ.get("OPENAI_API_KEY", ""),
        )
    if provider == "gemini":
        return GeminiLLM(
            model or "gemini-2.0-flash",
            os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "",
        )
    raise RuntimeError(f"Unknown LLM provider={provider}")


def maybe_phrase(answer: str) -> tuple[str, str, str, bool]:
    """Returns phrased answer, model, provider, and whether the local draft was kept."""
    llm = get_llm()
    if llm.provider == "local":
        return answer, llm.name, llm.provider, False
    try:
        phrased = llm.phrase(answer, answer)
        if not phrased:
            return answer, "local-deterministic", "local", True
        return phrased, llm.name, llm.provider, False
    except Exception:
        return answer, "local-deterministic", "local", True
