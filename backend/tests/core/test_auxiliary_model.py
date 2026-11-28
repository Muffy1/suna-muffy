"""auxiliary_model() keeps paid setups unchanged and routes to Ollama when MAIN_LLM=ollama."""

from core.ai_models.registry import auxiliary_model
from core.utils.config import config


def test_non_ollama_keeps_default(monkeypatch):
    monkeypatch.setattr(config, "MAIN_LLM", "anthropic")
    assert auxiliary_model("openai/gpt-5-nano-2025-08-07") == "openai/gpt-5-nano-2025-08-07"
    assert auxiliary_model("openai/gpt-4.1-mini", vision=True) == "openai/gpt-4.1-mini"


def test_ollama_uses_local_model(monkeypatch):
    monkeypatch.setattr(config, "MAIN_LLM", "ollama")
    assert auxiliary_model("openai/gpt-5-nano-2025-08-07") == "kortix/basic"


def test_ollama_vision_needs_configured_model(monkeypatch):
    monkeypatch.setattr(config, "MAIN_LLM", "ollama")
    monkeypatch.setattr(config, "OLLAMA_VISION_MODEL", None)
    assert auxiliary_model("openai/gpt-4.1-mini", vision=True) is None
    monkeypatch.setattr(config, "OLLAMA_VISION_MODEL", "ollama_chat/qwen2.5vl:7b")
    assert auxiliary_model("openai/gpt-4.1-mini", vision=True) == "ollama_chat/qwen2.5vl:7b"
