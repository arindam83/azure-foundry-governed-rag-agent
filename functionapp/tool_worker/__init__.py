"""Azure Function queue worker for Foundry hosted tool calls."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import azure.functions as func
from azure.identity import DefaultAzureCredential, get_bearer_token_provider
from azure.search.documents import SearchClient
from azure.search.documents.models import VectorizedQuery
from openai import AzureOpenAI


def _settings() -> dict[str, str]:
    """Read required Azure endpoint and deployment settings from the Function App environment."""
    return {
        "storage_url": os.environ["AZURE_STORAGE_ACCOUNT_URL"],
        "search_endpoint": os.environ["AZURE_SEARCH_ENDPOINT"],
        "search_index": os.getenv("AZURE_SEARCH_INDEX", "architecture-policies"),
        "model_endpoint": os.environ["AZURE_MODEL_ENDPOINT"],
        "embedding_deployment": os.environ["AZURE_EMBEDDING_DEPLOYMENT"],
        "openai_api_version": os.getenv("AZURE_OPENAI_API_VERSION", "2025-04-01-preview"),
    }


def _retrieve(settings: dict[str, str], credential: DefaultAzureCredential, query: str, top: int = 2) -> list[dict[str, object]]:
    """Execute the same hybrid Azure AI Search retrieval used by the local RAG runner."""
    token_provider = get_bearer_token_provider(credential, "https://cognitiveservices.azure.com/.default")
    model_client = AzureOpenAI(
        azure_endpoint=settings["model_endpoint"],
        api_version=settings["openai_api_version"],
        azure_ad_token_provider=token_provider,
    )
    embedding = model_client.embeddings.create(model=settings["embedding_deployment"], input=query)
    vector = embedding.data[0].embedding
    search = SearchClient(settings["search_endpoint"], settings["search_index"], credential)
    vector_query = VectorizedQuery(vector=vector, k_nearest_neighbors=top, fields="content_vector")
    results = search.search(
        search_text=query,
        vector_queries=[vector_query],
        select=["content", "source", "chunk_index"],
        top=top,
    )
    return [dict(result) for result in results]


def estimate_monthly_cost(
    *,
    search_tier: str = "free",
    search_hours: int = 730,
    blob_gb: float = 0,
    safety_text_records: int = 0,
    log_ingestion_gb: float = 0,
) -> dict[str, float]:
    """Return the illustrative POC cost breakdown used by the local runner."""
    if search_hours < 0 or blob_gb < 0 or safety_text_records < 0 or log_ingestion_gb < 0:
        raise ValueError("Usage values cannot be negative")
    search_hourly = {"free": 0.0, "basic": 0.101}
    if search_tier not in search_hourly:
        raise ValueError("search_tier must be 'free' or 'basic'")
    lines = {
        "search": search_hourly[search_tier] * search_hours,
        "blob_storage": 0.0184 * blob_gb,
        "content_safety": max(0, safety_text_records - 5000) / 1000 * 0.38,
        "log_ingestion": 2.76 * log_ingestion_gb,
    }
    lines["estimated_total"] = sum(lines.values())
    return {name: round(amount, 4) for name, amount in lines.items()}


def main(message: func.QueueMessage, output: func.Out[str]) -> None:
    """Dispatch a Foundry queue tool request and return JSON on the output queue."""
    try:
        request = json.loads(message.get_body().decode("utf-8"))
    except Exception:
        logging.exception("Invalid Azure Function tool request")
        output.set(json.dumps({"error": "invalid_request"}))
        return

    credential = DefaultAzureCredential()
    settings = _settings()
    function_name = str(request.get("name") or request.get("function_name") or "")

    if function_name in {"search_architecture_policies", "search"}:
        arguments = request.get("arguments") or {}
        query = str(arguments.get("query") or "").strip()
        top = min(max(int(arguments.get("top_k") or 2), 1), 2)
        if not query:
            output.set(json.dumps({"error": "query_required"}))
            return
        results = _retrieve(settings, credential, query, top)
        excerpts = [
            {
                "source_id": f"[{item.get('source')}#{item.get('chunk_index')}]",
                "content": item.get("content", "")[:1200],
                "score": item.get("@search.score"),
            }
            for item in results
        ]
        output.set(json.dumps({"request_id": request.get("id"), "results": excerpts}))
        return

    if function_name in {"estimate_poc_monthly_cost", "cost"}:
        arguments = request.get("arguments") or {}
        try:
            estimate = estimate_monthly_cost(**arguments)
        except Exception:
            logging.exception("Invalid cost tool arguments")
            output.set(json.dumps({"error": "invalid_cost_arguments"}))
            return
        output.set(json.dumps({"request_id": request.get("id"), "currency": "USD", "estimate": estimate}))
        return

    output.set(json.dumps({"request_id": request.get("id"), "error": "unsupported_function"}))


def health(req: func.HttpRequest) -> func.HttpResponse:
    """Return a simple HTTP health response for deployment diagnostics."""
    return func.HttpResponse("hosted-tool-worker healthy", status_code=200)
