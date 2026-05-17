"""
v1.6 통합 테스트 — 로그인 / 콘텐츠 생성 / 게임플레이 흐름
외부 의존성(Firebase, Vertex AI, Supabase)은 모두 Mock 처리
"""
import sys
import types
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch, call
import json

import pytest

# ── Google Cloud / Firebase 모듈 Mock ────────────────────────────
for _mod in [
    "google", "google.cloud", "google.cloud.firestore", "google.cloud.firestore_v1",
    "firebase_admin", "firebase_admin.auth", "firebase_admin.firestore",
    "vertexai", "vertexai.generative_models", "vertexai.language_models",
]:
    if _mod not in sys.modules:
        sys.modules[_mod] = types.ModuleType(_mod)

_fc = sys.modules["google.cloud.firestore"]
_fc.Client = MagicMock
_fc.Increment = MagicMock
_fc.DocumentReference = MagicMock
_fc.Transaction = MagicMock


# ── 임포트 ──────────────────────────────────────────────────────
from app.models.content import Event, CharacterRelationship
from app.models.game import Layer2State, GameStartRequest, GameNextRequest
from app.services.story_manager import StoryManager, STAGE_NAMES
from app.services.context_builder import ContextBuilder
from app.services.rag_service import _build_chunks, _cosine


# ════════════════════════════════════════════════════════════════
# 1. 로그인 플로우 — UserService / Auth 로직
# ════════════════════════════════════════════════════════════════

class TestLoginFlow:
    """Firebase UID로 유저 프로필 로드 및 티어 계산 검증."""

    def _make_user_data(self, plan="free", grade="player", coin=100, gem=5):
        return {
            "uid": "user-001",
            "nickname": "테스터",
            "subscription_plan": plan,
            "creator_grade": {"grade": grade},
            "credits": {"coin": coin, "gem": gem},
            "ad_watch_count": 0,
            "is_adult_verified": False,
        }

    def test_free_user_tier_limits(self):
        from app.services.content_service import _get_tier_limits
        limits = _get_tier_limits(self._make_user_data())
        assert limits["writing_slots"] == 3
        assert limits["save_slots"] == 3
        assert limits["context_max_length"] == 9_000
        assert limits["max_characters"] == 3
        assert limits["max_events"] == 9

    def test_pro_user_save_slots(self):
        from app.services.content_service import _get_tier_limits
        limits = _get_tier_limits(self._make_user_data(plan="pro"))
        assert limits["save_slots"] == 10
        assert limits["writing_slots"] == 3  # pro는 writing 슬롯 그대로

    def test_pro_creator_full_limits(self):
        from app.services.content_service import _get_tier_limits
        limits = _get_tier_limits(self._make_user_data(grade="pro_creator"))
        assert limits["writing_slots"] == 10
        assert limits["save_slots"] == 10
        assert limits["context_max_length"] == 100_000
        assert limits["max_characters"] == 10
        assert limits["max_events"] == 100

    def test_save_slot_limit_game_service(self):
        from app.services.game_service import _get_save_slot_limit
        assert _get_save_slot_limit(self._make_user_data()) == 3
        assert _get_save_slot_limit(self._make_user_data(plan="pro")) == 10
        assert _get_save_slot_limit(self._make_user_data(grade="pro_creator")) == 10


# ════════════════════════════════════════════════════════════════
# 2. 콘텐츠 생성 플로우
# ════════════════════════════════════════════════════════════════

