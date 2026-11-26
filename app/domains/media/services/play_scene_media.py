"""플레이 장면 그림·영상의 재료 — 원작 도서관 플레이 세션(play_sessions)에서 꺼낸다.

예전 장면 그림·영상은 옛 게임 세션(gameSessions)과 콘텐츠의 인물 목록에 기대고 있어
원작 도서관 교체 때 함께 지워졌다(2026-11-26 되살림). 생성 로직은 그대로 쓰고,
'어떤 장면·어떤 인물인가'만 여기서 새 세션 모양으로 만들어 넘긴다.
"""
from app.core.errors import AppError
from app.domains.canon.store import get_canon_store
from app.domains.media.services.canon_media_service import build_service as build_canon_media
from app.domains.play.repo import FirestoreSessionRepo
from app.models.image import MAX_CHAR_REFS
from app.shared.moderation_service import nsfw_unfiltered


async def play_scene_inputs(db, uid: str, session_id: str) -> dict:
    """반환: content_id, scene(옛 생성기가 읽는 모양), chars_info, ref_urls, is_adult."""
    session = FirestoreSessionRepo(db).get(session_id)
    if not session or uid not in (session.get("members") or []):
        raise AppError("SESSION_NOT_FOUND")
    last = session.get("last_scene") or {}
    if not last.get("narration") and not last.get("dialogue"):
        raise AppError("SCENE_DATA_EMPTY")
    content_id = session["content_id"]
    store = get_canon_store()
    if store is None:
        raise AppError("CANON_STORE_UNAVAILABLE")
    cards = {c["character_id"]: c for c in await store.get("canon_characters", content_id)}
    ids = [cid for cid in session.get("present") or [] if cid in cards][:MAX_CHAR_REFS]
    media = build_canon_media(db).get_many(content_id, ids)

    chars_info = []
    for cid in ids:
        voice = (media.get(cid) or {}).get("voice") or {}
        image = (media.get(cid) or {}).get("image_url")
        chars_info.append({
            "character_id": cid,
            "name": cards[cid]["name"],
            "appearance": cards[cid].get("description", ""),
            "gender": voice.get("gender", ""),
            "age_group": voice.get("age_group", ""),
            "base_image_url": image if image and image.startswith("http") else None,
        })
    # 참조 그림이 있는 인물을 앞에 둔다 — 프롬프트의 '몇 번째 그림' 번호와 ref_urls 순서가 맞아야 한다
    chars_info.sort(key=lambda c: 0 if c["base_image_url"] else 1)

    language = session.get("language") or "ko"
    tts_configs = []
    for d in last.get("dialogue") or []:
        voice = (media.get(d.get("character_id") or "") or {}).get("voice") or {}
        if d.get("text"):
            tts_configs.append({
                "text": d["text"], "tone": voice.get("tone", "차분"), "pitch": 0.0, "speed": 1.0,
                "language": language, "gender": voice.get("gender", "female"),
                "age_group": voice.get("age_group", "성인"),
            })
    scene = {
        "situation": last.get("narration", ""),
        "dialogue": [{"character_id": d.get("character_id") or "", "action": ""} for d in last.get("dialogue") or []],
        "tts_configs": tts_configs,
    }
    return {
        "session": session, "content_id": content_id, "scene": scene, "chars_info": chars_info,
        "ref_urls": [c["base_image_url"] for c in chars_info if c["base_image_url"]],
        # 성인 작품이거나 이 판 참가자 모두가 NSFW 필터를 해제했으면 안전 호출·모델 안전 설정을 푼다
        "is_adult": bool(session.get("is_adult")) or all(nsfw_unfiltered(db, m) for m in session.get("members") or [uid]),
        "scene_id": f"{session_id}:{session.get('turn', 0)}",
    }


def set_scene_background(db, session_id: str, url: str) -> None:
    """장면 그림을 그 판의 지금 장면 배경으로 남긴다(다시 열어도 보이게)."""
    db.collection("play_sessions").document(session_id).update({"last_scene.background_image_url": url})
