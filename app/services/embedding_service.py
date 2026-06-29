"""
Embedding 서비스 — 씬 텍스트를 벡터화하여 Supabase pgvector에 저장/검색
"""
import logging
from typing import Optional

logger = logging.getLogger(__name__)

_EMBED_MODEL = "text-multilingual-embedding-002"
_EMBED_DIM = 768
_BATCH_SIZE = 5


async def generate_embeddings(texts: list[str]) -> list[list[float]]:
    from app.services.vertex_ai_service import _ensure_genai_init
    client = _ensure_genai_init()
    if not client:
        return []

    results: list[list[float]] = []
    for i in range(0, len(texts), _BATCH_SIZE):
        batch = texts[i:i + _BATCH_SIZE]
        try:
            resp = client.models.embed_content(
                model=_EMBED_MODEL,
                contents=batch,
            )
            for emb in resp.embeddings:
                results.append(list(emb.values))
        except Exception as e:
            logger.warning(f"Embedding batch {i} failed: {e}")
            results.extend([[0.0] * _EMBED_DIM] * len(batch))
    return results


async def index_scene_embeddings(
    content_id: str,
    scenes: list,
    context_text: str = "",
) -> None:
    from app.core.supabase_client import get_supabase
    sb = get_supabase()
    if not sb:
        return

    texts = []
    scene_metas = []
    for s in scenes:
        sd = s if isinstance(s, dict) else s.model_dump()
        text = sd.get("text") or sd.get("summary") or ""
        if not text and context_text:
            off = sd.get("offset", 0)
            sz = sd.get("size", 0)
            if sz > 0:
                text = context_text[off:off + sz]
        if not text:
            continue
        texts.append(text[:2000])
        scene_metas.append(sd)

    if not texts:
        return

    embeddings = await generate_embeddings(texts)
    if not embeddings:
        return

    rows = []
    for meta, emb in zip(scene_metas, embeddings):
        rows.append({
            "content_id": content_id,
            "scene_id": meta.get("scene_id", ""),
            "event_id": meta.get("event_id") or None,
            "event_stage": meta.get("event_stage") or 0.0,
            "text": texts[scene_metas.index(meta)][:5000],
            "embedding": emb,
        })

    try:
        sb.table("scene_embeddings").upsert(
            rows, on_conflict="content_id,scene_id"
        ).execute()
        logger.info(f"Indexed {len(rows)} scene embeddings for content={content_id}")
    except Exception as e:
        logger.warning(f"Embedding upsert failed: {e}")


async def search_similar_scenes(
    content_id: str,
    query_text: str,
    top_k: int = 3,
) -> list[dict]:
    from app.core.supabase_client import get_supabase
    sb = get_supabase()
    if not sb:
        return []

    embeddings = await generate_embeddings([query_text[:2000]])
    if not embeddings or not embeddings[0]:
        return []

    try:
        resp = sb.rpc("match_scene_embeddings", {
            "query_embedding": embeddings[0],
            "match_count": top_k,
            "filter_content_id": content_id,
        }).execute()
        return resp.data or []
    except Exception as e:
        logger.warning(f"Vector search failed: {e}")
        return []
