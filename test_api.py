import requests
import json

# --- 설정 (환경에 맞게 수정하세요) ---
BASE_URL = "http://localhost:8000/"
FIREBASE_WEB_API_KEY = "AIzaSyBl7bowc9WwfBstnUdC2JRuGHf_YgrG-hQ"  # 5-1에서 확인한 키 입력
TEST_EMAIL = "test@test.com"
TEST_PW = "test1234"

def get_firebase_token():
    """Firebase REST API를 통해 테스트용 ID 토큰 발급"""
    url = f"https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key={FIREBASE_WEB_API_KEY}"
    payload = {
        "email": TEST_EMAIL,
        "password": TEST_PW,
        "returnSecureToken": True
    }
    res = requests.post(url, json=payload)
    if res.status_code == 200:
        token = res.json().get("idToken")
        print(f"✅ 토큰 발급 성공: {token[:20]}...")
        return token
    else:
        print(f"❌ 토큰 발급 실패: {res.text}")
        return None

def test_workflow():
    token = get_firebase_token()
    if not token: return

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }

    # 1. 회원가입 테스트
    print("\n[1] 회원가입 진행...")
    reg_data = {"nickname": "테스터", "device_id": "test-device-001"}
    res = requests.post(f"{BASE_URL}/auth/register", headers=headers, json=reg_data)
    print(f"결과: {res.status_code}, {res.text}")

    # 2. 콘텐츠 생성
    print("\n[2] 콘텐츠(소설) 생성...")
    content_data = {
        "title": "테스트 소설",
        "synopsis": "테스트용 짧은 소개입니다. 조선시대 의금부를 배경으로 한 로맨스 이야기.",
        "context": "조선 중기, 국왕의 명을 받은 의금부 도사 이준혁은 냉혹한 심문관으로 이름을 날리고 있다. 어느 날 그의 앞에 의문의 여인이 끌려오는데, 그녀는 반역죄로 고발된 귀족의 딸이다. 이준혁은 그녀를 심문하면서 점차 사건의 진실에 다가가기 시작한다.",
        "characters": [{
            "external": {"name": "이준혁", "gender": "male", "age": 28},
            "internal": {
                "appearance": "날카로운 눈매에 강인한 인상",
                "body_type": "탄탄한 체형",
                "hair": "단정히 묶은 상투",
                "outfit": "검은 직령포",
                "mood": "cold",
                "physical_condition": "healthy",
                "relationships": {"주인공": "심문 대상"}
            }
        }],
        "background": {
            "era": "korea_three_kingdoms",
            "time_of_day": "midnight",
            "special": "real_history",
            "description": "달빛이 비치는 의금부 마당"
        },
        "is_adult": False
    }
    res = requests.post(f"{BASE_URL}/content", headers=headers, json=content_data)
    content_id = res.json().get("content_id", "test_content_id") # 실제 키값에 맞춰 수정
    print(f"생성된 Content ID: {content_id}")

    # 3. 흥행 기대치 평가
    print("\n[3] 흥행 기대치 평가...")
    res = requests.post(f"{BASE_URL}/content/{content_id}/evaluate", headers=headers)
    print(f"결과: {res.json()}")

    # 4. 게임 시작
    print("\n[4] 게임 시작 (슬롯 1)...")
    res = requests.post(f"{BASE_URL}/game/start", headers=headers, json={"content_id": content_id, "slot": 1})
    session_id = res.json().get("session_id")
    print(f"발급된 Session ID: {session_id}")

    # 5. 다음 장면 (선택지 1번 선택)
    print("\n[5] 다음 장면 진행 (선택지)...")
    next_data = {
        "session_id": session_id,
        "content_id": content_id,
        "choice_id": 1
    }
    res = requests.post(f"{BASE_URL}/game/next", headers=headers, json=next_data)
    print(f"결과: {res.status_code}")

    # 6. 이미지 생성 테스트
    # 주의: Firestore에서 유저 크레딧이 있어야 성공합니다.
    print("\n[6] 이미지 생성 요청...")
    img_data = {
        "content_id": content_id,
        "target": "character",
        "character_id": "char_001", # 실제 캐릭터 ID로 교체 필요
        "style": "anime"
    }
    res = requests.post(f"{BASE_URL}/image/generate", headers=headers, json=img_data)
    print(f"이미지 결과: {res.text}")

if __name__ == "__main__":
    test_workflow()
def test_update_nickname():
    token = get_firebase_token()
    if not token: return
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }

    # valid
    res = requests.patch(f"{BASE_URL}api/v1/auth/nickname", headers=headers, json={"nickname": "newnick"})
    print("valid: ", res.status_code)

    # invalid length -> 429
    res = requests.patch(f"{BASE_URL}api/v1/auth/nickname", headers=headers, json={"nickname": "a"})
    print("invalid length: ", res.status_code, res.text)
