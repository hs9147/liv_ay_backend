"""장면 의도 + 지역 목록 → liv_ay_world `ScenePayload`.

`scene_intent_service`가 만든 의도에 **지역 하나**를 정해 붙인다. 그게 전부다 —
칸 배치는 world가 저작된 등장 지점(`regionSpec.spawnPoints`)에서 결정적으로 하므로
**LLM이 좌표를 정하지 않는다.** 덕분에 차단 셀·범위 밖이 원천적으로 불가능하고,
런타임 보정 규칙이 필요 없으며, 같은 장면이 같은 배치를 낸다.

**순수 부분을 갈라 뒀다.** 프롬프트 조립(<see cref="build_region_prompt"/>)과 응답
해석(<see cref="parse_region_choice"/>)은 망 없이 검증된다 — 실제로 깨지는 곳이 거기다.
LLM 호출은 그 사이의 얇은 층이다. liv_ay_world의 `VertexLlmClient`가 같은 모양이다.

**지도를 저장하지 않는다.** 지역 목록은 호출자가 요청마다 실어 보낸다 — world의 존재
이유가 편집 가능성이고, 등록 시점에 받아 두면 지형을 고친 순간부터 낡는다. 등장 지점이
칸을 맡은 뒤로 필요한 것은 `[{regionId, description}]`뿐이라 실어 보낼 만큼 작다.

계약: liv_ay_world `schemas/story-adapter/scene-payload.schema.json`.
"""
import json

from pydantic import BaseModel, Field

from app.core.errors import AppError

# world `SceneGenerator.StoryOwnedFields`와 같은 목록. 여기서 새면 world가 장면을
# 통째로 거절한다 — 모르는 키를 받지 않는 것이 그쪽 계약이다.
_STORY_FIELDS = frozenset({"charLinks", "stateDeltas", "progress", "flags", "exits"})


class RegionChoice(BaseModel):
    """구조화 출력. 자유 서술이 섞이면 파싱이 깨지므로 모양을 강제한다."""

    regionId: str = Field(description="주어진 목록에 있는 지역 id 그대로")


def build_region_prompt(goal: str, regions: list[dict]) -> tuple[str, str]:
    """(system, user) 프롬프트. **지역 서술이 실려야 한다** — 없으면 모델은 id의 철자로
    짐작할 수밖에 없고, 한국어 지명이 오는 순간 깨진다."""
    system = (
        "너는 서사 장면이 열릴 장소를 고른다. 아래 지역 목록에서 **하나만** 고르고 "
        "그 id를 그대로 돌려줘라. 목록에 없는 id를 지어내지 마라. "
        "서술이 장면과 가장 가까운 곳을 고른다."
    )
    listed = "\n".join(
        f"- {r.get('regionId', '')}: {r.get('description', '') or '(서술 없음)'}"
        for r in regions
    )
    return system, f"장면: {goal}\n\n지역 목록:\n{listed}"


def parse_region_choice(raw: str, regions: list[dict]) -> str:
    """응답에서 지역 id를 꺼낸다. **목록 밖이면 거절한다.**

    보정하지 않는 이유: 아무 지역이나 골라 넣으면 모델이 계속 없는 방을 불러도 아무도
    모른다. 폴백은 정책이므로 호출자가 정한다 — 여기는 사실만 말한다.
    (world의 `SceneGenerator`도 같은 자리에서 거절한다.)
    """
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as e:
        raise AppError("WORLD_REGION_CHOICE_INVALID", reason=f"JSON이 아니다: {e}") from e

    region_id = (parsed or {}).get("regionId") if isinstance(parsed, dict) else None
    known = {r.get("regionId") for r in regions}
    if not region_id or region_id not in known:
        raise AppError(
            "WORLD_REGION_CHOICE_INVALID",
            reason=f"목록에 없는 지역: {region_id!r}",
            known=sorted(k for k in known if k),
        )
    return region_id


def build_scene_payload(intent: dict, region_id: str) -> dict:
    """의도 + 정해진 지역 → ScenePayload.

    **좌표를 넣지 않는다.** 좌표 없는 cast는 world가 등장 지점에서 자리를 받는다.
    `templateId`도 비운다 — world의 자산 참조라 backend가 알 수 없고, 지어내면 같은
    사실의 두 번째 출처가 된다. 앱 셸이 자기 에셋 프로필로 채운다.
    """
    story = intent.get("story") or {}
    unknown = set(story) - _STORY_FIELDS
    if unknown:
        raise AppError("WORLD_SCENE_PAYLOAD_INVALID",
                       reason=f"story 블록에 알 수 없는 필드: {sorted(unknown)}")

    payload: dict = {
        "sceneId": intent["sceneId"],
        "regionId": region_id,
        "cast": [
            {"characterId": m["characterId"], "templateId": m.get("templateId", "")}
            for m in (intent.get("cast") or [])
        ],
    }
    payload.update(story)
    return payload


async def choose_region(vertex, goal: str, regions: list[dict]) -> str:
    """LLM 한 번. 순수 부분 사이의 얇은 층이다 — 여기서 검증할 것은 없다."""
    if not regions:
        raise AppError("WORLD_REGION_CHOICE_INVALID", reason="지역 목록이 비었다")
    system, user = build_region_prompt(goal, regions)
    raw, _cost = await vertex.generate_split_mode(
        system_prompt=system, user_message=user,
        response_schema=RegionChoice, max_output_tokens=256,
    )
    return parse_region_choice(raw, regions)
