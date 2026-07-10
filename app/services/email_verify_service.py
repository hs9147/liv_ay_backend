import hashlib
import logging
import secrets
from datetime import datetime, timezone

import httpx
from google.cloud.firestore import Client

from app.core.config import get_settings

logger = logging.getLogger(__name__)

_CODE_TTL = 300
_MAX_ATTEMPTS = 5
_RATE_PER_MINUTE = 3
_RATE_PER_HOUR = 10
_RATE_IP_PER_HOUR = 30


class RateLimitError(Exception):
    pass


class CodeInvalidError(Exception):
    pass


class CodeExpiredError(Exception):
    pass


class AttemptsExceededError(Exception):
    pass


class EmailVerifyService:
    def __init__(self, db: Client):
        self.db = db

    def _doc_id(self, email: str) -> str:
        return hashlib.sha256(email.lower().strip().encode()).hexdigest()[:20]

    def _hash_code(self, code: str) -> str:
        return hashlib.sha256(code.encode()).hexdigest()

    def _ref(self, email: str):
        return self.db.collection("email_verifications").document(self._doc_id(email))

    def _ip_ref(self, ip: str):
        ip_hash = hashlib.sha256(ip.encode()).hexdigest()[:20]
        return self.db.collection("email_verify_ip_limits").document(ip_hash)

    # ── send ─────────────────────────────────────────────
    def send_code(self, email: str, client_ip: str | None = None) -> dict:
        now_ts = datetime.now(timezone.utc).timestamp()

        ref = self._ref(email)
        doc = ref.get()
        data = doc.to_dict() if doc.exists else {}

        send_times = [t for t in (data.get("send_times") or []) if now_ts - t < 3600]
        if sum(1 for t in send_times if now_ts - t < 60) >= _RATE_PER_MINUTE:
            raise RateLimitError()
        if len(send_times) >= _RATE_PER_HOUR:
            raise RateLimitError()

        if client_ip:
            self._check_ip_rate(client_ip, now_ts)

        code = f"{secrets.randbelow(1_000_000):06d}"
        send_times.append(now_ts)

        ref.set({
            "code_hash": self._hash_code(code),
            "attempts": 0,
            "created_at": datetime.now(timezone.utc),
            "send_times": send_times,
        })

        return code

    # ── verify ───────────────────────────────────────────
    def verify_code(self, email: str, code: str) -> bool:
        ref = self._ref(email)
        doc = ref.get()

        if not doc.exists:
            raise CodeInvalidError()

        data = doc.to_dict()
        created_at = data.get("created_at")

        if created_at:
            elapsed = (datetime.now(timezone.utc) - created_at).total_seconds()
            if elapsed > _CODE_TTL:
                ref.delete()
                raise CodeExpiredError()

        attempts = data.get("attempts", 0)
        if attempts >= _MAX_ATTEMPTS:
            ref.delete()
            raise AttemptsExceededError()

        if self._hash_code(code) != data.get("code_hash"):
            ref.update({"attempts": attempts + 1})
            raise CodeInvalidError()

        ref.delete()
        return True

    # ── ip rate limit ────────────────────────────────────
    def _check_ip_rate(self, ip: str, now_ts: float):
        ref = self._ip_ref(ip)
        doc = ref.get()
        data = doc.to_dict() if doc.exists else {}
        times = [t for t in (data.get("send_times") or []) if now_ts - t < 3600]
        if len(times) >= _RATE_IP_PER_HOUR:
            raise RateLimitError()
        times.append(now_ts)
        ref.set({"send_times": times})

    # ── email ────────────────────────────────────────────
    async def send_email(self, to: str, code: str, language: str = "ko"):
        settings = get_settings()
        if not settings.mail_api_key:
            logger.warning("chofam mail API key not configured — skipping email send")
            return

        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(
                    settings.mail_api_url,
                    headers={"x-api-key": settings.mail_api_key},
                    json={
                        "to": to,
                        "templateKey": "liv_ay_email_verification",
                        "location": language,
                        "dynamicData": {
                            "code": code,
                            "expiry_note": texts["expiry_note"],
                        },
                    },
                )
            if resp.status_code != 200:
                logger.error(f"Email send failed: {resp.status_code} {resp.text}")
                return
            logger.info(f"Verification email ({language}) sent to {to[:4]}***")
        except Exception as e:
            logger.error(f"Email send failed: {e}")
