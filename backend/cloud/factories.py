"""
Factory selectors for Fixdesk storage, file, vector, LLM, and embedding backends.
Reads environment variables dynamically so runtime changes and tests work cleanly.
"""

import logging
from typing import Any, Dict, List, Optional

from backend.cloud.auth import check_adc_status
from backend.cloud.budget import BudgetExceededError
from backend.cloud.config import (
    get_embedding_backend,
    get_file_store_backend,
    get_gcp_project_id,
    get_llm_backend,
    get_llm_failover_backend,
    get_storage_backend,
    get_vector_backend,
    is_valid_gemini_api_key,
    is_valid_hf_api_token,
)
from backend.hardening import is_rate_limit_error, is_transient_error
from backend.support.security import redact_secrets

logger = logging.getLogger("FixdeskCloudFactory")
from backend.cloud.gcp_ai import VertexEmbeddingClient, VertexLlmClient
from backend.cloud.gcp_bigquery import BigQuerySalesStore
from backend.cloud.gcp_storage import GcsFileStore
from backend.cloud.gcp_vector import BigQueryCodeVectorStore, BigQueryVectorStore
from backend.cloud.huggingface import HuggingFaceLlmClient
from backend.cloud.interfaces import (
    CloudPrivacyError,
    EmbeddingClient,
    FileStore,
    LlmClient,
    SalesStore,
    VectorStore,
)
from backend.cloud.local_impl import (
    GeminiApiEmbeddingClient,
    GeminiApiLlmClient,
    LocalFileStore,
    PgVectorStore,
    PostgresSalesStore,
)


def get_sales_store(backend: Optional[str] = None) -> SalesStore:
    if get_storage_backend(backend) == "gcp":
        return BigQuerySalesStore()
    return PostgresSalesStore()


def get_vector_store(backend: Optional[str] = None) -> VectorStore:
    if get_vector_backend(backend) == "gcp":
        return BigQueryVectorStore()
    return PgVectorStore()


def get_file_store(backend: Optional[str] = None) -> FileStore:
    if get_file_store_backend(backend) == "gcp":
        return GcsFileStore()
    return LocalFileStore()


def is_failover_worthy_error(exc: BaseException) -> bool:
    """Return True for rate-limit, quota, high-demand, or transient upstream provider failures."""
    if isinstance(exc, BudgetExceededError):
        return False
    if is_rate_limit_error(exc) or is_transient_error(exc):
        return True
    status_code = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    if status_code in (402, 429, 500, 502, 503, 504):
        return True
    text = f"{type(exc).__name__} {exc}".lower()
    return any(tok in text for tok in ("http 402", "402:", "credits", "model_not_found", "high demand"))


class _FailoverRunnable:
    """Runnable proxy invoking primary runnable and failing over cleanly on transient/429 errors."""

    def __init__(self, primary_runnable: Any, fallback_runnable: Any, primary_name: str, fallback_name: str) -> None:
        self._primary = primary_runnable
        self._fallback = fallback_runnable
        self._primary_name = primary_name
        self._fallback_name = fallback_name

    def invoke(self, input_val: Any, config: Optional[Any] = None, **kwargs: Any) -> Any:
        try:
            if config is not None:
                return self._primary.invoke(input_val, config=config, **kwargs)
            return self._primary.invoke(input_val, **kwargs)
        except BudgetExceededError:
            raise
        except Exception as exc:
            if not is_failover_worthy_error(exc) or self._fallback is None:
                raise
            logger.warning(
                f"Primary LLM ({self._primary_name}) failed ({redact_secrets(str(exc)[:180])}); "
                f"failing over to {self._fallback_name}."
            )
            if config is not None:
                return self._fallback.invoke(input_val, config=config, **kwargs)
            return self._fallback.invoke(input_val, **kwargs)


