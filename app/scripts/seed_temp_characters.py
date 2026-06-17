"""
임시 캐릭터 풀 초기 시드 스크립트
실행: python scripts/seed_temp_characters.py

전제: Cloud Storage에 아래 경로로 이미지 업로드 필요
  gs://BUCKET/temp_chars/{role_id}/{gender}_{type}_{N}.webp

is_active=False 로 등록 → 이미지 실제 업로드 확인 후 어드민에서 활성화
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import firebase_admin
from firebase_admin import credentials, firestore
from app.core.config import get_settings
from app.models.temp_character import ROLE_SEED_DATA
from app.services.temp_char_service import TempCharService

settings = get_settings()
BUCKET = settings.gcs_bucket_name
GS_URL = f"gs://{BUCKET}"


def build_entries() -> list[dict]:
    entries = []
    age_groups = ["청년", "성인", "중년"]
    for role in ROLE_SEED_DATA:
        for gender in ["male", "female"]:
            for char_type in ["A", "B", "C"]:
                for age_group in age_groups:
                    for idx in range(1, 3):   # 조합당 2장씩 (운영 시 조정)
                        image_path = (
                            f"temp_chars/{role['role_id']}/"
                            f"{gender}_{char_type}_{age_group}_{idx}.webp"
                        )
                        entries.append({
                            "gender": gender,
                            "role_id": role["role_id"],
                            "role_keywords": role["role_keywords"],
                            "type": char_type,
                            "age_group": age_group,
                            "image_url": f"{GS_URL}/{image_path}",
                            "description": (
                                f"{role['role_id']} / {gender} / {age_group} / type-{char_type} #{idx}"
                            ),
                            "is_active": False,
                        })
    return entries


def seed():
    cred_path = settings.firebase_credential_path
    if cred_path and os.path.exists(cred_path):
        cred = credentials.Certificate(cred_path)
        firebase_admin.initialize_app(cred)
    else:
        firebase_admin.initialize_app()

    db = firestore.client()
    svc = TempCharService(db)

    entries = build_entries()
    for entry in entries:
        pool_id = svc.add_to_pool(entry)
        print(f"  [{pool_id}] {entry['role_id']}/{entry['gender']}/type-{entry['type']}")

    print(f"\n✅ {len(entries)}개 등록 완료 (is_active=False)")
    print("⚠️  이미지 업로드 후 어드민 패널에서 활성화:")
    print("   PATCH /api/v1/admin/temp-chars/{pool_id} → is_active=true")


if __name__ == "__main__":
    seed()
