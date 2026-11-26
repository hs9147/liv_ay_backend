"""플레이 엔진 — 원작 시점(pointer) + 자유플레이.

한 턴: 도서관 조립(시점까지) + 판의 사실 + 인물 상태 + 최근 장면 + 이번 행동 → LLM 장면 JSON.
- 시점은 앞으로만, 한 턴에 최대 +3회, 원작 회 수를 넘지 않는다. 원작에서 벗어나면 그대로 둔다.
- 판의 사실(facts)은 원작보다 우선한다. 최대 100개, 오래된 것부터 버린다.
- 감정·관계 수치는 canon character_id 기준, 0~100.
- 처음 장면에 나온 인물은 `seen`에 남기고 응답의 `new_characters`로 알린다(이미지·목소리 생성용).
- 함께하기: 한 판에 최대 4명, 각자 주인공이 있다. 누구든 턴을 내고 낸 사람이 낸다(과금).
  둘이 같은 턴을 동시에 내면 먼저 저장한 쪽만 남고 나머지는 TURN_CONFLICT로 환불된다.
예전 콘텐츠 데이터(characters·events·scenes)는 보지 않는다.
"""
from datetime import datetime, timezone
import json
import logging
import time
import uuid
from typing import Awaitable, Callable

from pydantic import ValidationError

from app.core.errors import AppError, AppPermissionError
from app.domains.canon.assemble import assemble
from app.domains.canon.build import Embed, Llm, default_embed, default_llm, parse_json
from app.domains.canon.store import CanonStore
from app.domains.canon.world import world_text
from app.domains.play.models import EMOTIONS, STATS, PlayJoinRequest, PlayStartRequest, PlayTurnRequest, Scene
from app.domains.play.repo import SessionRepo

logger = logging.getLogger(__name__)

TEXT_COIN_COST = 3
CUSTOM_TEXT_COIN_COST = 10
MAX_FACTS = 100
RECENT_SCENES = 6
MAX_POINTER_STEP = 3
BUDGET = 30_000
SELF_MODEL_BUDGET = 12_000
BASE_STAT = 50
MOOD_KEEP = 0.75          # 기분(희노애락)은 턴마다 기준점 쪽으로 1/4씩 돌아간다 — 마음(관계)은 그대로
MAX_MEMORIES = 6          # 인물마다 기억은 최근 이만큼
CHAR_CACHE_TTL = 300.0
OPENING_ACTION = "이야기를 시작한다."

