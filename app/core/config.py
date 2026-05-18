from pydantic_settings import BaseSettings
from pydantic import Field
from functools import lru_cache


class Settings(BaseSettings):
    # Google Cloud
    gcp_project_id: str = Field(..., env="GCP_PROJECT_ID")
    gcp_region: str = Field(default="asia-northeast3", env="GCP_REGION")

    # Firebase
    firebase_credential_path: str | None = Field(default=None, env="FIREBASE_CREDENTIAL_PATH")

    # Firestore
    firestore_database: str = Field(default="(default)", env="FIRESTORE_DATABASE")

    # Cloud Storage
    gcs_bucket_name: str = Field(..., env="GCS_BUCKET_NAME")

    # Vertex AI
    vertex_ai_model: str | None = Field(default=None, env="VERTEX_AI_MODEL")
    vertex_ai_location: str | None = Field(default=None, env="VERTEX_AI_LOCATION")

    # Supabase (RAG vector store)
    supabase_url: str | None = Field(default=None, env="SUPABASE_URL")
    supabase_key: str | None = Field(default=None, env="SUPABASE_KEY")

    # Upstash Redis (optional scene cache)
    upstash_redis_url: str | None = Field(default=None, env="UPSTASH_REDIS_URL")
    upstash_redis_token: str | None = Field(default=None, env="UPSTASH_REDIS_TOKEN")

    # Image Generation — provider routing
    image_provider: str | None = Field(default=None, env="IMAGE_PROVIDER")
    local_api_url: str | None = Field(default=None, env="LOCAL_API_URL")
    base_url: str = Field(default="http://localhost:8000", env="BASE_URL")
    replicate_api_token: str | None = Field(default=None, env="REPLICATE_API_TOKEN")
    fal_api_key: str | None = Field(default=None, env="FAL_API_KEY")
    huggingface_endpoint: str | None = Field(default=None, env="HUGGINGFACE_ENDPOINT")
    replicate_model_id: str | None = Field(default=None, env="REPLICATE_MODEL_ID")

    # Image Generation — style-specific models (Replicate)
    image_model_anime: str | None = Field(
        default="cagliostrolab/animagine-xl-3.1", env="IMAGE_MODEL_ANIME"
    )
    image_model_watercolor: str | None = Field(
        default="stabilityai/stable-diffusion-xl-base-1.0", env="IMAGE_MODEL_WATERCOLOR"
    )
    image_model_sketch: str | None = Field(
        default="runwayml/stable-diffusion-v1-5", env="IMAGE_MODEL_SKETCH"
    )
    image_model_realistic: str | None = Field(
        default="SG161222/Realistic_Vision_V5.1_noVAE", env="IMAGE_MODEL_REALISTIC"
    )

    # Video Generation
    video_provider: str | None = Field(default=None, env="VIDEO_PROVIDER")
    video_model: str | None = Field(
        default="anotherjesse/zeroscope-v2-xl", env="VIDEO_MODEL"
    )

    # App
    app_env: str = Field(default="development", env="APP_ENV")
    debug: bool = Field(default=False, env="DEBUG")
    allowed_origins: str = Field(
        default="https://liv-ay.com,https://www.liv-ay.com",
        env="ALLOWED_ORIGINS",
    )

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @property
    def origins_list(self) -> list[str]:
        return [o.strip() for o in self.allowed_origins.split(",")]

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"


@lru_cache()
def get_settings() -> Settings:
    return Settings()
