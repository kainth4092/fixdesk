"""
Hugging Face Inference Providers LLM Client (`LLM_BACKEND=huggingface`)
---------------------------------------------------------------------
Connects to Hugging Face's OpenAI-compatible router (`https://router.huggingface.co/v1`)
using existing `httpx` + `langchain-core` (no extra SDK dependency), preserving:
- 768-D embeddings separately so local pgvector/code_rag keeps working untouched
- `bind_tools` + `with_structured_output(PydanticModel)` compatibility across FixDesk agents
- Daily budget enforcement, backoff retries, and secret redaction
"""

import json
import logging
import os
import re
from typing import Any, Dict, List, Optional, Sequence, Type

import httpx
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable, RunnableLambda
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import BaseModel

from backend.cloud.budget import check_budget_available, record_ai_usage
from backend.cloud.config import get_hf_base_url, get_hf_model, is_valid_hf_api_token
from backend.cloud.interfaces import LlmClient
from backend.hardening import GeminiRateLimitError, retry_with_backoff
from backend.support.security import redact_secrets

logger = logging.getLogger("FixdeskHuggingFace")


def _extract_json_text(raw: Any) -> str:
    """Extract clean JSON object text from plain, reasoning-tagged, or Markdown-fenced model output."""
    if isinstance(raw, list):
        raw = "\n".join(str(x.get("text", x) if isinstance(x, dict) else x) for x in raw)
    text = re.sub(r"<think>[\s\S]*?</think>", "", str(raw or ""), flags=re.IGNORECASE).strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()
    if not text.startswith("{"):
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            text = text[start : end + 1]
    return text


def _message_to_openai_dict(msg: Any) -> Dict[str, Any]:
    """Convert LangChain BaseMessage, tuple, or dict to OpenAI-compatible chat dict."""
    if isinstance(msg, dict):
        return dict(msg)
    if isinstance(msg, tuple) and len(msg) == 2:
        role_map = {"human": "user", "user": "user", "ai": "assistant", "assistant": "assistant", "system": "system"}
        return {"role": role_map.get(str(msg[0]).lower(), "user"), "content": str(msg[1])}
    if isinstance(msg, SystemMessage):
        return {"role": "system", "content": str(msg.content)}
    if isinstance(msg, HumanMessage):
        return {"role": "user", "content": str(msg.content)}
    if isinstance(msg, ToolMessage):
        return {
            "role": "tool",
            "tool_call_id": str(getattr(msg, "tool_call_id", "") or "call_0"),
            "content": str(msg.content),
        }
    if isinstance(msg, AIMessage):
        out: Dict[str, Any] = {"role": "assistant", "content": str(msg.content or "")}
        tcalls = getattr(msg, "tool_calls", None) or []
        if tcalls:
            out["tool_calls"] = [
                {
                    "id": str(tc.get("id") or f"call_{i}"),
                    "type": "function",
                    "function": {
                        "name": str(tc.get("name") or ""),
                        "arguments": json.dumps(tc.get("args") or {}),
                    },
                }
                for i, tc in enumerate(tcalls)
            ]
        return out
    return {"role": "user", "content": str(getattr(msg, "content", msg))}