class TestContentCreation:
    """Event 모델 v1.6, 구조 추출, RAG 청크 빌드 검증."""

    def test_event_model_v16_fields(self):
        """Event 모델에 priority/required_characters 존재, 구형 필드 없음."""
        e = Event(
            event_id="evt_001",
            name="첫 만남",
            description="두 사람이 처음 조우한다",
            trigger_hint="게임 시작 직후",
            priority=3,
            required_characters=["Alice", "Bob"],
        )
        d = e.model_dump()
        assert d["priority"] == 3
        assert d["required_characters"] == ["Alice", "Bob"]
        assert "progress_max" not in d
        assert "flag" not in d
        assert "simularity" not in d

    def test_event_default_priority(self):
        e = Event(event_id="evt_002", name="갈등", description="갈등 발생")
        assert e.priority == 1

    def test_rag_chunks_world_sliding_window(self):
        """세계관 텍스트가 슬라이딩 윈도우로 청크화됨."""
        priv = {"context": "A" * 2000, "events": [], "characters": []}
        chunks = _build_chunks(priv)
        world_chunks = [c for c in chunks if c["type"] == "world"]
        assert len(world_chunks) >= 2
        assert all(len(c["text"]) >= 50 for c in world_chunks)

    def test_rag_chunks_event_trigger_in_text(self):
        """사건 청크에 trigger_hint가 검색 키로 포함됨."""
        priv = {
            "context": "배경",
            "events": [{
                "event_id": "evt_001",
                "name": "배신",
                "description": "동료가 배신한다",
                "trigger_hint": "신뢰도 10 이하로 떨어질 때",
                "priority": 2,
                "required_characters": ["악당"],
            }],
            "characters": [],
        }
        chunks = _build_chunks(priv)
        event_chunk = next(c for c in chunks if c["type"] == "event")
        assert "배신" in event_chunk["text"]
        assert "신뢰도 10 이하" in event_chunk["text"]
        assert "악당" in event_chunk["text"]
        assert event_chunk["event_id"] == "evt_001"

    def test_rag_chunks_character_behavioral_info(self):
        """캐릭터 청크에 behavioral 정보 포함."""
        priv = {
            "context": "",
            "events": [],
            "characters": [{
                "character_id": "char_001",
                "static": {"name": "Alice", "personality": "용감"},
                "behavioral": {"background": "고아 출신", "goals": "복수"},
            }],
        }
        chunks = _build_chunks(priv)
        char_chunk = next(c for c in chunks if c["type"] == "character")
        assert "Alice" in char_chunk["text"]
        assert "용감" in char_chunk["text"]
        assert "고아 출신" in char_chunk["text"]
        assert "복수" in char_chunk["text"]

    def test_extract_service_normalizes_v16_events(self):
        """ContentStructureExtractService._normalize가 priority/required_characters 생성."""
        from app.services.content_structure_extract_service import ContentStructureExtractService
        svc = ContentStructureExtractService()
        data = {
            "characters": [{
                "static": {"name": "주인공", "gender": "other"},
                "behavioral": {}, "dynamic": {}, "is_protagonist": True,
            }],
            "character_relationships": [],
            "events": [{
                "event_id": "evt_001",
                "name": "도입",
                "description": "이야기의 시작",
                "trigger_hint": "처음",
                "priority": 2,
                "required_characters": ["주인공"],
            }],
            "warnings": [],
        }
        result = svc._normalize(data, max_characters=5, max_events=10)
        assert result["events"][0]["priority"] == 2
        assert result["events"][0]["required_characters"] == ["주인공"]
        assert "progress_max" not in result["events"][0]

    def test_extract_service_backward_compat_is_key_event(self):
        """is_key_event=True → priority=2 자동 변환."""
        from app.services.content_structure_extract_service import ContentStructureExtractService
        svc = ContentStructureExtractService()
        data = {
            "characters": [{"static": {"name": "X", "gender": "other"}, "behavioral": {}, "dynamic": {}}],
            "character_relationships": [],
            "events": [{
                "event_id": "evt_001",
                "name": "핵심",
                "description": "중요한 사건",
                "is_key_event": True,  # 구형 필드
            }],
            "warnings": [],
        }
        result = svc._normalize(data, max_characters=5, max_events=10)
        assert result["events"][0]["priority"] == 2


# ════════════════════════════════════════════════════════════════
# 3. 게임플레이 플로우 — v1.6 사건 단계 시스템
# ════════════════════════════════════════════════════════════════

