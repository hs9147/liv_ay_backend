# ── 빌드 스테이지 ──────────────────────────────────────────
FROM python:3.12-slim AS builder

WORKDIR /app

# 빌드 도구
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    && rm -rf /var/lib/apt/lists/*

COPY requirements/ requirements/
# **media.txt는 안 깐다.** 미디어 생성·인코딩은 전부 media-api가 가진다(③ 분리
# B단계 종료). 이 이미지에서 replicate·google-genai·Pillow·ffmpeg가 빠지면
# 콜드 스타트가 그만큼 짧아진다 — app-api는 MIN_INSTANCES=0이라 그게 곧 체감이다.
RUN pip install --no-cache-dir --prefix=/install -r requirements/base.txt -r requirements/ai.txt


# ── 런타임 스테이지 ────────────────────────────────────────
FROM python:3.12-slim AS runtime

WORKDIR /app

# Pillow + soundfile(libsndfile) 의존성
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 \
    libglib2.0-0t64 \
    libsndfile1 \
    && rm -rf /var/lib/apt/lists/*

# 빌드 스테이지에서 패키지만 복사 (이미지 최소화)
COPY --from=builder /install /usr/local

# 앱 코드
COPY app/ ./app/

# 비루트 유저 실행 (보안)
RUN useradd -m -u 1000 appuser && chown -R appuser /app
USER appuser

# Cloud Run: PORT 환경변수 사용
ENV PORT=8080
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

# 헬스체크 (curl 미설치 이미지이므로 이미 존재하는 python3로 대체, $PORT 동적 사용)
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://localhost:$PORT/health', timeout=5)" || exit 1

# exec로 셸을 대체해 uvicorn이 PID 1로 SIGTERM을 직접 받도록 하면서 $PORT를 동적으로 사용
CMD exec uvicorn app.main:app \
    --host 0.0.0.0 \
    --port ${PORT} \
    --workers 1 \
    --loop uvloop \
    --no-access-log
