"""Account-backed GPT calls never need a real login or a network in tests."""

import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from hedge_fund.llm import (
    DEFAULT_MODEL, LLMCallError, PromptCache, SUPPORTED_PROVIDERS,
    env_var_for, make_llm, prompt_key, provider_for,
)
from hedge_fund.llm import codex
from hedge_fund.signals import BuffettAgent
from hedge_fund.signals.test_llm_agents import _history, MockDataClient

SIGNED_IN = subprocess.CompletedProcess([], 0, b"", b"Logged in using ChatGPT\n")
ANSWER = '{"signal":"bullish","confidence":70,"reasoning":"fixture"}'


@pytest.fixture
def cli(monkeypatch):
    monkeypatch.delenv("HEDGE_FUND_LLM_MODEL", raising=False)
    run = Mock(side_effect=AssertionError("Unexpected Codex call"))
    monkeypatch.setattr(codex.subprocess, "run", run)
    return run


def _respond(args, **kwargs):
    if args == ["codex", "login", "status"]:
        return SIGNED_IN
    path = Path(args[args.index("--output-last-message") + 1])
    assert path.parent == Path(kwargs["cwd"]) != Path.cwd()
    path.write_text(ANSWER + "\n")
    return subprocess.CompletedProcess(args, 0)


def test_default_is_isolated_from_api_credentials(monkeypatch, cli):
    cli.side_effect = _respond
    keys = {"OPENAI_API_KEY", "OPENAI_API_BASE", "OPENAI_BASE_URL", "CODEX_API_KEY",
            "X402_WALLET_PRIVATE_KEY", "FINANCIAL_DATASETS_API_KEY"}
    for key in keys:
        monkeypatch.setenv(key, "must-not-be-forwarded")
    chunks = []
    llm = make_llm(timeout=12, on_token=chunks.append)
    assert llm.model == DEFAULT_MODEL == "codex:gpt-6-astra"
    assert provider_for(llm.model) == "ChatGPT" and env_var_for("ChatGPT") is None
    assert llm.complete("instructions", "模拟\nsnapshot") == ANSWER
    assert chunks == [ANSWER] and cli.call_count == 2
    for call in cli.call_args_list:
        assert not keys.intersection(call.kwargs["env"])
        assert not Path(call.kwargs["cwd"]).exists()
    args, kwargs = cli.call_args.args[0], cli.call_args.kwargs
    assert args[:2] == ["codex", "exec"] and args[-1] == "-"
    assert args[args.index("--model") + 1] == "gpt-6-astra"
    assert args[args.index("--sandbox") + 1] == "read-only"
    assert {"--ephemeral", "--ignore-user-config", "shell_tool", 'web_search="disabled"'} <= set(args)
    assert kwargs["timeout"] == 12 and "instructions" not in " ".join(args)
    assert json.loads(kwargs["input"].split(b"\n", 1)[1]) == {"system": "instructions", "user": "模拟\nsnapshot"}


def test_account_model_replays_agent_cache_and_never_uses_api_key(cli, monkeypatch, tmp_path):
    cli.side_effect = _respond
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("HEDGE_FUND_LLM_MODEL", "codex:gpt-5.6-luna")
    data = MockDataClient(metrics=_history())
    cache = PromptCache(tmp_path)
    first = BuffettAgent(cache=cache).predict("TEST", "2025-01-15", data)
    second = BuffettAgent(cache=cache).predict("TEST", "2025-01-15", data)
    assert first.value == second.value == pytest.approx(0.7)
    assert second.metadata["cached"] and cli.call_count == 2
    assert "gpt-5.6-luna" in cli.call_args.args[0]
    record = cache.get(first.metadata["prompt_key"])
    assert record["model"] == "codex:gpt-5.6-luna"
    assert first.metadata["prompt_key"] != prompt_key("buffett", "gpt-5.6-luna", record["system"], record["user"])
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        make_llm("gpt-6-astra")


@pytest.mark.parametrize("status", [
    subprocess.CompletedProcess([], 1, b"", b"Not logged in"),
    subprocess.CompletedProcess([], 0, b"Logged in using an API key", b""),
])
def test_wrong_login_stops_before_sending_prompt(cli, status):
    cli.side_effect = [status]
    with pytest.raises(LLMCallError, match="codex login"):
        make_llm().complete("system", "snapshot")
    assert cli.call_count == 1 and "input" not in cli.call_args.kwargs


@pytest.mark.parametrize("failure, message", [
    (FileNotFoundError(), "Install"),
    (subprocess.TimeoutExpired("codex", 10), "timed out"),
    (subprocess.CompletedProcess([], 1, b"", b"private output"), "status 1"),
    (subprocess.CompletedProcess([], 0), "no final answer"),
])
def test_no_fallback_or_raw_cli_diagnostics(cli, failure, message):
    cli.side_effect = [SIGNED_IN, failure]
    with pytest.raises(LLMCallError, match=message) as caught:
        make_llm().complete("system", "snapshot")
    assert "private output" not in str(caught.value) and cli.call_count == 2


@pytest.mark.parametrize("model", ["MiniMax-M2.5", "MiniMax-M2.7", "glm-5", "glm-5.2", "deepseek-chat", "qwen-plus"])
def test_retired_models_cannot_fall_back_to_another_provider(model, cli):
    assert {"MiniMax", "Meituan"}.isdisjoint(SUPPORTED_PROVIDERS)
    assert provider_for(model) is None
    with pytest.raises(ValueError, match="Unknown LLM model"):
        make_llm(model)
    cli.assert_not_called()
