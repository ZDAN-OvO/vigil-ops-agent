import math
import re

from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from vigil_kb.models import AccessContext, NonBlank


class TokenBinding(AccessContext):
    token: SecretStr

    @field_validator("token")
    @classmethod
    def bearer_syntax(cls, value: SecretStr) -> SecretStr:
        if not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", value.get_secret_value()):
            raise ValueError("令牌必须使用 Bearer 令牌字符集")
        return value


class ProviderSettings(BaseModel):
    base_url: NonBlank
    api_key: SecretStr | None = None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="KB_", extra="ignore")

    database_url: SecretStr
    host: str = "127.0.0.1"
    port: int = Field(default=8095, ge=1, le=65535)
    allowed_hosts: tuple[str, ...] = ("127.0.0.1:*", "localhost:*")
    allowed_origins: tuple[str, ...] = ()
    tokens: tuple[TokenBinding, ...] = ()
    embedding_base_url: str = "https://api.siliconflow.cn/v1"
    embedding_model: NonBlank = "BAAI/bge-m3"
    embedding_dim: int = Field(default=1024, ge=1, le=16000)
    embedding_api_key: SecretStr | None = None
    embedding_providers: dict[str, ProviderSettings] = Field(default_factory=dict)
    embedding_batch_size: int = Field(default=16, ge=1, le=128)
    rerank_base_url: str = "https://api.siliconflow.cn/v1"
    rerank_model: NonBlank = "BAAI/bge-reranker-v2-m3"
    rerank_api_key: SecretStr | None = None
    rerank_threshold: float = 0.138
    hybrid_search: bool = False
    chunk_chars: int = Field(default=1500, ge=100, le=20000)
    table_context_chars: int = Field(default=300, ge=0, le=2000)
    mineru_executable: str = "mineru-kit"
    mineru_timeout: float = Field(default=900, gt=0)
    provider_timeout: float = Field(default=30, gt=0)

    @field_validator("rerank_threshold")
    @classmethod
    def finite_threshold(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("重排阈值必须是有限数值")
        return value
