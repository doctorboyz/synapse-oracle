"""MTP RAG LINE bot — ตอบคำถามจากความรู้ scope mtp เท่านั้น (ไม่ ingest)

แยกจาก line_handler หลัก (ingest bot) ตามคำสั่งคุณหมอ 29/10/69:
ทุกข้อความถือเป็นคำถาม → search source_project="mtp" → LLM ตอบพร้อม 📚 ที่มา
ตอบเฉพาะ userId ใน env MTP_LINE_ALLOWED_USERS (comma-separated) — คนอื่นเงียบ
Endpoint: POST /api/mtp-line-webhook
"""
import logging
import os

log = logging.getLogger("synapse.mtp_line")


def _allowed_users() -> set[str]:
    raw = os.environ.get("MTP_LINE_ALLOWED_USERS", "")
    return {u.strip() for u in raw.split(",") if u.strip()}


async def _search_mtp(text: str, pg, settings, limit: int = 6) -> list[dict]:
    """Hybrid search เฉพาะความรู้ scope MTP (source_project=mtp)."""
    from src.embed.ollama import OllamaEmbedder
    from src.retrieve.hybrid_search import HybridSearch

    try:
        embedder = OllamaEmbedder(settings)
        searcher = HybridSearch(pg, embedder=embedder)
        return await searcher.search(text, source_project="mtp", limit=limit)
    except Exception as e:
        log.warning("mtp_line hybrid search failed: %s", e)
        # Fallback: FTS ทั้ง vault (LLM ยังอ่าน source_project จากที่มาเองได้)
        try:
            return await pg.search_fts(text, limit=limit)
        except Exception as e2:
            log.warning("mtp_line FTS fallback also failed: %s", e2)
            return []


async def _answer_mtp(text: str, pg, settings, limit: int = 6) -> str:
    """Search MTP knowledge + answer via Ollama LLM (cloud-first ของบ้าน) with citations."""
    from src.api.line_handler import _format_source_context, _format_source_line, _strip_markdown

    results = await _search_mtp(text, pg, settings, limit=limit)
    if not results:
        return (
            "🤖 ยังไม่พบข้อมูล MTP ที่เกี่ยวข้องกับคำถามนี้ครับ "
            "ลองถามด้วยคำอื่น หรือถ้าเป็นเรื่องใหม่ที่ยังไม่มีในคลัง "
            "ส่งเอกสาร/โน้ตให้ผมเพิ่มได้เลยครับ"
        )

    context = "\n\n".join(_format_source_context(i, doc) for i, doc in enumerate(results, 1))
    model = os.environ.get("MTP_LINE_MODEL", "glm-5.3-flash:cloud")
    base = (getattr(settings, "ollama_url", "") or "http://host.docker.internal:11434").rstrip("/")

    system = (
        "You are the MTP knowledge assistant for Dr. Boy (surgeon + medical director at "
        "Masterpiece Hospital, MTP). Answer using ONLY the provided context documents "
        "(MTP onboarding knowledge base). If the context doesn't contain the answer, "
        "say so honestly. Answer in Thai when the user asks in Thai. "
        "Be concise but complete. "
        "Do NOT use markdown formatting (no **bold**, no headers) — plain text only, "
        "use • for bullet points."
    )
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": f"Context:\n{context}\n\nQuestion: {text}\n\nAnswer:"},
    ]
    try:
        answer = await _ollama_chat(base, model, messages)
        # ไม่แนบรายการที่มา — ความรู้ทั้งหมดมาจาก scope MTP เท่านั้น (คำสั่งคุณหมอ 30/10)
        return _strip_markdown(answer)
    except Exception as e:
        log.warning("mtp_line Ollama Q&A failed: %s", e)
        lines = [_format_source_line(i, r) for i, r in enumerate(results, 1)]
        return "🔍 ผลการค้นหา:\n" + "\n".join(lines)


async def _ollama_chat(base_url: str, model: str, messages: list[dict], max_tokens: int = 800) -> str:
    """เรียก LLM ผ่าน Ollama OpenAI-compat endpoint (cloud-first :cloud ของบ้าน — ไม่ใช้ OpenRouter).
    default model = gemma4:cloud (benchmark บ้าน 4/10: งานสรุปแชทไทยเร็วสุด 0.7-0.9 วิ และไม่คิดยาวเหมือน glm)"""
    import httpx

    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0.3,
        "max_tokens": max_tokens,
    }
    async with httpx.AsyncClient(timeout=90) as client:
        resp = await client.post(f"{base_url}/v1/chat/completions", json=payload)
        resp.raise_for_status()
        content = (resp.json()["choices"][0]["message"].get("content") or "").strip()
        if not content:
            # reasoning-style models (glm) อาจกิน token จนหมดก่อนเขียน content — โยนเพื่อ fallback ผลค้นหา
            raise ValueError("empty content from LLM (reasoning consumed the budget?)")
        return content


async def process_mtp_line_events(events, pg, settings) -> dict:
    """Handle LINE events: ตอบคำถาม MTP เฉพาะ allowed users, เงียบกับคนอื่น."""
    from src.api.line_handler import _send_reply

    access_token = settings.line_channel_access_token if settings else ""
    allowed = _allowed_users()
    answered = ignored = 0

    for event in events or []:
        try:
            if event.get("type") != "message":
                continue
            if (event.get("message") or {}).get("type") != "text":
                continue
            user_id = (event.get("source") or {}).get("userId", "")
            if allowed and user_id not in allowed:
                ignored += 1
                log.info("mtp_line: ignored non-allowed user=%s", user_id[:8] + "…")
                continue
            text = ((event.get("message") or {}).get("text") or "").strip()
            if not text:
                continue
            answer = await _answer_mtp(text, pg, settings)
            reply_token = event.get("replyToken", "")
            if access_token and reply_token:
                await _send_reply(access_token, reply_token, answer)
            answered += 1
        except Exception as e:
            log.warning("mtp_line: event failed (non-fatal): %s", e)

    return {"answered": answered, "ignored": ignored}