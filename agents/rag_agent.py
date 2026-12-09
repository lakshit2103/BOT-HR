from utils.logger import get_logger
from utils.vector_store import get_retriever
from config.llm_factory import get_llm

import math
import os
from huggingface_hub import InferenceClient

logger = get_logger("rag")
llm = get_llm()

# ─────────────────────────────────────────
# Cross-Encoder reranker (via HF InferenceClient)
# ─────────────────────────────────────────

HF_API_TOKEN = os.getenv("HF_API_TOKEN")

try:
    _hf_client = InferenceClient(
        provider="hf-inference",
        api_key=HF_API_TOKEN,
    )
    logger.info("HF InferenceClient initialized successfully")
except Exception as e:
    _hf_client = None
    logger.warning(f"HF InferenceClient failed to initialize: {e} — reranking will be skipped")

# Threshold after sigmoid normalization (0.0 – 1.0 scale)
RERANK_THRESHOLD = 0.95


def sigmoid(x: float) -> float:
    """Map a raw cross-encoder score to [0, 1]."""
    return 1.0 / (1.0 + math.exp(-x))


def rerank_docs(query: str, docs: list) -> list:
    """
    Score every retrieved chunk via HF InferenceClient (bge-reranker-v2-m3),
    normalise with sigmoid, then keep only chunks whose
    normalised score >= RERANK_THRESHOLD.

    Falls back to the original list when the API is unavailable
    or all chunks are filtered out.
    """
    if not docs:
        return docs

    if _hf_client is None:
        logger.warning("HF InferenceClient not available — reranking will be skipped")
        return docs

    scored = []

    for doc in docs:
        try:
            # bge-reranker expects "query [SEP] passage" as a single input
            combined = f"{query} [SEP] {doc.page_content}"

            result = _hf_client.text_classification(
                combined,
                model="BAAI/bge-reranker-v2-m3",
            )

            # result is a list of ClassificationOutput sorted by score desc
            # LABEL_1 = relevant, LABEL_0 = not relevant
            scores_dict = {r.label: r.score for r in result}
            raw = scores_dict.get("LABEL_1", scores_dict.get("score", 0.0))

        except Exception as e:
            logger.error(f"HF reranker API call failed for chunk: {e}")
            raw = 0.0

        norm_score = sigmoid(float(raw))
        doc.metadata["rerank_score_raw"]  = round(float(raw), 4)
        doc.metadata["rerank_score_norm"] = round(norm_score, 4)
        scored.append((norm_score, doc))
        logger.info(
            f"Chunk '{doc.metadata.get('policy','?')} — "
            f"{doc.metadata.get('section','?')}' | "
            f"raw={raw:.4f} | sigmoid={norm_score:.4f}"
        )

    # Sort highest-score first
    scored.sort(key=lambda x: x[0], reverse=True)

    # Apply threshold
    filtered = [doc for score, doc in scored if score >= RERANK_THRESHOLD]

    if not filtered:
        logger.warning(
            f"All chunks scored below threshold {RERANK_THRESHOLD}. "
            "Falling back to top-1 chunk to avoid empty context."
        )
        filtered = [scored[0][1]]

    logger.info(
        f"Reranking: {len(docs)} retrieved → "
        f"{len(filtered)} passed threshold {RERANK_THRESHOLD}"
    )
    return filtered


# ─────────────────────────────────────────
# RAG agent
# ─────────────────────────────────────────

def rag_agent(state):
    logger.info("RAG agent started")

    query = state["query"]
    chat_history = state.get("chat_history", [])

    # ── 1. Rewrite vague follow-up queries ──────────────────────────────────
    vague_triggers = [
        "what is the policy", "tell me more", "explain that",
        "what does it say", "elaborate", "the policy", "more details"
    ]
    is_vague = any(t in query.lower() for t in vague_triggers)

    if is_vague and chat_history:
        recent = chat_history[-6:]
        history_text = "\n".join(f"{r.upper()}: {c}" for r, c in recent)

        rewrite_prompt = f"""
Given this conversation history:
{history_text}

The user now asks: "{query}"

Rewrite this as a specific, standalone search query that captures what the user is actually asking about.
Return ONLY the rewritten query, nothing else.
"""
        rewritten = llm.invoke(rewrite_prompt).content.strip()
        logger.info(f"Rewritten query: '{query}' → '{rewritten}'")
        query = rewritten

    logger.info(f"Final search query: {query}")

    # ── 2. First-stage retrieval (vector similarity / MMR) ──────────────────
    retriever = get_retriever()
    docs = retriever.invoke(query)
    logger.info(f"Retrieved chunks (before reranking): {len(docs)}")

    # ── 3. Cross-encoder reranking via HF InferenceClient + sigmoid threshold ─
    docs = rerank_docs(query, docs)
    logger.info(f"Chunks after reranking: {len(docs)}")

    # ── 4. Build context for the summariser ─────────────────────────────────
    context = "\n\n".join(d.page_content for d in docs)
    citations = [
        f"{d.metadata.get('policy', 'Unknown')} — {d.metadata.get('section', '')}"
        for d in docs
    ]
    chunks = [d.page_content for d in docs]

    return {
        "rag_context": context,
        "policy_citations": citations,
        "rag_chunks": chunks,
    }