class TestGameplayV16:
    """StoryManager v1.6 사건 단계 0-6 시스템 전체 검증."""

    def setup_method(self):
        self.sm = StoryManager()
        self.events = [
            {"event_id": "evt_001"},
            {"event_id": "evt_002"},
            {"event_id": "evt_003"},
        ]
        self.layer2 = {
            "char_states": {
                "Alice": {
                    "purpose": "복수",
                    "values": "정의",
                    "emotion": {"희": 50, "노": 20, "애": 30, "락": 50},
                    "relationships": {"Bob": {"호의": 40, "악의": 10}},
                    "revealed_secrets": [],
                }
            },
            "world_state": self.sm.init_world_state(self.events),
        }

    def test_stage_advance_updates_active_list(self):
        changes = {"event_updates": {"evt_001": {"stage_delta": 1}}}
        advances = self.sm.apply_state_changes(self.layer2, changes)
        assert advances == [("evt_001", 0, 1)]
        assert self.layer2["world_state"]["events"]["evt_001"]["stage"] == 1
        assert "evt_001" in self.layer2["world_state"]["active_event_ids"]

    def test_stage_6_moves_to_finished(self):
        self.layer2["world_state"]["events"]["evt_001"]["stage"] = 5
        self.layer2["world_state"]["active_event_ids"] = ["evt_001"]
        changes = {"event_updates": {"evt_001": {"stage_delta": 1}}}
        self.sm.apply_state_changes(self.layer2, changes)
        ws = self.layer2["world_state"]
        assert ws["events"]["evt_001"]["stage"] == 6
        assert "evt_001" not in ws["active_event_ids"]
        assert "evt_001" in ws["finished_event_ids"]

    def test_stage_capped_at_6(self):
        self.layer2["world_state"]["events"]["evt_001"]["stage"] = 5
        changes = {"event_updates": {"evt_001": {"stage_delta": 99}}}
        self.sm.apply_state_changes(self.layer2, changes)
        assert self.layer2["world_state"]["events"]["evt_001"]["stage"] == 6

    def test_possible_events_populated(self):
        changes = {
            "event_updates": {"evt_001": {"stage_delta": 1}},
            "possible_event_ids": ["evt_002", "evt_003"],
        }
        self.sm.apply_state_changes(self.layer2, changes)
        possible = self.layer2["world_state"]["possible_event_ids"]
        assert "evt_002" in possible
        assert "evt_003" in possible

    def test_possible_not_duplicated_if_already_active(self):
        self.layer2["world_state"]["active_event_ids"] = ["evt_002"]
        changes = {"possible_event_ids": ["evt_002"]}
        self.sm.apply_state_changes(self.layer2, changes)
        # evt_002 already active → should NOT be in possible_event_ids
        assert "evt_002" not in self.layer2["world_state"]["possible_event_ids"]

    def test_starting_event_removed_from_possible(self):
        self.layer2["world_state"]["possible_event_ids"] = ["evt_002"]
        changes = {"event_updates": {"evt_002": {"stage_delta": 1}}}
        self.sm.apply_state_changes(self.layer2, changes)
        assert "evt_002" not in self.layer2["world_state"]["possible_event_ids"]
        assert "evt_002" in self.layer2["world_state"]["active_event_ids"]

    def test_structured_time_update(self):
        changes = {
            "current_time": {
                "year": "2025",
                "date": "12/25",
                "day_of_week": "수",
                "time_period": "밤",
            },
            "current_place": "성당",
        }
        self.sm.apply_state_changes(self.layer2, changes)
        ct = self.layer2["world_state"]["current_time"]
        assert ct["year"] == "2025"
        assert ct["time_period"] == "밤"
        assert self.layer2["world_state"]["current_place"] == "성당"

    def test_string_time_backward_compat(self):
        """구버전 문자열 current_time도 처리됨."""
        changes = {"current_time": "어느 날 새벽 3시"}
        self.sm.apply_state_changes(self.layer2, changes)
        ct = self.layer2["world_state"]["current_time"]
        assert ct["time_period"] == "어느 날 새벽 3시"

    def test_emotion_delta_applied(self):
        changes = {
            "char_states": {
                "Alice": {"emotion_delta": {"희": 10, "노": -5, "애": 0, "락": 0}}
            }
        }
        self.sm.apply_state_changes(self.layer2, changes)
        emotion = self.layer2["char_states"]["Alice"]["emotion"]
        assert emotion["희"] == 60
        assert emotion["노"] == 15

    def test_relationship_delta_applied(self):
        changes = {
            "char_states": {
                "Alice": {
                    "relationship_delta": {"Bob": {"호의": 20, "악의": 5}}
                }
            }
        }
        self.sm.apply_state_changes(self.layer2, changes)
        rel = self.layer2["char_states"]["Alice"]["relationships"]["Bob"]
        assert rel["호의"] == 60
        assert rel["악의"] == 15

    def test_emotion_clamped_at_100(self):
        self.layer2["char_states"]["Alice"]["emotion"]["희"] = 95
        changes = {"char_states": {"Alice": {"emotion_delta": {"희": 20}}}}
        self.sm.apply_state_changes(self.layer2, changes)
        assert self.layer2["char_states"]["Alice"]["emotion"]["희"] == 100

    def test_no_advance_returns_empty_list(self):
        changes = {"current_place": "집"}
        result = self.sm.apply_state_changes(self.layer2, changes)
        assert result == []

    def test_match_rate_key_events_priority_2_plus(self):
        """priority >= 2 사건만 핵심 사건으로 계산."""
        self.layer2["world_state"]["events"]["evt_001"]["stage"] = 5  # 결말
        self.layer2["world_state"]["events"]["evt_002"]["stage"] = 5  # 결말
        content_priv = {
            "events": [
                {"event_id": "evt_001", "priority": 3},  # 핵심 (달성)
                {"event_id": "evt_002", "priority": 2},  # 중요 (달성)
                {"event_id": "evt_003", "priority": 1},  # 보통 (무시)
            ]
        }
        result = self.sm.calculate_match_rate(self.layer2, content_priv)
        assert result["key_event_similarity"] == 100.0

    def test_match_rate_partial_key_events(self):
        """핵심 사건 1/2 달성 → 50%."""
        self.layer2["world_state"]["events"]["evt_001"]["stage"] = 5
        # evt_002 stage=0
        content_priv = {
            "events": [
                {"event_id": "evt_001", "priority": 3},
                {"event_id": "evt_002", "priority": 3},
                {"event_id": "evt_003", "priority": 0},
            ]
        }
        result = self.sm.calculate_match_rate(self.layer2, content_priv)
        assert result["key_event_similarity"] == 50.0


