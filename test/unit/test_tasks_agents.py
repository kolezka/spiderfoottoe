"""Tests for spiderfoot.tasks.agents — agent task prompt builders + batch task.

The full execute_agent_task is LLM/Redis-bound; here we cover the pure prompt
builders and the batch submission task (including its target-count guard), with
execute_agent_task.apply_async mocked.
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

import spiderfoot.tasks.agents as agents


class TestPromptBuilders:
    def test_system_prompt_has_structure(self):
        p = agents._build_system_prompt()
        assert "OSINT analyst" in p
        for section in ("summary", "findings", "recommendations", "risk_score"):
            assert section in p

    def test_user_prompt_includes_target_and_instruction(self):
        p = agents._build_user_prompt("enumerate subdomains", "example.com")
        assert "example.com" in p
        assert "enumerate subdomains" in p

    def test_user_prompt_appends_context(self):
        p = agents._build_user_prompt(
            "analyze", "example.com", context={"depth": 2})
        assert "Additional Context" in p
        assert json.dumps({"depth": 2}, indent=2) in p

    def test_user_prompt_without_context(self):
        p = agents._build_user_prompt("analyze", "example.com")
        assert "Additional Context" not in p


class TestBatchAgentAnalysis:
    def test_submits_one_task_per_target(self, monkeypatch):
        ids = iter(["t1", "t2", "t3"])

        def fake_apply_async(*args, **kwargs):
            m = MagicMock()
            m.id = next(ids)
            return m

        monkeypatch.setattr(agents.execute_agent_task, "apply_async",
                            fake_apply_async)
        result = agents.batch_agent_analysis.run(
            ["a.com", "b.com", "c.com"], "analyze")
        assert result["submitted"] == 3
        targets = {t["target"] for t in result["tasks"]}
        assert targets == {"a.com", "b.com", "c.com"}

    def test_rejects_too_many_targets(self, monkeypatch):
        monkeypatch.setenv("SF_AGENT_BATCH_MAX_TARGETS", "2")
        with pytest.raises(ValueError, match="Too many targets"):
            agents.batch_agent_analysis.run(["a", "b", "c"], "analyze")


@pytest.fixture
def agent_env(monkeypatch):
    """Fake redis module, fake LLMClient and no-op update_state."""
    import sys
    import spiderfoot.ai.llm_client as llm_mod

    for var in ("SF_LITELLM_URL", "SF_LLM_API_BASE", "SF_AGENT_MODEL",
                "SF_LLM_API_KEY", "SF_AGENT_LLM_MAX_RETRIES", "SF_REDIS_URL"):
        monkeypatch.delenv(var, raising=False)

    redis_conn = MagicMock()
    redis_mod = MagicMock()
    redis_mod.from_url.return_value = redis_conn
    monkeypatch.setitem(sys.modules, "redis", redis_mod)

    client = MagicMock()
    client.chat_messages.return_value = MagicMock(content="the analysis")
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr(llm_mod, "LLMClient", client_cls)

    update_state = MagicMock()
    monkeypatch.setattr(agents.execute_agent_task, "update_state", update_state)
    return MagicMock(redis_mod=redis_mod, redis=redis_conn, client=client,
                     client_cls=client_cls, update_state=update_state)


class TestExecuteAgentTask:
    def test_success_returns_and_stores_result(self, agent_env):
        result = agents.execute_agent_task.run("ag1", "scan it", "example.com")

        assert result["agent_id"] == "ag1"
        assert result["target"] == "example.com"
        assert result["instruction"] == "scan it"
        assert result["response"] == "the analysis"
        assert isinstance(result["completed_at"], float)

        r = agent_env.redis
        set_args = r.set.call_args
        assert set_args.args[0] == "sf:agent:ag1:results"
        assert json.loads(set_args.args[1]) == result
        assert set_args.kwargs["ex"] == 86400 * 7

        statuses = [c.kwargs["mapping"]["status"] for c in r.hset.call_args_list]
        assert statuses == ["running", "completed"]
        assert all(c.args[0] == "sf:agent:ag1:status"
                   for c in r.hset.call_args_list)
        agent_env.update_state.assert_called_once()
        assert agent_env.update_state.call_args.kwargs["state"] == "RUNNING"

    def test_redis_url_default_and_env(self, agent_env, monkeypatch):
        agents.execute_agent_task.run("a", "i", "t")
        agent_env.redis_mod.from_url.assert_called_with("redis://redis:6379/0")
        monkeypatch.setenv("SF_REDIS_URL", "redis://other:1/2")
        agents.execute_agent_task.run("a", "i", "t")
        agent_env.redis_mod.from_url.assert_called_with("redis://other:1/2")

    def test_default_url_and_model(self, agent_env):
        result = agents.execute_agent_task.run("a", "i", "t")
        cfg = agent_env.client_cls.call_args.args[0]
        assert cfg.api_base == "http://litellm:4000/v1"
        assert cfg.model == "openrouter/google/gemini-2.0-flash-001"
        assert result["model"] == cfg.model

    def test_url_normalisation_strips_slash_and_keeps_v1(self, agent_env, monkeypatch):
        monkeypatch.setenv("SF_LITELLM_URL", "http://proxy:9/")
        agents.execute_agent_task.run("a", "i", "t")
        assert agent_env.client_cls.call_args.args[0].api_base == "http://proxy:9/v1"

        monkeypatch.setenv("SF_LITELLM_URL", "http://proxy:9/v1/")
        agents.execute_agent_task.run("a", "i", "t")
        assert agent_env.client_cls.call_args.args[0].api_base == "http://proxy:9/v1"

    def test_url_falls_back_to_llm_api_base(self, agent_env, monkeypatch):
        monkeypatch.setenv("SF_LLM_API_BASE", "http://base:5")
        agents.execute_agent_task.run("a", "i", "t")
        assert agent_env.client_cls.call_args.args[0].api_base == "http://base:5/v1"

    def test_litellm_url_wins_over_api_base(self, agent_env, monkeypatch):
        monkeypatch.setenv("SF_LITELLM_URL", "http://lite:1")
        monkeypatch.setenv("SF_LLM_API_BASE", "http://base:5")
        agents.execute_agent_task.run("a", "i", "t")
        assert agent_env.client_cls.call_args.args[0].api_base == "http://lite:1/v1"

    def test_model_precedence(self, agent_env, monkeypatch):
        monkeypatch.setenv("SF_AGENT_MODEL", "env-model")
        assert agents.execute_agent_task.run("a", "i", "t")["model"] == "env-model"
        result = agents.execute_agent_task.run("a", "i", "t", model="arg-model")
        assert result["model"] == "arg-model"
        assert agent_env.client_cls.call_args.args[0].model == "arg-model"

    def test_config_values_from_env(self, agent_env, monkeypatch):
        monkeypatch.setenv("SF_LLM_API_KEY", "secret")
        monkeypatch.setenv("SF_AGENT_LLM_MAX_RETRIES", "7")
        agents.execute_agent_task.run("a", "i", "t")
        cfg = agent_env.client_cls.call_args.args[0]
        assert cfg.api_key == "secret"
        assert cfg.max_retries == 7
        assert cfg.temperature == 0.3
        assert cfg.max_tokens == 4096

    def test_messages_sent_to_llm(self, agent_env):
        agents.execute_agent_task.run("a", "find mail", "t.com", context={"k": 1})
        messages = agent_env.client.chat_messages.call_args.args[0]
        assert [m["role"] for m in messages] == ["system", "user"]
        assert messages[0]["content"] == agents._build_system_prompt()
        assert messages[1]["content"] == agents._build_user_prompt(
            "find mail", "t.com", {"k": 1})

    def test_llm_failure_marks_failed_and_reraises(self, agent_env):
        agent_env.client.chat_messages.side_effect = RuntimeError("boom " + "x" * 2000)
        with pytest.raises(RuntimeError, match="boom"):
            agents.execute_agent_task.run("ag2", "i", "t")

        r = agent_env.redis
        r.set.assert_not_called()
        last = r.hset.call_args_list[-1]
        assert last.args[0] == "sf:agent:ag2:status"
        mapping = last.kwargs["mapping"]
        assert mapping["status"] == "failed"
        assert mapping["error"].startswith("boom")
        assert len(mapping["error"]) == 1000
        assert "failed_at" in mapping

    def test_redis_failure_on_start_marks_failed(self, agent_env):
        agent_env.redis.hset.side_effect = [ConnectionError("down"), None]
        with pytest.raises(ConnectionError):
            agents.execute_agent_task.run("a", "i", "t")
        assert agent_env.redis.hset.call_args_list[-1].kwargs["mapping"]["status"] == "failed"
        agent_env.client.chat_messages.assert_not_called()


class TestBatchSubmission:
    def test_submit_kwargs_and_queue(self, monkeypatch):
        apply_async = MagicMock(side_effect=[MagicMock(id="t1"), MagicMock(id="t2")])
        monkeypatch.setattr(agents.execute_agent_task, "apply_async", apply_async)

        result = agents.batch_agent_analysis.run(["a.com", "b.com"], "go", model="m")

        assert apply_async.call_count == 2
        for call, target, task in zip(apply_async.call_args_list,
                                      ["a.com", "b.com"], result["tasks"]):
            assert call.kwargs["queue"] == "agents"
            kw = call.kwargs["kwargs"]
            assert kw["instruction"] == "go"
            assert kw["target"] == target
            assert kw["model"] == "m"
            assert kw["agent_id"] == task["agent_id"]
        assert [t["task_id"] for t in result["tasks"]] == ["t1", "t2"]
        assert len({t["agent_id"] for t in result["tasks"]}) == 2

    def test_empty_targets(self, monkeypatch):
        apply_async = MagicMock()
        monkeypatch.setattr(agents.execute_agent_task, "apply_async", apply_async)
        assert agents.batch_agent_analysis.run([], "go") == {"submitted": 0, "tasks": []}
        apply_async.assert_not_called()

    def test_limit_boundary_allowed_and_default_100(self, monkeypatch):
        monkeypatch.delenv("SF_AGENT_BATCH_MAX_TARGETS", raising=False)
        apply_async = MagicMock(return_value=MagicMock(id="x"))
        monkeypatch.setattr(agents.execute_agent_task, "apply_async", apply_async)
        assert agents.batch_agent_analysis.run(["t"] * 100, "go")["submitted"] == 100
        with pytest.raises(ValueError, match="101 > 100"):
            agents.batch_agent_analysis.run(["t"] * 101, "go")
        assert apply_async.call_count == 100

    def test_over_limit_submits_nothing(self, monkeypatch):
        monkeypatch.setenv("SF_AGENT_BATCH_MAX_TARGETS", "1")
        apply_async = MagicMock()
        monkeypatch.setattr(agents.execute_agent_task, "apply_async", apply_async)
        with pytest.raises(ValueError):
            agents.batch_agent_analysis.run(["a", "b"], "go")
        apply_async.assert_not_called()
