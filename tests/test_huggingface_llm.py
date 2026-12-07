"""
Offline Unit Tests for Hugging Face Inference Router Adapter (`LLM_BACKEND=huggingface`)
"""

import json

import httpx
import pytest
from langchain_core.tools import tool

from backend.cloud.factories import get_llm_client
from backend.cloud.huggingface import HuggingFaceLlmClient
from backend.cloud.interfaces import CloudPrivacyError
from backend.coding_agent.graph import PlanResponse
from backend.hardening import GeminiRateLimitError
from backend.support.security import redact_secrets


@tool
def lookup_sales(query: str) -> str:
    """Lookup aggregated sales figures."""
    return f"ok:{query}"


def test_huggingface_factory_and_privacy_guard(monkeypatch):
    monkeypatch.setenv("LLM_BACKEND", "huggingface")
    monkeypatch.setenv("HF_TOKEN", "hf_test_token_1234567890abcd")
    client = get_llm_client()
    assert isinstance(client, HuggingFaceLlmClient)
    assert client.is_configured() is True

    with pytest.raises(CloudPrivacyError):
        get_llm_client(cloud_allowed=False)


def test_huggingface_chat_structured_tools_and_rate_limit(monkeypatch, tmp_path):
    monkeypatch.setenv("AI_BUDGET_STATE_PATH", str(tmp_path / "budget.json"))
    monkeypatch.setenv("HF_TOKEN", "hf_test_token_1234567890abcd")
    monkeypatch.setenv("HF_MODEL", "Qwen/Qwen2.5-Coder-32B-Instruct")

    calls = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        calls.append(body)
        if body.get("response_format"):
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "```json\n"
                                + json.dumps(
                                    {
                                        "root_cause": "Wrong label in ThemeToggle.jsx",
                                        "plan_summary": "Update Day Paper / Night Shift text.",
                                        "suspected_files": ["frontend/components/ThemeToggle.jsx"],
                                    }
                                )
                                + "\n```",
                            }
                        }
                    ]
                },
            )
        if body.get("tools"):
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_hf_1",
                                        "type": "function",
                                        "function": {
                                            "name": "lookup_sales",
                                            "arguments": json.dumps({"query": "total"}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "HF OK"}}]})

    hf_client = HuggingFaceLlmClient(http_transport=httpx.MockTransport(_handler))
    model = hf_client.get_chat_model()

    # 1. Plain invoke
    plain = model.invoke("hello")
    assert plain.content == "HF OK"

    # 2. Tool calling
    tool_resp = model.bind_tools([lookup_sales]).invoke("run tool")
    assert len(tool_resp.tool_calls) == 1
    assert tool_resp.tool_calls[0]["name"] == "lookup_sales"
    assert tool_resp.tool_calls[0]["args"] == {"query": "total"}

    # 3. Structured output (Pydantic PlanResponse)
    structured = model.with_structured_output(PlanResponse).invoke("plan this")
    assert isinstance(structured, PlanResponse)
    assert "frontend/components/ThemeToggle.jsx" in structured.suspected_files

    # 4. Secret redaction for hf_ tokens
    assert "hf_test_token_1234567890abcd" not in redact_secrets("HF_TOKEN=hf_test_token_1234567890abcd")

    # 5. Rate limit handling (429 -> GeminiRateLimitError)
    err_client = HuggingFaceLlmClient(
        http_transport=httpx.MockTransport(lambda req: httpx.Response(429, json={"error": "rate_limit"}))
    )
    with pytest.raises(GeminiRateLimitError):
        err_client.invoke_messages("rate limit check")


def test_auto_llm_failover_between_gemini_and_huggingface_groq(monkeypatch, tmp_path):
    from backend.cloud.budget import BudgetExceededError
    from backend.cloud.factories import FailoverLlmClient
    from backend.cloud.interfaces import LlmClient

    monkeypatch.setenv("AI_BUDGET_STATE_PATH", str(tmp_path / "budget_failover.json"))
    monkeypatch.setenv("GOOGLE_API_KEY", "AIzaTestFakeGeminiKey1234567890")
    monkeypatch.setenv("HF_TOKEN", "gsk_test_groq_key_1234567890ab")
    monkeypatch.setenv("LLM_BACKEND", "gemini_api")
    monkeypatch.setenv("LLM_FAILOVER_BACKEND", "auto")

    selected = get_llm_client()
    assert isinstance(selected, FailoverLlmClient)
    assert selected.backend_name == "gemini_api->huggingface"

    # Reverse direction check (`huggingface->gemini_api`)
    monkeypatch.setenv("LLM_BACKEND", "huggingface")
    rev = get_llm_client()
    assert isinstance(rev, FailoverLlmClient)
    assert rev.backend_name == "huggingface->gemini_api"

    class _RateLimitedRunnable:
        def __init__(self, exc):
            self.exc = exc

        def invoke(self, inp, **kw):
            raise self.exc

    class _PrimaryStub(LlmClient):
        backend_name = "gemini_api"

        def __init__(self, exc):
            self.exc = exc

        def is_configured(self):
            return True

        def get_chat_model(self, model_name=None, temperature=None):
            exc = self.exc

            class _Model:
                def invoke(self, inp, **kw):
                    raise exc

                def bind_tools(self, tools, **kw):
                    return _RateLimitedRunnable(exc)

                def with_structured_output(self, schema, **kw):
                    return _RateLimitedRunnable(exc)

            return _Model()

        def invoke_messages(self, messages, model_name=None, tools=None):
            raise self.exc

        def status_summary(self):
            return {"backend": "gemini_api", "configured": True}

    def _backup_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        if body.get("response_format"):
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": json.dumps(
                                    {
                                        "root_cause": "Handled by backup LLM",
                                        "plan_summary": "Failover succeeded cleanly.",
                                        "suspected_files": ["backend/main.py"],
                                    }
                                ),
                            }
                        }
                    ]
                },
            )
        if body.get("tools"):
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_fb_1",
                                        "type": "function",
                                        "function": {"name": "lookup_sales", "arguments": '{"query":"sales"}'},
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "Backup OK"}}]})

    backup = HuggingFaceLlmClient(http_transport=httpx.MockTransport(_backup_handler))
    failover = FailoverLlmClient(
        primary=_PrimaryStub(RuntimeError("429 ResourceExhausted: high demand")),
        fallback=backup,
    )

    model = failover.get_chat_model()
    assert model.invoke("hi").content == "Backup OK"
    tool_msg = model.bind_tools([lookup_sales]).invoke("run")
    assert tool_msg.tool_calls[0]["name"] == "lookup_sales"
    plan = model.with_structured_output(PlanResponse).invoke("plan")
    assert plan.suspected_files == ["backend/main.py"]
    assert failover.invoke_messages("hello").content == "Backup OK"

    # Daily budget cap MUST NOT silently fail over
    budget_failover = FailoverLlmClient(
        primary=_PrimaryStub(BudgetExceededError("Daily AI limit reached")),
        fallback=backup,
    )
    with pytest.raises(BudgetExceededError):
        budget_failover.invoke_messages("blocked")