class TestContextBuilderV16:
    """컨텍스트 빌더 v1.6 - 사건 단계 및 구조화 시간 표시 검증."""

    def setup_method(self):
        self.cb = ContextBuilder()
        self.sm = StoryManager()

    def _make_layer2(self):
        events = [{"event_id": "evt_001"}, {"event_id": "evt_002"}]
        ws = self.sm.init_world_state(events)
        ws["current_time"] = {"year": "2025", "date": "6/1", "day_of_week": "일", "time_period": "오후"}
        ws["current_place"] = "마을 광장"
        ws["events"]["evt_001"]["stage"] = 2  # 전개
        ws["events"]["evt_001"]["stage_summaries"] = ["도입 요약: 첫 만남이 이루어졌다"]
        ws["active_event_ids"] = ["evt_001"]
        ws["possible_event_ids"] = ["evt_002"]
        return {
            "char_states": {},
            "world_state": ws,
            "turn_count": 5,
            "choices_history": [],
            "consecutive": {},
        }

    def test_user_message_has_structured_time(self):
        layer2 = self._make_layer2()
        events = [
            {"event_id": "evt_001", "name": "첫 만남"},
            {"event_id": "evt_002", "name": "위기"},
        ]
        _, user_msg = self.cb.build_game_prompt("배경", [], {}, False, layer2, [], events)
        assert "2025" in user_msg
        assert "오후" in user_msg
        assert "마을 광장" in user_msg

    def test_user_message_shows_event_stages(self):
        layer2 = self._make_layer2()
        events = [
            {"event_id": "evt_001", "name": "첫 만남"},
            {"event_id": "evt_002", "name": "위기"},
        ]
        _, user_msg = self.cb.build_game_prompt("배경", [], {}, False, layer2, [], events)
        assert "전개" in user_msg  # stage=2
        assert "도입 요약" in user_msg  # stage summary preview
        assert "위기" in user_msg  # possible event name

    def test_system_prompt_has_stage_names(self):
        system, _ = self.cb.build_game_prompt("배경", [], {}, False, {"turn_count": 0, "choices_history": [], "world_state": {}, "consecutive": {}}, [], [])
        assert "stage_delta" in system
        assert "미시작" in system
        assert "종료" in system

    def test_system_prompt_has_event_updates_format(self):
        system, _ = self.cb.build_game_prompt("배경", [], {}, False, {"turn_count": 0, "choices_history": [], "world_state": {}, "consecutive": {}}, [], [])
        assert "stage_delta" in system
        assert "possible_event_ids" in system

    def test_event_section_shows_priority_and_required_chars(self):
        layer2 = {"turn_count": 0, "choices_history": [], "world_state": {}, "consecutive": {}}
        events = [{
            "event_id": "evt_001",
            "name": "배신",
            "description": "동료가 배신",
            "trigger_hint": "신뢰 하락",
            "priority": 3,
            "required_characters": ["악당"],
        }]
        system, _ = self.cb.build_game_prompt("배경", [], {}, False, layer2, [], events)
        assert "우선도:3" in system
        assert "필수인물: 악당" in system