class HuggingFaceChatModel(BaseChatModel):
    """LangChain BaseChatModel backed by Hugging Face OpenAI-compatible Inference Router."""

    model: str = "Qwen/Qwen2.5-Coder-32B-Instruct"
    api_key: str = ""
    base_url: str = "https://router.huggingface.co/v1"
    temperature: float = 0.0
    timeout: float = 35.0
    bound_tools: Optional[List[Dict[str, Any]]] = None
    json_mode: bool = False
    http_transport: Optional[Any] = None

    @property
    def _llm_type(self) -> str:
        return "huggingface-inference-router"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> "HuggingFaceChatModel":
        serialized = [
            t if isinstance(t, dict) and t.get("type") == "function" else convert_to_openai_tool(t)
            for t in tools
        ]
        return self.model_copy(update={"bound_tools": serialized})

    def with_structured_output(
        self,
        schema: Type[BaseModel] | Dict[str, Any],
        **kwargs: Any,
    ) -> Runnable:
        if isinstance(schema, type) and issubclass(schema, BaseModel):
            json_schema = json.dumps(schema.model_json_schema(), ensure_ascii=True)
            validator = schema
        else:
            json_schema = json.dumps(schema, ensure_ascii=True)
            validator = None

        json_model = self.model_copy(update={"json_mode": True})

        def _run_structured(prompt_or_messages: Any) -> Any:
            if isinstance(prompt_or_messages, str):
                msgs: List[Any] = [HumanMessage(content=prompt_or_messages)]
            elif isinstance(prompt_or_messages, list):
                msgs = list(prompt_or_messages)
            elif hasattr(prompt_or_messages, "to_messages"):
                msgs = list(prompt_or_messages.to_messages())
            else:
                msgs = [HumanMessage(content=str(prompt_or_messages))]

            schema_hint = SystemMessage(
                content=(
                    "Respond ONLY with a single valid JSON object matching this exact schema "
                    f"(no markdown prose, no extra text):\n{json_schema}"
                )
            )
            ai_msg = json_model.invoke([schema_hint, *msgs])
            cleaned = _extract_json_text(getattr(ai_msg, "content", ai_msg))
            if validator is not None:
                return validator.model_validate_json(cleaned)
            return json.loads(cleaned)

        return RunnableLambda(_run_structured)

    def _post_chat_completions(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        url = f"{self.base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        client_kwargs: Dict[str, Any] = {"timeout": self.timeout}
        if self.http_transport is not None:
            client_kwargs["transport"] = self.http_transport

        with httpx.Client(**client_kwargs) as client:
            resp = client.post(url, headers=headers, json=payload)
            if resp.status_code == 429:
                raise GeminiRateLimitError("Hugging Face inference rate limit (429) reached; please retry later.")
            if resp.status_code >= 400 and "response_format" in payload:
                # Some hosted open-weight models reject response_format; retry once cleanly without it
                retry_payload = {k: v for k, v in payload.items() if k != "response_format"}
                resp = client.post(url, headers=headers, json=retry_payload)
                if resp.status_code == 429:
                    raise GeminiRateLimitError("Hugging Face inference rate limit (429) reached; please retry later.")
            if resp.status_code >= 400:
                raise RuntimeError(
                    f"Hugging Face Inference error HTTP {resp.status_code}: {redact_secrets(resp.text[:300])}"
                )
            return resp.json()

    def _generate(
        self,
        messages: List[BaseMessage],
        stop: Optional[List[str]] = None,
        run_manager: Optional[CallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> ChatResult:
        if not self.api_key:
            raise RuntimeError("HF_TOKEN is not configured for Hugging Face LLM.")

        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": [_message_to_openai_dict(m) for m in messages],
            "temperature": self.temperature,
        }
        if stop:
            payload["stop"] = stop
        if self.bound_tools:
            payload["tools"] = self.bound_tools
            payload["tool_choice"] = "auto"
        elif self.json_mode:
            payload["response_format"] = {"type": "json_object"}

        data = retry_with_backoff(
            lambda: self._post_chat_completions(payload),
            max_attempts=2,
            base_delay=0.5,
        )
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError("Hugging Face returned no choices.")
        msg_obj = choices[0].get("message") or {}
        content = msg_obj.get("content") or ""

        parsed_tool_calls: List[Dict[str, Any]] = []
        for idx, tc in enumerate(msg_obj.get("tool_calls") or []):
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments") or "{}"
            try:
                args_dict = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except Exception:
                args_dict = {}
            parsed_tool_calls.append(
                {
                    "id": str(tc.get("id") or f"hf_call_{idx}"),
                    "name": str(fn.get("name") or ""),
                    "args": args_dict,
                }
            )

        ai_msg = AIMessage(content=str(content), tool_calls=parsed_tool_calls)
        return ChatResult(generations=[ChatGeneration(message=ai_msg)])


class HuggingFaceLlmClient(LlmClient):
    """LlmClient adapter wrapping Hugging Face's free OpenAI-compatible router."""

    backend_name = "huggingface"

    def __init__(self, http_transport: Optional[Any] = None) -> None:
        self._http_transport = http_transport

    def is_configured(self) -> bool:
        return is_valid_hf_api_token()

    def get_chat_model(
        self, model_name: Optional[str] = None, temperature: Optional[float] = None
    ) -> Any:
        if not self.is_configured():
            return None
        resolved_model = (model_name or get_hf_model()).strip() or "Qwen/Qwen2.5-Coder-32B-Instruct"
        return HuggingFaceChatModel(
            model=resolved_model,
            api_key=os.environ.get("HF_TOKEN", "").strip(),
            base_url=get_hf_base_url(),
            temperature=0.0 if temperature is None else temperature,
            http_transport=self._http_transport,
        )

    def invoke_messages(
        self,
        messages: Any,
        model_name: Optional[str] = None,
        tools: Optional[List[Any]] = None,
    ) -> Any:
        model = self.get_chat_model(model_name=model_name)
        if model is None:
            return None
        check_budget_available()
        runnable = model.bind_tools(tools) if tools else model
        resp = retry_with_backoff(
            lambda: runnable.invoke(messages),
            max_attempts=2,
            base_delay=0.5,
        )
        in_chars = sum(len(str(m)) for m in messages) if isinstance(messages, list) else len(str(messages))
        out_chars = len(str(getattr(resp, "content", resp)))
        record_ai_usage(requests=1, input_chars=in_chars, output_chars=out_chars)
        return resp

    def status_summary(self) -> Dict[str, Any]:
        return {
            "backend": self.backend_name,
            "configured": self.is_configured(),
            "model": get_hf_model(),
        }
