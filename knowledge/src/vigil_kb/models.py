from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class KnowledgeType(StrEnum):
    BUSINESS_KNOWLEDGE = "business_knowledge"
    OPERATION_CONSTRAINT = "operation_constraint"
    RUNBOOK = "runbook"
    INCIDENT_POSTMORTEM = "incident_postmortem"


class ReviewStatus(StrEnum):
    DRAFT = "draft"
    APPROVED = "approved"


class BlockKind(StrEnum):
    HEADING = "heading"
    TEXT = "text"
    TABLE = "table"
    CODE = "code"


@dataclass(frozen=True)
class Block:
    kind: BlockKind
    content: str
    section: tuple[str, ...]
    page: int | None = None
    line_start: int | None = None
    line_end: int | None = None


@dataclass(frozen=True)
class Chunk:
    content: str
    search_text: str
    block_ordinals: tuple[int, ...]
    location: str
    sha256: str


@dataclass(frozen=True)
class ParsedDocument:
    blocks: tuple[Block, ...]
    parser_version: str
    raw_sha256: str
    normalized_sha256: str


class AccessContext(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: NonBlank
    acl_roles: tuple[NonBlank, ...] = Field(min_length=1)
    allowed_environments: tuple[NonBlank, ...] = Field(min_length=1)


class DocumentMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: NonBlank
    tenant_id: NonBlank
    acl_roles: tuple[NonBlank, ...] = Field(min_length=1)
    environment: NonBlank
    knowledge_type: KnowledgeType
    service: NonBlank | None = None
    owner: NonBlank | None = None
    source: NonBlank
    effective_from: AwareDatetime | None = None
    effective_to: AwareDatetime | None = None

    @model_validator(mode="after")
    def validate_interval(self):
        if self.effective_from and self.effective_to and self.effective_from >= self.effective_to:
            raise ValueError("有效期终点必须晚于起点")
        return self


@dataclass(frozen=True)
class EmbeddingSpec:
    model: str
    dim: int
    preprocess_version: str = "v1"
    provider: str = "default"


@dataclass(frozen=True)
class EmbeddingSet:
    id: UUID
    spec: EmbeddingSpec


class SearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: Annotated[NonBlank, Field(max_length=4000)]
    knowledge_types: list[KnowledgeType] = Field(default_factory=list, min_length=1)
    service: NonBlank | None = None
    top_k: int = Field(default=5, ge=1, le=20)


class ChunkInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chunk_id: NonBlank


class KnowledgeError(RuntimeError):
    """可直接向知识库操作员展示的错误。"""
