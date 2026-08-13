import os
import sys
import firebase_admin
from firebase_admin import auth, credentials

# 인증은 ADC 하나로 통일한다 (app/core/firebase.py와 동일).
#   gcloud auth application-default login
#   gcloud auth application-default set-quota-project <PROJECT_ID>
PROJECT_ID = os.getenv("GCP_PROJECT_ID", "liv-ay")


def main():
    if len(sys.argv) < 2:
        print("사용법: python set_admin_claim.py <사용자 이메일 주소>")
        print("예시: python set_admin_claim.py admin@example.com")
        sys.exit(1)

    target_email = sys.argv[1].strip()

    # Firebase SDK 초기화 — ADC 전용
    try:
        firebase_admin.initialize_app(credentials.ApplicationDefault(), {"projectId": PROJECT_ID})
        print(f"Firebase Admin SDK 초기화 성공 (ADC, project={PROJECT_ID}).")
    except Exception as e:
        print(f"Firebase Admin SDK 초기화 실패 (ADC): {e}")
        print("Tip: gcloud auth application-default login 을 실행했는지 확인해 주세요.")
        sys.exit(1)

    try:
        # 이메일로 사용자 조회
        user = auth.get_user_by_email(target_email)
        uid = user.uid
        print(f"사용자 확인 완료 - 이메일: {target_email}, UID: {uid}")

        # Custom Claims에 admin: True 부여
        auth.set_custom_user_claims(uid, {'admin': True})
        print(f"성공: {target_email} 계정에 admin: true 권한(Custom Claim)이 부여되었습니다!")
        print("정보: 웹앱(liv_ay_manager)에서 로그아웃 후 다시 로그인해야 새로운 권한 토큰이 적용됩니다.")

    except auth.UserNotFoundError:
        print(f"오류: '{target_email}' 이메일을 사용하는 가입된 사용자가 없습니다.")
    except Exception as e:
        print(f"오류 발생: {e}")

if __name__ == "__main__":
    main()