class FailoverChatModel:
    """Chat model wrapper exposing invoke, bind_tools, and with_structured_output with automatic failover."""

    def __init__(self, primary_model: Any, fallback_model: Any, primary_name: str, fallback_name: str) -> None:
        self._primary = primary_model
        self._fallback = fallback_model
        self._primary_name = primary_name
        self._fallback_name = fallback_name
        self._runner = _FailoverRunnable(primary_model, fallback_model, primary_name, fallback_name)

    def invoke(self, input_val: Any, config: Optional[Any] = None, **kwargs: Any) -> Any:
        return self._runner.invoke(input_val, config=config, **kwargs)

    def bind_tools(self, tools: Any, **kwargs: Any) -> _FailoverRunnable:
        p_bound = self._primary.bind_tools(tools, **kwargs)
        f_bound = self._fallback.bind_tools(tools, **kwargs) if self._fallback is not None else None
        return _FailoverRunnable(p_bound, f_bound, self._primary_name, self._fallback_name)

    def with_structured_output(self, schema: Any, **kwargs: Any) -> _FailoverRunnable:
        p_struct = self._primary.with_structured_output(schema, **kwargs)
        f_struct = self._fallback.with_structured_output(schema, **kwargs) if self._fallback is not None else None
        return _FailoverRunnable(p_struct, f_struct, self._primary_name, self._fallback_name)


class FailoverLlmClient(LlmClient):
    """LlmClient that transparently fails over from primary provider to backup on rate limits."""

    def __init__(self, primary: LlmClient, fallback: LlmClient) -> None:
        self.primary = primary
        self.fallback = fallback
        self.backend_name = f"{primary.backend_name}->{fallback.backend_name}"

    def is_configured(self) -> bool:
        return self.primary.is_configured() or self.fallback.is_configured()

    def get_chat_model(
        self, model_name: Optional[str] = None, temperature: Optional[float] = None
    ) -> Any:
        p_model = self.primary.get_chat_model(model_name=model_name, temperature=temperature)
        f_model = self.fallback.get_chat_model(model_name=None, temperature=temperature)
        if p_model is None:
            return f_model
        if f_model is None:
            return p_model
        return FailoverChatModel(p_model, f_model, self.primary.backend_name, self.fallback.backend_name)

    def invoke_messages(
        self,
        messages: Any,
        model_name: Optional[str] = None,
        tools: Optional[List[Any]] = None,
    ) -> Any:
        try:
            return self.primary.invoke_messages(messages, model_name=model_name, tools=tools)
        except BudgetExceededError:
            raise
        except Exception as exc:
            if not is_failover_worthy_error(exc):
                raise
            logger.warning(
                f"Primary LLM ({self.primary.backend_name}) failed ({redact_secrets(str(exc)[:180])}); "
                f"failing over to {self.fallback.backend_name}."
            )
            return self.fallback.invoke_messages(messages, model_name=None, tools=tools)

    def status_summary(self) -> Dict[str, Any]:
        return {
            "backend": self.backend_name,
            "configured": self.is_configured(),
            "primary": self.primary.status_summary(),
            "fallback": self.fallback.status_summary(),
        }


def _select_single_llm_client(choice: str, cloud_allowed: bool) -> Optional[LlmClient]:
    if choice == "vertexai":
        if not cloud_allowed:
            raise CloudPrivacyError(
                "Vertex AI LLM call refused: project has `cloud_index_allowed: false` in projects.yaml."
            )
        return VertexLlmClient()
    if choice == "huggingface":
        if not cloud_allowed:
            raise CloudPrivacyError(
                "Hugging Face LLM call refused: project has `cloud_index_allowed: false` in projects.yaml."
            )
        hf_client = HuggingFaceLlmClient()
        return hf_client if hf_client.is_configured() else None
    if choice in ("gemini_api", "local"):
        if not cloud_allowed:
            return None
        client = GeminiApiLlmClient()
        return client if client.is_configured() else None

    # auto mode: prefer Vertex AI via ADC, else Gemini Developer API key, else Hugging Face token
    if cloud_allowed and get_gcp_project_id():
        adc = check_adc_status()
        if adc.get("adc_ready"):
            return VertexLlmClient()
    if cloud_allowed and is_valid_gemini_api_key():
        return GeminiApiLlmClient()
    if cloud_allowed and is_valid_hf_api_token():
        return HuggingFaceLlmClient()
    return None


