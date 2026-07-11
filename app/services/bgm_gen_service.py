import base64
import logging
import asyncio
import uuid
import urllib.parse
from datetime import datetime, timezone, timedelta
from typing import Optional

from google.cloud.firestore import Client
from google.cloud import storage

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.transaction import TransactionType
from app.services.credit_engine import CreditEngine
from app.services.credit_guard import charge
from app.services.monitor_service import MonitorService
from app.models.monitor import RequestType
from app.services.vertex_ai_service import _ensure_genai_init

logger = logging.getLogger(__name__)

BGM_GEM_COST = 2

def _now() -> datetime:
    return datetime.now(timezone.utc)

class BgmGenService:
    def __init__(self, db: Client):
        self.db = db
        self.credit = CreditEngine(db)
        self.monitor = MonitorService(db)

    async def generate_bgm(
        self,
        uid: str,
        content_id: str,
        bgm_type: str,  # "theme" or "character"
        prompt: str,
        character_id: Optional[str] = None,
        emotion: Optional[str] = None,
        title: Optional[str] = None,
    ) -> dict:
        """
        BGM 오디오 생성
        - 2보석 차감 (실패 시 100% 자동 환불)
        - lyria-3-pro-preview 모델 사용
        - 생성된 오디오 Firebase Storage 저장 후 content document의 audio_settings 업데이트
        """
        self.monitor.check_and_increment(uid, RequestType.BGM_GEN)

        # 1. 2보석 선차감 — 이하 실패 시 credit_guard가 자동 환불
        async with charge(
            self.credit, uid=uid, amount=BGM_GEM_COST, currency="gem",
            tx_type=TransactionType.BGM_GEN,
            refund_type=TransactionType.BGM_GEN_REFUND,
            content_id=content_id,
        ) as tx:
            gem_balance = tx["balance_after"]

            try:
                # 2. Lyria API 호출
                client = _ensure_genai_init(location="global")
                if client is None:
                    raise ImportError("google-genai client not available")

                logger.info(f"Generating BGM using lyria-3-pro-preview for prompt: {prompt[:100]}...")

                def _call_lyria():
                    return client.interactions.create(
                        model="lyria-3-pro-preview",
                        input=prompt,
                    )

                interaction = await asyncio.to_thread(_call_lyria)

                if not hasattr(interaction, "output_audio") or not interaction.output_audio:
                    raise ValueError("No output_audio in Lyria response")

                raw_data = interaction.output_audio.data
                if isinstance(raw_data, str):
                    audio_data = base64.b64decode(raw_data)
                else:
                    audio_data = raw_data

                # 3. Storage 업로드
                timestamp = int(_now().timestamp())
                if bgm_type == "character" and character_id and emotion:
                    path = f"audio/bgm/char/{uid}/{content_id}/{character_id}_{emotion}_{timestamp}.mp3"
                else:
                    path = f"audio/bgm/theme/{uid}/{content_id}/{timestamp}.mp3"

                gs_url = await self._upload_bytes_to_storage(audio_data, "audio/mpeg", path)

                # 4. media_library 저장 (만료 없음, in_use=True)
                await self._save_media_metadata(
                    uid=uid,
                    media_type="bgm",
                    url=gs_url,
                    content_id=content_id,
                    character_id=character_id or "",
                    in_use=True,
                    name=title or ("Main Theme BGM" if bgm_type == "theme" else "Character Theme BGM"),
                )

                # 5. Firestore content의 audio_settings 업데이트
                priv_ref = self.db.collection("contents_private").document(content_id)
                priv_doc = priv_ref.get()
                if not priv_doc.exists:
                    raise AppError("CONTENT_NOT_FOUND")

                priv_data = priv_doc.to_dict() or {}
                audio_settings = priv_data.get("audio_settings") or {}

                if bgm_type == "theme":
                    audio_settings["theme_bgm"] = {"url": gs_url}
                elif bgm_type == "character" and character_id and emotion:
                    char_bgm = audio_settings.setdefault("character_bgm", {})
                    char_bgm.setdefault(character_id, {})[emotion] = {"url": gs_url}

                priv_ref.update({"audio_settings": audio_settings})

                logger.info(f"BGM generated successfully: {gs_url}")
                self.monitor.log_request(uid, RequestType.BGM_GEN, success=True, content_id=content_id)
                return {
                    "audio_url": gs_url,
                    "gem_spent": BGM_GEM_COST,
                    "gem_balance": gem_balance,
                }

            except Exception as e:
                logger.error(f"BGM generation failed: {e}")
                self.monitor.log_request(uid, RequestType.BGM_GEN, success=False, content_id=content_id)
                # 환불은 credit_guard.charge가 수행 — 여기서는 에러 코드 변환만
                raise AppError("BGM_GENERATION_FAILED", message=str(e))

    async def _upload_bytes_to_storage(self, data: bytes, content_type: str, path: str) -> str:
        try:
            bucket_name = get_settings().gcs_bucket_name
            client = storage.Client()
            bucket = client.bucket(bucket_name)

            blob = bucket.blob(path)
            token = str(uuid.uuid4())
            encoded_path = urllib.parse.quote(path, safe="")

            gs_url = (
                f"https://firebasestorage.googleapis.com/v0/b/"
                f"{bucket.name}/o/"
                f"{encoded_path}"
                f"?alt=media&token={token}"
            )

            blob.metadata = {"firebaseStorageDownloadTokens": token}
            blob.upload_from_string(data, content_type=content_type)
            return gs_url
        except Exception as e:
            logger.error(f"GCS upload failed: {e}")
            raise

    async def _save_media_metadata(
        self,
        uid: str,
        media_type: str,
        url: str,
        content_id: str,
        character_id: str = "",
        in_use: bool = False,
        name: str = "",
    ) -> str:
        media_id = uuid.uuid4().hex
        now = _now()
        doc = {
            "uid": uid,
            "type": media_type,
            "url": url,
            "name": name,
            "scene_id": "",
            "content_id": content_id,
            "character_id": character_id,
            "created_at": now,
            "expires_at": None if in_use else now + timedelta(hours=24),
        }
        self.db.collection("media_library").document(media_id).set(doc)
        return media_id