class TestRagChunkQuality:
    """RAG 청크 품질 — 코사인 유사도 기반 검색 정확도."""

    def test_cosine_identical_vectors(self):
        v = [1.0, 0.0, 0.0]
        assert _cosine(v, v) == pytest.approx(1.0)

    def test_cosine_orthogonal_vectors(self):
        a = [1.0, 0.0]
        b = [0.0, 1.0]
        assert _cosine(a, b) == pytest.approx(0.0)

    def test_cosine_opposite_vectors(self):
        a = [1.0, 0.0]
        b = [-1.0, 0.0]
        assert _cosine(a, b) == pytest.approx(-1.0)

    def test_build_chunks_empty_content(self):
        chunks = _build_chunks({"context": "", "events": [], "characters": []})
        assert chunks == []

    def test_build_chunks_short_context_no_world_chunk(self):
        chunks = _build_chunks({"context": "짧은 글", "events": [], "characters": []})
        world = [c for c in chunks if c["type"] == "world"]
        assert world == []  # < 50 chars → skipped

    def test_event_chunk_id_format(self):
        priv = {
            "context": "",
            "events": [{"event_id": "evt_abc", "name": "X", "description": "Y", "priority": 1}],
            "characters": [],
        }
        chunks = _build_chunks(priv)
        assert chunks[0]["id"] == "event_evt_abc"
        assert chunks[0]["event_id"] == "evt_abc"


@pytest.mark.asyncio
async def test_stage_summary_stored_in_world_state(mocker):
    """next_scene: 사건 단계 전환 시 AI 요약이 world_state.events에 저장됨."""
    from app.services.game_service import GameService

    db = MagicMock()
    service = GameService(db)

    # Mock all dependencies
    service.credit = MagicMock()
    service.monitor = MagicMock()
    service.context_builder = MagicMock()
    service.temp_char = MagicMock()
    service.rag_service = MagicMock()
    service.rag_service.retrieve_relevant = AsyncMock(return_value=None)

    # Session with v1.6 world state
    sm = StoryManager()
    world_state = sm.init_world_state([{"event_id": "evt_001"}])
    world_state["current_time"] = {"year": "", "date": "", "day_of_week": "", "time_period": ""}

    session_data = {
        "session_id": "sess-1",
        "layer2_state": {
            "turn_count": 2,
            "choices_history": [{"turn": 1, "situation": "상황", "user_action": "행동", "ai_understood": "이해"}],
            "char_states": {},
            "world_state": world_state,
            "consecutive": {},
            "temp_char_cache": {},
        },
        "current_scene": {
            "choices": [{"id": 1, "text": "앞으로", "is_custom": False, "choice_type": "conservative"}]
        },
    }

    session_ref = MagicMock()
    session_ref.get.return_value.to_dict.return_value = session_data
    mocker.patch.object(service, "_session_ref", return_value=session_ref)
    mocker.patch.object(service, "_load_content", return_value=(
        {"is_hidden": False, "is_adult": False},
        {
            "context": "배경", "characters": [], "background": {},
            "character_relationships": [],
            "events": [{"event_id": "evt_001", "name": "첫 만남", "priority": 3}],
        },
    ))
    mocker.patch.object(service, "_increment_play_stats")
    mocker.patch.object(service, "_should_show_rating", return_value=False)
    mocker.patch.object(service, "_get_coin_balance", return_value=90)

    # AI scene response triggers stage advance
    scene_with_advance = {
        "situation": "긴장감 넘치는 만남",
        "dialogue": "대사",
        "choices": [],
        "characters_on_scene": [],
        "ai_understood": "이해",
        "state_changes": {
            "event_updates": {"evt_001": {"stage_delta": 1}},  # 0 → 1
        },
    }
    mocker.patch.object(service, "_generate_scene", new=AsyncMock(return_value=scene_with_advance))

    # AI summary response
    service.ai_service = MagicMock()
    service.ai_service.generate_summary = AsyncMock(
        return_value='{"summary": "Alice와 Bob이 처음 만났다. 서로 경계하는 눈빛이었다."}'
    )

    service.credit.apply_coin.return_value = {"tx_id": "t1", "balance_after": 90}

    req = GameNextRequest(session_id="sess-1", content_id="c1", choice_id=1)
    result = await service.next_scene("uid1", req)

    # Stage summary should have been generated and stored
    update_calls = session_ref.update.call_args_list
    # Find the final layer2 update call
    final_call = [c for c in update_calls if "layer2_state.world_state" in str(c)]
    assert len(final_call) > 0, "world_state should be updated"

    # Verify summary was requested from AI
    service.ai_service.generate_summary.assert_called_once()
    summary_prompt = service.ai_service.generate_summary.call_args[0][0]
    assert "첫 만남" in summary_prompt
    assert "도입" in summary_prompt  # stage 1 = 도입

    # Result should include debug info
    assert "debug" in result
    assert "world_state" in result["debug"]