def get_llm_client(
    backend: Optional[str] = None,
    cloud_allowed: bool = True,
    failover_backend: Optional[str] = None,
) -> Optional[LlmClient]:
    choice = get_llm_backend(backend)
    primary = _select_single_llm_client(choice, cloud_allowed)

    fb_choice = get_llm_failover_backend(failover_backend)
    if not fb_choice or not cloud_allowed:
        return primary

    if fb_choice == "auto":
        if primary is not None and primary.backend_name == "huggingface":
            fb_choice = "gemini_api"
        else:
            fb_choice = "huggingface"

    fallback = _select_single_llm_client(fb_choice, cloud_allowed)
    if primary is None:
        return fallback
    if fallback is None or fallback.backend_name == primary.backend_name:
        return primary
    return FailoverLlmClient(primary=primary, fallback=fallback)


def get_embedding_client(
    backend: Optional[str] = None, cloud_allowed: bool = True
) -> EmbeddingClient:
    choice = get_embedding_backend(backend)
    if choice == "vertexai":
        if not cloud_allowed:
            raise CloudPrivacyError(
                "Vertex AI embedding call refused: project has `cloud_index_allowed: false` in projects.yaml."
            )
        return VertexEmbeddingClient()
    if choice in ("gemini_api", "local"):
        if not cloud_allowed:
            return _LocalOnlyFallbackEmbeddingClient()
        client = GeminiApiEmbeddingClient()
        return client if client.is_configured() else _LocalOnlyFallbackEmbeddingClient()

    # auto mode: prefer Vertex AI via ADC when configured, else Gemini Developer API key (with local fallback)
    if cloud_allowed and get_gcp_project_id():
        adc = check_adc_status()
        if adc.get("adc_ready"):
            return VertexEmbeddingClient()
    if cloud_allowed:
        return GeminiApiEmbeddingClient()
    return _LocalOnlyFallbackEmbeddingClient()


class _LocalOnlyFallbackEmbeddingClient(EmbeddingClient):
    """Deterministic 768-D local-only embedder used when cloud indexing is disallowed."""

    backend_name = "local_only"

    def is_configured(self) -> bool:
        return False

    def embed_query(self, text: str):
        from backend.cloud.local_impl import VECTOR_DIMENSION, deterministic_fallback_embedding

        return deterministic_fallback_embedding(text, VECTOR_DIMENSION)

    def embed_documents(self, texts):
        from backend.cloud.local_impl import VECTOR_DIMENSION, deterministic_fallback_embedding

        return [deterministic_fallback_embedding(t, VECTOR_DIMENSION) for t in texts]

    def status_summary(self):
        return {"backend": "local_only", "configured": False, "dimension": 768}


def get_code_store(
    project_name: Optional[str] = None,
    config_path: Optional[str] = None,
    backend: Optional[str] = None,
    require_cloud_if_gcp: bool = False,
):
    """
    Return the active Codebase RAG store, strictly enforcing `cloud_index_allowed`
    from `projects.yaml` before allowing BigQuery storage.
    """
    from project_init.store import PostgresCodeStore

    vec_backend = get_vector_backend(backend)
    if vec_backend != "gcp":
        return PostgresCodeStore()

    if project_name:
        from project_init.config import get_project_config

        cfg = get_project_config(project_name, config_path=config_path)
        if not cfg.cloud_index_allowed:
            if require_cloud_if_gcp:
                raise CloudPrivacyError(
                    f"Cloud indexing refused for project '{project_name}': "
                    "`cloud_index_allowed` is false in projects.yaml."
                )
            return PostgresCodeStore()
        return BigQueryCodeVectorStore()

    # Without an explicit project name, check if any configured project permits cloud indexing
    from project_init.config import load_projects_config

    configs = load_projects_config(config_path=config_path)
    if any(c.cloud_index_allowed for c in configs):
        return BigQueryCodeVectorStore()
    return PostgresCodeStore()
