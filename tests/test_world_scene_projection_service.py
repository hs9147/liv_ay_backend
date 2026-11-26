"""플레이 세션 → ScenePayload 투영.

**읽기 전용이 이 서비스의 계약이다** — 턴을 진행시키지 않는다. 진행은 플레이 엔진의
일이고, 여기가 세션 문서를 건드리면 두 곳이 같은 상태를 쓰게 된다.
"""
import pytest

from app.core.errors import AppError
from app.domains.world.services.scene_projection_service import (
    WorldSceneProjectionService,
)


class _Doc:
    def __init__(self, data):
        self._data = data

    @property
    def exists(self):
        return self._data is not None

    def to_dict(self):
        return self._data


class _Collection:
    def __init__(self, store, writes):
        self._store, self._writes = store, writes

    def document(self, key):
        return _Ref(self._store, key, self._writes)


class _Ref:
    def __init__(self, store, key, writes):
        self._store, self._key, self._writes = store, key, writes

    def get(self):
        return _Doc(self._store.get(self._key))

    def set(self, data, merge=False):
        self._writes.append(self._key)

    def update(self, data):
        self._writes.append(self._key)


class _Db:
    def __init__(self, sessions, contents):
        self._c = {"play_sessions": sessions, "contents_private": contents}
        self.writes: list[str] = []

    def collection(self, name):
        return _Collection(self._c.get(name, {}), self.writes)


class _Vertex:
    def __init__(self, region_id="audience_hall"):
        self._region_id = region_id
        self.calls: list[tuple[str, str]] = []

    async def generate_split_mode(self, system_prompt, user_message, **kwargs):
        self.calls.append((system_prompt, user_message))
        return '{"regionId": "%s"}' % self._region_id, 0.0


_SESSION = {
    "host_uid": "u1",
    "members": ["u1", "u2"],
    "players": {"u1": {"id": "char_king", "name": "왕"}, "u2": {"id": None, "name": "나"}},
    "content_id": "c1",
    "turn": 7,
    "last_scene": {"narration": "왕이 옥좌에 앉아 있고 엘이 끌려 들어온다", "dialogue": [], "choices": []},
    "present": ["char_el"],
    "states": {
        "char_el": {"joy": 0, "anger": 60, "sadness": 95, "pleasure": 0,
                    "favor": 0, "hostility": 70, "trust": 0, "fear": 80},
        "char_offscreen": {"joy": 50, "anger": 50, "sadness": 50, "pleasure": 50,
                           "favor": 50, "hostility": 50, "trust": 50, "fear": 50},
    },
}

_REGIONS = [
    {"regionId": "audience_hall", "description": "왕궁의 알현실"},
    {"regionId": "cottage", "description": "변두리의 오두막"},
]


def _service(session=None, vertex=None):
    db = _Db({"s1": session if session is not None else _SESSION}, {})
    return WorldSceneProjectionService(db, vertex or _Vertex()), db


@pytest.mark.asyncio
async def test_현재_장면을_payload로_준다():
    service, _ = _service()
    payload = await service.project("s1", "u1", _REGIONS)

    assert payload["sceneId"] == "s1:7"
    assert payload["regionId"] == "audience_hall"
    assert [m["characterId"] for m in payload["cast"]] == ["char_el"]
    # 어휘가 world 쪽으로 옮겨져 있다. 관계의 상대는 요청한 사람의 주인공이다.
    assert payload["stateDeltas"][0]["emotions"]["sadness"] == 95
    assert payload["stateDeltas"][0]["relations"]["char_king"]["fear"] == 80
    # 원작 도서관에는 사건 진행도가 없다
    assert "progress" not in payload


@pytest.mark.asyncio
async def test_상황_묘사가_지역_선택의_근거가_된다():
    """goal은 지어내는 값이 아니라 last_scene.narration이다."""
    vertex = _Vertex()
    service, _ = _service(vertex=vertex)
    await service.project("s1", "u1", _REGIONS)

    _system, user = vertex.calls[0]
    assert "왕이 옥좌에 앉아 있고" in user
    assert "왕궁의 알현실" in user   # 지역 서술도 함께 간다


@pytest.mark.asyncio
async def test_세션_문서를_쓰지_않는다():
    """읽기 전용이다. 여기가 쓰면 턴 루프와 같은 상태를 두 곳이 만지게 된다."""
    service, db = _service()
    await service.project("s1", "u1", _REGIONS)
    assert db.writes == []


@pytest.mark.asyncio
async def test_남의_세션은_거절한다():
    service, _ = _service()
    with pytest.raises(AppError) as e:
        await service.project("s1", "u_other", _REGIONS)
    assert e.value.code == "WORLD_SESSION_FORBIDDEN"


@pytest.mark.asyncio
async def test_파티_참가자는_자기_화면을_그릴_수_있다():
    service, _ = _service()
    payload = await service.project("s1", "u2", _REGIONS)
    assert payload["sceneId"] == "s1:7"
    # 원작 인물이 아닌 주인공을 향한 관계는 protagonist로 간다
    assert payload["stateDeltas"][0]["relations"]["protagonist"]["hostility"] == 70


@pytest.mark.asyncio
async def test_없는_세션은_거절한다():
    service, _ = _service()
    with pytest.raises(AppError) as e:
        await service.project("없음", "u1", _REGIONS)
    assert e.value.code == "WORLD_SESSION_NOT_FOUND"


@pytest.mark.asyncio
async def test_첫_장면이_없으면_빈_payload를_지어내지_않는다():
    """빈 장면을 적용하면 아무도 없는 방이 열린다 — 말하는 편이 낫다."""
    session = {**_SESSION, "last_scene": None}
    service, _ = _service(session=session)
    with pytest.raises(AppError) as e:
        await service.project("s1", "u1", _REGIONS)
    assert e.value.code == "WORLD_SCENE_NOT_READY"


@pytest.mark.asyncio
async def test_장면에_없는_인물은_보내지_않는다():
    service, _ = _service()
    payload = await service.project("s1", "u1", _REGIONS)
    sent = {d["characterId"] for d in payload["stateDeltas"]}
    assert "char_offscreen" not in sent


@pytest.mark.asyncio
async def test_모델이_없는_지역을_고르면_거절한다():
    """보정하지 않는다 — 조용히 아무 방이나 열면 모델이 계속 틀려도 모른다."""
    service, _ = _service(vertex=_Vertex(region_id="throne_room"))
    with pytest.raises(AppError) as e:
        await service.project("s1", "u1", _REGIONS)
    assert e.value.code == "WORLD_REGION_CHOICE_INVALID"
