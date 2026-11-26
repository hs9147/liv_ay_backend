from pydantic_settings import BaseSettings
from pydantic import Field
from functools import lru_cache


class Settings(BaseSettings):
    # Google Cloud
    gcp_project_id: str = Field(..., env="GCP_PROJECT_ID")
    gcp_region: str = Field(default="us-central1", env="GCP_REGION")

    # Firestore
    firestore_database: str = Field(default="(default)", env="FIRESTORE_DATABASE")

    # 내부 호출 (app-api → media-api). 비어 있으면 in-process로 부른다 —
    # media-api를 띄우기 전에도, 로컬에서도 그대로 돈다.
    media_api_url: str | None = Field(default=None, env="MEDIA_API_URL")
    # 내부 엔드포인트를 부를 수 있는 서비스 계정의 **이름**(도메인 앞부분).
    # 전체 이메일은 프로젝트 ID를 품는데 그건 시크릿이라, 추적되는 파일에 적을 수
    # 없다. 이름만 두고 런타임에 GCP_PROJECT_ID와 붙인다.
    # 비면 내부 호출을 전부 거절한다.
    internal_caller_sa_name: str | None = Field(default=None, env="INTERNAL_CALLER_SA_NAME")

    # Cloud Storage
    gcs_bucket_name: str = Field(..., env="GCS_BUCKET_NAME")

    # Vertex AI
    vertex_ai_model: str | None = Field(default=None, env="VERTEX_AI_MODEL")

    # AI — Gameplay (장면 생성, 힌트 등; 미설정 시 VERTEX_AI_MODEL 사용)
    ai_provider_gameplay: str = Field(default="vertex", env="AI_PROVIDER_GAMEPLAY")
    ai_model_gameplay: str | None = Field(default=None, env="AI_MODEL_GAMEPLAY")

    # AI — Episode Generation (에피소드 생성; 미설정 시 VERTEX_AI_MODEL 사용)
    ai_provider_episode: str = Field(default="vertex", env="AI_PROVIDER_EPISODE")
    ai_model_episode: str | None = Field(default=None, env="AI_MODEL_EPISODE")

    # AI — gpt-oss (Vertex AI Model Garden MaaS, OpenAI 호환 엔드포인트).
    # ai_provider_gameplay/ai_provider_episode를 "gpt_oss"로 설정하면 사용된다.
    gpt_oss_model: str = Field(default="openai/gpt-oss-120b-maas", env="GPT_OSS_MODEL")

    # AI — 자체 모델(Ollama). 어드민이 앱에서 켠 요청만 게임 AI를 여기로 보낸다.
    # 비우면 기능이 꺼진다. 연결이 안 되면(PC 꺼짐) 평소 모델로 넘어간다.
    ollama_base_url: str | None = Field(default=None, env="OLLAMA_BASE_URL")
    ollama_model: str = Field(default="qwen3:8b", env="OLLAMA_MODEL")
    ollama_connect_timeout: float = Field(default=3.0, env="OLLAMA_CONNECT_TIMEOUT")
    ollama_timeout: float = Field(default=180.0, env="OLLAMA_TIMEOUT")
    # 자체 이미지: SD WebUI(Forge, A1111 호환 API). 비우면 이미지는 평소 공급자
    self_image_url: str | None = Field(default=None, env="SELF_IMAGE_URL")
    self_image_checkpoint: str | None = Field(default=None, env="SELF_IMAGE_CHECKPOINT")
    # 화풍별 체크포인트(비우면 위 기본 체크포인트로 그린다). 세미리얼 기본 설정은 DreamShaper XL Turbo 기준
    self_image_checkpoint_realistic: str | None = Field(default=None, env="SELF_IMAGE_CHECKPOINT_REALISTIC")
    self_image_checkpoint_semi_realistic: str | None = Field(default=None, env="SELF_IMAGE_CHECKPOINT_SEMI_REALISTIC")
    # 리얼애니(애니+실사 혼합 2.5D) 후보군 — 실사처럼 장부로 고른다
    self_image_checkpoint_real_anime: str | None = Field(default=None, env="SELF_IMAGE_CHECKPOINT_REAL_ANIME")
    # 성인 모델 후보(쉼표로 여러 개). NSFW 필터를 해제한 어드민만 화풍별로 골라 쓸 수 있다
    self_image_checkpoint_adult: str | None = Field(default=None, env="SELF_IMAGE_CHECKPOINT_ADULT")
    self_image_checkpoint_adult_realistic: str | None = Field(default=None, env="SELF_IMAGE_CHECKPOINT_ADULT_REALISTIC")
    self_image_checkpoint_adult_semi_realistic: str | None = Field(default=None, env="SELF_IMAGE_CHECKPOINT_ADULT_SEMI_REALISTIC")
    self_image_timeout: float = Field(default=240.0, env="SELF_IMAGE_TIMEOUT")
    # 자체 음성: Mac mini의 mlx-audio 서버(OpenAI 호환 /v1/audio/speech)에서 Qwen3-TTS VoiceDesign.
    # 목소리는 이름이 아니라 설명(instruct)으로 고르고, seed를 고정해 매번 같은 음색이 나게 한다.
    self_tts_url: str | None = Field(default=None, env="SELF_TTS_URL")
    self_tts_model: str = Field(default="mlx-community/Qwen3-TTS-12Hz-1.7B-VoiceDesign-bf16", env="SELF_TTS_MODEL")
    self_tts_instruct_male: str = Field(
        default="clear, warm baritone voice of an adult man, natural and expressive storytelling delivery",
        env="SELF_TTS_INSTRUCT_MALE",
    )
    self_tts_instruct_female: str = Field(
        default="clear, warm mezzo-soprano voice of an adult woman, natural and expressive storytelling delivery",
        env="SELF_TTS_INSTRUCT_FEMALE",
    )
    self_tts_seed: int = Field(default=7, env="SELF_TTS_SEED")
    # 자체 모델 서버가 공개 주소(Caddy) 뒤에 있을 때 보내는 Bearer 토큰. 로컬 터널이면 비운다
    self_model_token: str | None = Field(default=None, env="SELF_MODEL_TOKEN")

    # AI — Moderation (유저 입력 유해성 판정; 미설정 시 VERTEX_AI_MODEL 사용)
    ai_model_moderation: str | None = Field(default=None, env="AI_MODEL_MODERATION")

    # Supabase (RAG vector store)
    supabase_url: str | None = Field(default=None, env="SUPABASE_URL")
    supabase_key: str | None = Field(default=None, env="SUPABASE_KEY")
    # 벡터 저장소 Postgres 접속 문자열. Supabase의 직접 접속 DSN도, GCP VM의
    # 내부 IP도 같은 형식이라 이 값 하나로 대상을 바꾼다.
    #   postgresql://user:pw@10.0.0.5:5432/livay
    # 비어 있으면 기존 Supabase 클라이언트(PostgREST) 경로를 쓴다.
    postgres_dsn: str | None = Field(default=None, env="POSTGRES_DSN")

    # Upstash Redis (optional scene cache)
    upstash_redis_url: str | None = Field(default=None, env="UPSTASH_REDIS_URL")
    upstash_redis_token: str | None = Field(default=None, env="UPSTASH_REDIS_TOKEN")

    # TTS — provider 선택 (kokoro | chirp3 | elevenlabs)
    tts_provider: str = Field(default="chirp3", env="TTS_PROVIDER")
    # TTS — 언어별 provider 오버라이드 (미설정 시 TTS_PROVIDER 공통값 사용)
    tts_provider_ko: str | None = Field(default=None, env="TTS_PROVIDER_KO")
    tts_provider_en: str | None = Field(default=None, env="TTS_PROVIDER_EN")
    tts_provider_ja: str | None = Field(default=None, env="TTS_PROVIDER_JA")
    tts_provider_zh: str | None = Field(default=None, env="TTS_PROVIDER_ZH")
    # TTS — 언어×성별별 보이스(모델) 오버라이드 (미설정 시 provider 기본 보이스 사용)
    tts_voice_ko_male: str | None = Field(default=None, env="TTS_VOICE_KO_MALE")
    tts_voice_ko_female: str | None = Field(default=None, env="TTS_VOICE_KO_FEMALE")
    tts_voice_en_male: str | None = Field(default=None, env="TTS_VOICE_EN_MALE")
    tts_voice_en_female: str | None = Field(default=None, env="TTS_VOICE_EN_FEMALE")
    tts_voice_ja_male: str | None = Field(default=None, env="TTS_VOICE_JA_MALE")
    tts_voice_ja_female: str | None = Field(default=None, env="TTS_VOICE_JA_FEMALE")
    tts_voice_zh_male: str | None = Field(default=None, env="TTS_VOICE_ZH_MALE")
    tts_voice_zh_female: str | None = Field(default=None, env="TTS_VOICE_ZH_FEMALE")
    elevenlabs_api_key: str | None = Field(default=None, env="ELEVENLABS_API_KEY")

    # Image Generation — provider routing (타입별 분리; 미설정 시 IMAGE_PROVIDER 공통값 사용)
    image_provider: str | None = Field(default=None, env="IMAGE_PROVIDER")
    image_provider_character: str | None = Field(default=None, env="IMAGE_PROVIDER_CHARACTER")
    image_provider_cover: str | None = Field(default=None, env="IMAGE_PROVIDER_COVER")
    image_provider_scene: str | None = Field(default=None, env="IMAGE_PROVIDER_SCENE")
    image_provider_closeup: str | None = Field(default=None, env="IMAGE_PROVIDER_CLOSEUP")
    image_provider_background: str | None = Field(default=None, env="IMAGE_PROVIDER_BACKGROUND")

    # Vertex AI Image Generation (Imagen)
    vertex_imagen_model: str = Field(default="imagen-3.0-fast-generate-001", env="VERTEX_IMAGEN_MODEL")
    vertex_imagen_edit_model: str = Field(default="imagen-3.0-capability-001", env="VERTEX_IMAGEN_EDIT_MODEL")
    local_api_url: str | None = Field(default=None, env="LOCAL_API_URL")
    replicate_api_token: str | None = Field(default=None, env="REPLICATE_API_TOKEN")
    fal_api_key: str | None = Field(default=None, env="FAL_API_KEY")
    huggingface_endpoint: str | None = Field(default=None, env="HUGGINGFACE_ENDPOINT")
    huggingface_endpoint_background: str | None = Field(default=None, env="HUGGINGFACE_ENDPOINT_BACKGROUND")
    huggingface_endpoint_cover: str | None = Field(default=None, env="HUGGINGFACE_ENDPOINT_COVER")
    replicate_model_id: str | None = Field(default=None, env="REPLICATE_MODEL_ID")
    vertex_imagen_model_background: str | None = Field(default=None, env="VERTEX_IMAGEN_MODEL_BACKGROUND")
    vertex_image_model_background: str | None = Field(default=None, env="VERTEX_IMAGE_MODEL_BACKGROUND")
    vertex_imagen_model_cover: str | None = Field(default=None, env="VERTEX_IMAGEN_MODEL_COVER")

    # Image Generation — style-specific models (Replicate)
    image_model_anime: str = Field(
        default="aisha-ai-official/animagine-xl-v4-opt:cfd0f86fbcd03df45fca7ce83af9bb9c07850a3317303fe8dcf677038541db8a", env="IMAGE_MODEL_ANIME"
    )
    image_model_webtoon: str = Field(
        default="aisha-ai-official/animagine-xl-v4-opt:cfd0f86fbcd03df45fca7ce83af9bb9c07850a3317303fe8dcf677038541db8a", env="IMAGE_MODEL_WEBTOON"
    )
    image_model_comics: str = Field(
        default="black-forest-labs/flux-dev", env="IMAGE_MODEL_COMICS"
    )
    image_model_semi_realistic: str = Field(
        default="google/imagen-4-fast", env="IMAGE_MODEL_SEMI_REALISTIC"
    )
    image_model_realistic: str = Field(
        default="google/imagen-4-fast", env="IMAGE_MODEL_REALISTIC"
    )
    image_model_diorama: str = Field(
        default="black-forest-labs/flux-dev", env="IMAGE_MODEL_DIORAMA"
    )
    image_model_pixel_art: str = Field(
        default="black-forest-labs/flux-dev", env="IMAGE_MODEL_PIXEL_ART"
    )
    image_model_game_cg: str = Field(
        default="google/imagen-4-fast", env="IMAGE_MODEL_GAME_CG"
    )
    image_model_background: str | None = Field(default=None, env="IMAGE_MODEL_BACKGROUND")
    image_model_cover: str | None = Field(default=None, env="IMAGE_MODEL_COVER")

    # Image Generation — img2img / IP-Adapter (provider별)
    sdwebui_openpose_model: str | None = Field(default=None, env="SDWEBUI_OPENPOSE_MODEL")
    sdwebui_ip_adapter_model: str | None = Field(default=None, env="SDWEBUI_IP_ADAPTER_MODEL")
    replicate_img2img_model: str = Field(default="flux-kontext-apps/multi-image-list", env="REPLICATE_IMG2IMG_MODEL")
    replicate_img2img_model_single: str = Field(default="black-forest-labs/flux-kontext-dev", env="REPLICATE_IMG2IMG_MODEL_SINGLE")
    replicate_img2img_model_multi: str | None = Field(default=None, env="REPLICATE_IMG2IMG_MODEL_MULTI")
    replicate_img2img_model_closeup: str | None = Field(default=None, env="REPLICATE_IMG2IMG_MODEL_CLOSEUP")
    fal_model_id: str = Field(default="fal-ai/flux/dev", env="FAL_MODEL_ID")
    fal_model_id_background: str | None = Field(default=None, env="FAL_MODEL_ID_BACKGROUND")
    fal_model_id_cover: str | None = Field(default=None, env="FAL_MODEL_ID_COVER")
    fal_img2img_model: str = Field(default="fal-ai/flux-pro/kontext/multi", env="FAL_IMG2IMG_MODEL")
    fal_img2img_model_single: str = Field(default="fal-ai/flux-kontext/dev", env="FAL_IMG2IMG_MODEL_SINGLE")
    fal_img2img_model_multi: str | None = Field(default=None, env="FAL_IMG2IMG_MODEL_MULTI")
    fal_img2img_model_closeup: str | None = Field(default=None, env="FAL_IMG2IMG_MODEL_CLOSEUP")

    # Image Generation — style-specific models (SD WebUI checkpoint)
    sdwebui_model_anime: str | None = Field(default=None, env="SDWEBUI_MODEL_ANIME")
    sdwebui_model_webtoon: str | None = Field(default=None, env="SDWEBUI_MODEL_WEBTOON")
    sdwebui_model_semi_realistic: str | None = Field(default=None, env="SDWEBUI_MODEL_SEMI_REALISTIC")
    sdwebui_model_realistic: str | None = Field(default=None, env="SDWEBUI_MODEL_REALISTIC")
    sdwebui_model_comics: str | None = Field(default=None, env="SDWEBUI_MODEL_COMICS")
    sdwebui_model_diorama: str | None = Field(default=None, env="SDWEBUI_MODEL_DIORAMA")
    sdwebui_model_pixel_art: str | None = Field(default=None, env="SDWEBUI_MODEL_PIXEL_ART")
    sdwebui_model_game_cg: str | None = Field(default=None, env="SDWEBUI_MODEL_GAME_CG")
    sdwebui_model_background: str | None = Field(default=None, env="SDWEBUI_MODEL_BACKGROUND")
    sdwebui_model_cover: str | None = Field(default=None, env="SDWEBUI_MODEL_COVER")
    # Video Generation — img2vid 모델 (이미지→비디오)
    video_img2vid_model: str = Field(default="stability-ai/stable-video-diffusion", env="VIDEO_IMG2VID_MODEL")
    fal_video_img2vid_model: str = Field(default="fal-ai/stable-video", env="FAL_VIDEO_IMG2VID_MODEL")

    # Video Generation — provider routing
    video_provider: str | None = Field(default=None, env="VIDEO_PROVIDER")

    # Video Generation — style-specific models (Replicate)
    video_model_anime: str = Field(default="anotherjesse/zeroscope-v2-xl", env="VIDEO_MODEL_ANIME")
    video_model_webtoon: str = Field(default="anotherjesse/zeroscope-v2-xl", env="VIDEO_MODEL_WEBTOON")
    video_model_semi_realistic: str = Field(default="anotherjesse/zeroscope-v2-xl", env="VIDEO_MODEL_SEMI_REALISTIC")
    video_model_realistic: str = Field(default="anotherjesse/zeroscope-v2-xl", env="VIDEO_MODEL_REALISTIC")

    # Video Generation — style-specific models (fal.ai)
    fal_video_model_anime: str = Field(default="fal-ai/fast-svd", env="FAL_VIDEO_MODEL_ANIME")
    fal_video_model_webtoon: str = Field(default="fal-ai/fast-svd", env="FAL_VIDEO_MODEL_WEBTOON")
    fal_video_model_semi_realistic: str = Field(default="fal-ai/fast-svd", env="FAL_VIDEO_MODEL_SEMI_REALISTIC")
    fal_video_model_realistic: str = Field(default="fal-ai/fast-svd", env="FAL_VIDEO_MODEL_REALISTIC")

    # Video Generation — ByteDance Seedance (fal.ai 경유, img2vid)
    # 모델 경로는 env로 바꿀 수 있게 둔다(pro↔lite 전환, 버전 갱신).
    seedance_video_model: str = Field(
        default="fal-ai/bytedance/seedance/v1/pro/image-to-video", env="SEEDANCE_VIDEO_MODEL",
    )
    seedance_video_duration: int = Field(default=5, env="SEEDANCE_VIDEO_DURATION")

    # Video Generation — Google Veo (Vertex AI)
    veo_model: str = Field(default="veo-2.0-generate-001", env="VEO_MODEL")

    # Video Generation — Kling AI
    kling_api_key: str | None = Field(default=None, env="KLING_API_KEY")
    kling_secret_key: str | None = Field(default=None, env="KLING_SECRET_KEY")
    kling_model: str = Field(default="kling-v2-master", env="KLING_MODEL")
    fal_kling_model: str = Field(default="fal-ai/kling-video/v2.5-turbo/pro/image-to-video", env="FAL_KLING_MODEL")

    # Video Generation — Runway ML
    runway_api_key: str | None = Field(default=None, env="RUNWAY_API_KEY")
    runway_model: str = Field(default="gen4_turbo", env="RUNWAY_MODEL")

    # Video Generation — Pika Labs
    pika_api_key: str | None = Field(default=None, env="PIKA_API_KEY")
    pika_model: str = Field(default="pika-2.2", env="PIKA_MODEL")

    # Payment - Google Play
    android_package_name: str | None = Field(default=None, env="ANDROID_PACKAGE_NAME")
    google_play_key_json: str | None = Field(default=None, env="GOOGLE_PLAY_KEY_JSON")

    # Payment - App Store
    apple_bundle_id: str | None = Field(default=None, env="APPLE_BUNDLE_ID")
    apple_api_key_id: str | None = Field(default=None, env="APPLE_API_KEY_ID")
    apple_api_issuer_id: str | None = Field(default=None, env="APPLE_API_ISSUER_ID")
    apple_api_private_key: str | None = Field(default=None, env="APPLE_API_PRIVATE_KEY")
    # StoreKit2 JWS 서명 검증용 Apple Root CA - G3 인증서 경로 (PEM/DER)
    # 미설정 시 서명 검증을 건너뛰고 Server API 검증으로 대체
    apple_root_cert_path: str | None = Field(default=None, env="APPLE_ROOT_CERT_PATH")
    # 딥링크 리다이렉트 페이지의 앱스토어 폴백 버튼용 (미설정 시 해당 버튼 숨김)
    apple_app_store_id: str | None = Field(default=None, env="APPLE_APP_STORE_ID")

    # App
    app_env: str = Field(default="development", env="APP_ENV")
    debug: bool = Field(default=False, env="DEBUG")
    allowed_origins: str = Field(
        default="https://liv-ay.com,https://www.liv-ay.com,https://liv-ay.web.app,https://liv-ay.cho-fam.com",
        env="ALLOWED_ORIGINS",
    )
    # Studio 웹 오리진 — ② studio-api 전용 CORS (앱 오리진과 분리, 아키텍처 설계 v1.0 AD6)
    studio_allowed_origins: str = Field(
        default="https://studio.liv-ay.com",
        env="STUDIO_ALLOWED_ORIGINS",
    )

    # Email (chofam 공통 메일 발송 API — 이메일 인증 코드 발송)
    mail_api_url: str = Field(default="https://cho-fam.web.app/api/mail/send", env="MAIL_API_URL")
    mail_api_key: str | None = Field(default=None, env="MAIL_API_KEY")

    # Payout (chofam 토스 지급대행 프록시 — 크리에이터 현금화 입금)
    payout_api_url: str = Field(default="https://cho-fam.web.app/api/payout", env="PAYOUT_API_URL")
    payout_api_key: str | None = Field(default=None, env="PAYOUT_API_KEY")

    # Billing (chofam 토스 결제 승인 프록시 — 웹 젬 구매)
    billing_api_url: str = Field(default="https://cho-fam.web.app/api", env="BILLING_API_URL")
    billing_api_key: str | None = Field(default=None, env="BILLING_API_KEY")

    # Toss Payments 클라이언트 키 (프론트엔드 전용)
    toss_payments_client_key: str | None = Field(default=None, env="TOSS_PAYMENTS_CLIENT_KEY")

    # 인앱결제 영수증 검증을 건너뛰고 통과시킨다(QA 전용). 기본값은 False다 —
    # app_env 기본값이 "development"라, 검증 우회를 app_env로만 판단하면 운영에서
    # APP_ENV가 누락됐을 때 모든 영수증이 통과한다. 설정 실수가 곧 무료 결제가
    # 되지 않도록 명시적으로 켜야만 우회한다.
    iap_mock_receipts: bool = Field(default=False, env="IAP_MOCK_RECEIPTS")

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @property
    def origins_list(self) -> list[str]:
        return [o.strip() for o in self.allowed_origins.split(",")]

    @property
    def studio_origins_list(self) -> list[str]:
        return [o.strip() for o in self.studio_allowed_origins.split(",")]

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        extra = "ignore"


@lru_cache()
def get_settings() -> Settings:
    return Settings()