SYSTEM = """너는 원작 소설을 바탕으로 한 인터랙티브 이야기의 진행자다. 플레이어(주인공)의 행동을 받아 다음 장면 하나를 쓴다.
규칙:
- 플레이어는 자유롭다. 원작과 다른 길을 가도 막지 말고 그 결과를 그럴듯하게 쓴다.
- '판의 사실'은 원작보다 우선한다. 원작과 어긋나면 판의 사실을 따른다.
- '원작 맥락'은 지금 시점까지의 원작이다. 그 뒤에 일어날 일을 인물이 알거나 서술에 흘리지 않는다.
- 인물은 원작 인물 카드의 이름을 그대로 쓴다. 원작에 없는 사람이 필요하면 새 이름을 지어도 된다.
- 주인공의 말과 행동은 플레이어가 정한다. 대사(dialogue)에 주인공을 넣지 않는다.
- 인물은 '등장인물'의 [인물 노트]대로 말하고 움직인다(말투·호칭·기질·표현 방식·하지 않는 일). 노트가 없으면 원작 카드와 행적에 맞춘다.
- '인물의 기억'(약속·응어리·빚·정·비밀)은 대사와 행동에 이어진다. 풀리지 않은 응어리는 쉽게 잊지 않는다.
- '세계'의 시대·관습·규칙·말씨·서술의 결을 지킨다. 그 세계에 없는 물건·말·생각을 들이지 않는다.
- 장소와 때는 이어진다. 이동하거나 시간이 흐르면 서술로 보여 주고 place·time을 바꾼다.
출력은 JSON 하나:
{"narration": "장면 서술(3~6문장)",
 "dialogue": [{"speaker": "인물 이름", "text": "대사", "emotion": "joy|anger|sadness|pleasure|neutral"}],
 "choices": ["다음 행동 선택지", "...", "..."],
 "chapter": 지금 장면과 가장 가까운 원작의 회 번호(정수),
 "facts": ["이번 장면으로 새로 확정된, 원작과 다른 사실(없으면 빈 배열)"],
 "changes": [{"character": "인물 이름", "joy": 0, "anger": 0, "sadness": 0, "pleasure": 0,
              "favor": 0, "hostility": 0, "trust": 0, "fear": 0}],
 "present": ["이 장면에 있는 인물 이름"],
 "place": "장면이 끝날 때 주인공이 있는 곳",
 "time": "장면이 끝날 때의 때(계절·날·시간대·날씨 중 아는 것)",
 "memories": [{"character": "인물 이름", "kind": "promise|grudge|debt|bond|secret", "note": "그 인물이 주인공에 대해 오래 기억할 일 한 줄"}]}
changes의 수치는 이번 장면에서의 증감(-20~+20)이다. joy·anger·sadness·pleasure는 지금 기분이라 시간이 지나면 가라앉고,
favor·hostility·trust·fear는 그 인물이 주인공을 향해 쌓아 온 마음이라 오래 간다.
memories는 약속·응어리·빚·정·비밀처럼 다음에 다시 만나도 남아 있을 일만 쓴다(없으면 빈 배열).
choices는 정확히 3개."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clamp(v: int) -> int:
    return max(0, min(100, v))


Charge = Callable[[str, int, str, str], dict | None]   # (uid, amount, tx_type, content_id)
Moderate = Callable[[str, str, str], Awaitable[bool]]  # (uid, text, content_id) -> allowed


class PlayEngine:
    def __init__(self, store: CanonStore, repo: SessionRepo, meta: Callable[[str], dict],
                 llm: Llm = default_llm, embed: Embed = default_embed,
                 charge: Charge | None = None, moderate: Moderate | None = None,
                 check_limit: Callable[[str], None] | None = None,
                 media: Callable[[str, list[str]], dict[str, dict]] | None = None,
                 unfiltered: Callable[[str], bool] | None = None):
        """meta(content_id) -> {"canon": {...}, "is_adult": bool, "start_chapter": int}
        media(content_id, character_ids) -> {character_id: {"status", "image_url", "voice"}} (만들어진 것만)"""
        self.store, self.repo, self.meta, self.media = store, repo, meta, media
        self.llm, self.embed = llm, embed
        self.charge, self.moderate, self.check_limit = charge, moderate, check_limit
        # unfiltered(uid): 성인 인증 후 NSFW 필터를 해제했는가 — 해제했으면 모델 안전 설정도 푼다
        self.unfiltered = unfiltered
        self._chars: dict[str, tuple[float, list[dict]]] = {}

    # ── 인물 ─────────────────────────────────────────────

    async def characters(self, content_id: str) -> list[dict]:
        hit = self._chars.get(content_id)
        if hit and time.monotonic() - hit[0] < CHAR_CACHE_TTL:
            return hit[1]
        rows = await self.store.get("canon_characters", content_id)
        self._chars[content_id] = (time.monotonic(), rows)
        return rows

    @staticmethod
    def _index(chars: list[dict]) -> dict[str, dict]:
        idx: dict[str, dict] = {}
        for c in chars:
            for k in [c["name"], *(c.get("aliases") or [])]:
                idx.setdefault(k.strip(), c)
        return idx

    # ── 시작 ─────────────────────────────────────────────

    async def start(self, uid: str, req: PlayStartRequest) -> dict:
        meta = self.meta(req.content_id)
        canon = meta.get("canon") or {}
        if canon.get("status") != "ready":
            raise AppError("CANON_NOT_READY", status=canon.get("status") or "missing")
        total = int(canon.get("chapters") or 1)
        pointer = min(req.start_chapter or meta.get("start_chapter") or 1, total)

        protagonist = await self._protagonist(req.content_id, req.protagonist_id, req.protagonist_name)
        session_id = f"play_{uuid.uuid4().hex[:12]}"
        session = {
            "host_uid": uid, "members": [uid], "players": {uid: protagonist}, "max_players": req.max_players,
            "content_id": req.content_id, "pointer": pointer, "chapters": total,
            "facts": [], "states": {}, "memories": {}, "present": [], "seen": [],
            "world": world_text(canon.get("world") or {}), "place": "", "time": "",
            "recent": [], "turn": 0, "last_scene": None, "is_adult": bool(meta.get("is_adult")),
            "created_at": _now(), "updated_at": _now(),
        }
        self.repo.create(session_id, session)
        return await self._advance(session_id, session, OPENING_ACTION)

    async def _protagonist(self, content_id: str, protagonist_id: str | None, name: str | None) -> dict:
        if protagonist_id:
            hero = next((c for c in await self.characters(content_id) if c["character_id"] == protagonist_id), None)
            if hero is None:
                raise AppError("PROTAGONIST_NOT_FOUND")
            return {"id": hero["character_id"], "name": hero["name"]}
        return {"id": None, "name": (name or "").strip() or "나"}

    async def join(self, uid: str, session_id: str, req: PlayJoinRequest) -> dict:
        """초대받은 판에 들어간다. 장면은 만들지 않는다(다음 턴부터 함께)."""
        s = self.repo.get(session_id)
        if s is None:
            raise AppError("SESSION_NOT_FOUND")
        s.pop("session_id", None)
        if uid in s["members"]:
            return self.get_session(uid, session_id)
        if len(s["members"]) >= s["max_players"]:
            raise AppError("SESSION_FULL")
        hero = await self._protagonist(s["content_id"], req.protagonist_id, req.protagonist_name)
        if any(hero["id"] and p["id"] == hero["id"] for p in s["players"].values()) or \
                any(p["name"] == hero["name"] for p in s["players"].values()):
            raise AppError("PROTAGONIST_TAKEN")
        s["members"].append(uid)
        s["players"][uid] = hero
        if not self.repo.save_if(session_id, s, s["turn"]):
            raise AppError("TURN_CONFLICT")
        return self.get_session(uid, session_id)

    # ── 턴 ───────────────────────────────────────────────

    def _load(self, uid: str, session_id: str) -> dict:
        s = self.repo.get(session_id)
        if s is None:
            raise AppError("SESSION_NOT_FOUND")
        if uid not in s["members"]:
            raise AppPermissionError("NOT_SESSION_MEMBER")
        return s

    async def turn(self, uid: str, req: PlayTurnRequest) -> dict:
        session = self._load(uid, req.session_id)
        session.pop("session_id", None)
        if req.choice is not None:
            choices = (session.get("last_scene") or {}).get("choices") or []
            if req.choice >= len(choices):
                raise AppError("INVALID_CHOICE")
            action, cost, tx, refund = choices[req.choice], TEXT_COIN_COST, "text", "text_refund"
        else:
            action, cost, tx, refund = req.text.strip(), CUSTOM_TEXT_COIN_COST, "custom_text", "custom_text_refund"
            if self.moderate and not session.get("is_adult"):
                if not await self.moderate(uid, action, session["content_id"]):
                    raise AppError("INPUT_BLOCKED")
        if self.check_limit:
            self.check_limit(uid)
        charged = self.charge(uid, -cost, tx, session["content_id"]) if self.charge else None
        if len(session["members"]) > 1:
            action = f"{session['players'][uid]['name']}: {action}"
        try:
            return await self._advance(req.session_id, session, action)
        except Exception:
            if charged and self.charge:
                try:
                    self.charge(uid, cost, refund, session["content_id"])
                except Exception:
                    logger.error(f"play refund failed (uid={uid})", exc_info=True)
            raise

    # ── 장면 만들기 ──────────────────────────────────────

    def _user_prompt(self, session: dict, canon_ctx: str, chars_by_id: dict[str, dict], action: str) -> str:
        parts = []
        if session.get("world"):
            parts.append(f"# 세계\n{session['world']}")
        parts.append(f"# 원작 맥락 (원작 {session['pointer']}회 시점)\n{canon_ctx or '(없음)'}")
        if session.get("place") or session.get("time"):
            parts.append("# 지금 장소와 때\n" + " / ".join(
                v for v in (session.get("place"), session.get("time")) if v))
        if session["facts"]:
            parts.append("# 판의 사실 (원작보다 우선)\n" + "\n".join(f"- {f}" for f in session["facts"]))
        heroes = [f"- {h['name']}" + (" (원작 인물)" if h["id"] else " (원작 밖 인물)")
                  for h in session["players"].values()]
        parts.append(("# 주인공\n" if len(heroes) == 1 else "# 주인공 일행 (함께 플레이)\n") + "\n".join(heroes))
        states, memories = [], []
        for cid in session["present"]:
            st, c = session["states"].get(cid), chars_by_id.get(cid)
            if st and c:
                states.append(f"- {c['name']}: " + ", ".join(f"{k} {st[k]}" for k in STATS))
            for m in (session.get("memories") or {}).get(cid, []):
                if c:
                    memories.append(f"- {c['name']} [{m['kind']}] {m['note']}")
        if states:
            parts.append("# 지금 장면 인물의 기분·주인공을 향한 마음 (0~100, 기준 50)\n" + "\n".join(states))
        if memories:
            parts.append("# 인물의 기억 (주인공에 대해)\n" + "\n".join(memories))
        if session["recent"]:
            parts.append("# 최근 장면\n" + "\n".join(
                f"- [행동] {r['action']} → {r['narration']}" for r in session["recent"][-RECENT_SCENES:]))
        parts.append(f"# 이번 행동\n{action}")
        return "\n\n".join(parts)

    def _relaxed(self, session: dict) -> bool:
        """모델 안전 설정을 풀어도 되는가: 성인 작품이거나, 이 판의 모든 참가자가 NSFW 필터를
        해제했을 때. 장면은 같은 판 사람 모두가 보므로 한 사람 설정으로 풀지 않는다."""
        if session.get("is_adult"):
            return True
        return bool(self.unfiltered) and all(self.unfiltered(m) for m in session.get("members") or [])

    async def _scene(self, system: str, user: str, is_adult: bool = False) -> Scene:
        last: Exception | None = None
        for _ in (1, 2):
            try:
                return Scene.model_validate(parse_json(await self.llm(system, user, 4096, is_adult=is_adult)))
            except (ValueError, ValidationError, json.JSONDecodeError) as e:
                last = e
                logger.warning(f"play scene parse failed: {e}")
        raise AppError("SCENE_GENERATION_FAILED") from last

    async def _advance(self, session_id: str, session: dict, action: str) -> dict:
        from app.shared.self_model import self_model_requested

        chars = await self.characters(session["content_id"])
        by_id = {c["character_id"]: c for c in chars}
        idx = self._index(chars)
        heroes = {h["id"] for h in session["players"].values() if h["id"]}
        last = session.get("last_scene") or {}
        names = [by_id[cid]["name"] for cid in [*session["present"], *heroes] if cid in by_id]
        if "world" not in session:          # 세계 노트 전에 시작한 판은 한 번 채운다
            session["world"] = world_text((self.meta(session["content_id"]).get("canon") or {}).get("world") or {})
        canon_ctx = await assemble(
            self.store, session["content_id"], session["pointer"],
            scene_text=f"{last.get('narration', '')}\n{action}", names=names,
            budget=SELF_MODEL_BUDGET if self_model_requested() else BUDGET, embed=self.embed,
            place=session.get("place") or "")
        scene = await self._scene(SYSTEM, self._user_prompt(session, canon_ctx, by_id, action),
                                  is_adult=self._relaxed(session))

        # 시점: 앞으로만, 한 턴 최대 +3, 원작 회 수 이내
        if scene.chapter > session["pointer"]:
            session["pointer"] = min(scene.chapter, session["pointer"] + MAX_POINTER_STEP, session["chapters"])
        session["facts"] = (session["facts"] + [f.strip() for f in scene.facts if f.strip()])[-MAX_FACTS:]
        if scene.place.strip():
            session["place"] = scene.place.strip()[:100]
        if scene.time.strip():
            session["time"] = scene.time.strip()[:100]

        present = []
        for n in scene.present + [d.speaker for d in scene.dialogue]:
            c = idx.get(n.strip())
            if c and c["character_id"] not in heroes and c["character_id"] not in present:
                present.append(c["character_id"])
        for st in session["states"].values():           # 기분은 가라앉고 마음은 남는다
            for k in EMOTIONS:
                st[k] = round(BASE_STAT + (st[k] - BASE_STAT) * MOOD_KEEP)
        for ch in scene.changes:
            c = idx.get(ch.character.strip())
            if not c or c["character_id"] in heroes:
                continue
            st = session["states"].setdefault(c["character_id"], {k: BASE_STAT for k in STATS})
            for k in STATS:
                st[k] = _clamp(st[k] + max(-20, min(20, getattr(ch, k))))
        for cid in present:
            session["states"].setdefault(cid, {k: BASE_STAT for k in STATS})
        mem = session.setdefault("memories", {})
        for m in scene.memories:
            c = idx.get(m.character.strip())
            if c and c["character_id"] not in heroes and m.note.strip():
                mem[c["character_id"]] = (mem.get(c["character_id"], []) + [
                    {"kind": m.kind, "note": m.note.strip()[:200], "turn": session["turn"] + 1}])[-MAX_MEMORIES:]
        new_chars = [cid for cid in present if cid not in session["seen"]]
        session["seen"] += new_chars
        session["present"] = present

        out_scene = {
            "narration": scene.narration,
            "dialogue": [{"speaker": d.speaker, "character_id": (idx.get(d.speaker.strip()) or {}).get("character_id"),
                          "text": d.text, "emotion": d.emotion} for d in scene.dialogue],
            "choices": scene.choices,
            "place": session.get("place") or "",
            "time": session.get("time") or "",
        }
        expected = session["turn"]
        session["turn"] += 1
        session["last_scene"] = out_scene
        session["recent"] = (session["recent"] + [{"action": action, "narration": scene.narration[:400]}])[-RECENT_SCENES:]
        session["updated_at"] = _now()
        if not self.repo.save_if(session_id, session, expected):
            raise AppError("TURN_CONFLICT")
        self.repo.add_turn(session_id, session["turn"], {"action": action, "scene": out_scene,
                                                         "pointer": session["pointer"], "at": session["updated_at"]})
        media = self.media(session["content_id"], present) if (self.media and present) else {}
        return {
            "session_id": session_id, "turn": session["turn"], "pointer": session["pointer"],
            "chapters": session["chapters"], "scene": out_scene,
            # image_url·voice가 없으면 아직 안 만든 것 — 앱이 /canon/media로 만들게 한다
            "present": [{"character_id": cid, "name": by_id[cid]["name"], **session["states"][cid],
                         "image_url": (media.get(cid) or {}).get("image_url"),
                         "voice": (media.get(cid) or {}).get("voice")} for cid in present],
            "new_characters": [{"character_id": cid, "name": by_id[cid]["name"]} for cid in new_chars],
            "facts": session["facts"][-5:],
        }

    # ── 목록·조회·삭제 ───────────────────────────────────

    def list_sessions(self, uid: str) -> list[dict]:
        return [{**{k: s.get(k) for k in ("session_id", "content_id", "pointer", "chapters", "turn",
                                          "max_players", "updated_at")},
                 "protagonist": s["players"].get(uid), "players": len(s["members"])}
                for s in self.repo.list_for_user(uid)]

    def get_session(self, uid: str, session_id: str) -> dict:
        s = self._load(uid, session_id)
        return {**{k: s.get(k) for k in ("session_id", "content_id", "pointer", "chapters", "turn", "host_uid",
                                         "max_players", "facts", "states", "memories", "present", "place", "time",
                                         "last_scene",
                                         "updated_at")},
                "protagonist": s["players"].get(uid), "players": list(s["players"].values())}

    def delete_session(self, uid: str, session_id: str) -> None:
        """방장은 판을 지우고, 함께하던 사람은 판에서 나간다."""
        s = self._load(uid, session_id)
        s.pop("session_id", None)
        if s["host_uid"] == uid:
            self.repo.delete(session_id)
            return
        s["members"].remove(uid)
        s["players"].pop(uid, None)
        if not self.repo.save_if(session_id, s, s["turn"]):
            raise AppError("TURN_CONFLICT")
