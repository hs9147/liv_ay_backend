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
    vertex_ai_model: str = Field(default=None, env="VERTEX_AI_MODEL")
    vertex_ai_location: str = Field(default=None, env="VERTEX_AI_LOCATION")

    # PostgreSQL (Cloud SQL — pgvector)
    database_url: str | None = Field(default=None, env="DATABASE_URL")

    # Image Generation
    image_provider: str = Field(default=None, env="IMAGE_PROVIDER")
    local_api_url: str | None = Field(default=None, env="LOCAL_API_URL")
    replicate_api_token: str | None = Field(default=None, env="REPLICATE_API_TOKEN")
    fal_api_key: str | None = Field(default=None, env="FAL_API_KEY")
    replicate_model_id: str = Field(
        default=None,
        env="REPLICATE_MODEL_ID"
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
