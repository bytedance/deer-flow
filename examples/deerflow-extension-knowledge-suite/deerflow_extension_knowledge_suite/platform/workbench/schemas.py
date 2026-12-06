"""User-facing input schemas for the fixed tenant administration endpoints."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from ...management.administration._payloads import MANUAL_TEXT

NativeId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,256}$")]
ScopeId = Annotated[str, StringConstraints(pattern=r"^kp1_[a-f0-9]{64}$")]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
Text = Annotated[str, StringConstraints(max_length=4000)]
Content = Annotated[str, StringConstraints(min_length=1, max_length=MANUAL_TEXT)]
URL = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)]
Key = Annotated[str, StringConstraints(pattern=r"^[!-~]{1,4096}$")]
Provider = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
ModelType = Literal["KnowledgeQA", "Embedding", "Rerank"]
ShortText = Annotated[str, StringConstraints(max_length=255)]
ParseStatus = Literal["pending", "unprocessed", "processing", "parsing", "finalizing", "completed", "failed", "cancelled", "draft", "deleting"]
SortField = Literal["updated_at", "created_at", "file_name"]
SortOrder = Literal["asc", "desc"]


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class NonemptyPatch(Payload):
    @model_validator(mode="after")
    def provided(self):
        if not self.model_fields_set or any(getattr(self, key) is None for key in self.model_fields_set):
            raise ValueError("Provide one or more non-null edit fields")
        return self


class Indexing(NonemptyPatch):
    vector_enabled: bool | None = None
    keyword_enabled: bool | None = None
    wiki_enabled: bool | None = None


class Chunking(NonemptyPatch):
    chunk_size: int | None = Field(default=None, ge=100, le=10_000)
    chunk_overlap: int | None = Field(default=None, ge=0, le=10_000)
    separators: list[Annotated[str, StringConstraints(min_length=1, max_length=32)]] | None = Field(default=None, min_length=1, max_length=32)


class Wiki(NonemptyPatch):
    synthesis_model_id: NativeId | Literal[""] | None = None


class LibraryConfig(NonemptyPatch):
    chunking_config: Chunking | None = None
    indexing_strategy: Indexing | None = None
    wiki_config: Wiki | None = None


class LibraryCreate(Payload):
    type: Literal["document"] = "document"
    name: Title
    description: Text = ""
    summary_model_id: NativeId
    embedding_model_id: NativeId | Literal[""] = ""
    indexing_strategy: Indexing
    chunking_config: Chunking

    @model_validator(mode="after")
    def complete(self):
        active = (self.indexing_strategy.vector_enabled, self.indexing_strategy.keyword_enabled, self.indexing_strategy.wiki_enabled)
        if None in active or not any(active) or ((active[0] or active[1]) and not self.embedding_model_id):
            raise ValueError("Declare active indexing strategies and an embedding model for RAG")
        if set(self.chunking_config.model_fields_set) != {"chunk_size", "chunk_overlap", "separators"} or self.chunking_config.chunk_overlap >= self.chunking_config.chunk_size:
            raise ValueError("Supply complete, coherent chunking settings")
        return self


class LibraryPatch(NonemptyPatch):
    name: Title | None = None
    description: Text | None = None
    config: LibraryConfig | None = None


class SettingsPatch(NonemptyPatch):
    llmModelId: NativeId | None = None
    embeddingModelId: NativeId | None = None


class DocumentPatch(NonemptyPatch):
    title: Title | None = None
    description: Text | None = None
    custom_metadata: dict[Annotated[str, StringConstraints(min_length=1, max_length=64)], Text | int | float | bool | None] | None = Field(default=None, max_length=32)


class ManualPatch(Payload):
    title: Title
    content: Content
    status: Literal["draft", "publish"] | None = None


class TagCreate(Payload):
    name: Name
    sort_order: int | None = Field(default=None, ge=0, le=1_000_000)
    color: Annotated[str, StringConstraints(pattern=r"^#[0-9A-Fa-f]{6}$")] | None = None


class TagPatch(NonemptyPatch):
    name: Name | None = None
    sort_order: int | None = Field(default=None, ge=0, le=1_000_000)
    color: Annotated[str, StringConstraints(pattern=r"^#[0-9A-Fa-f]{6}$")] | None = None


class DocumentTags(Payload):
    tag_ids: list[NativeId] = Field(max_length=32)

    @model_validator(mode="after")
    def unique(self):
        if len(set(self.tag_ids)) != len(self.tag_ids):
            raise ValueError("Duplicate tags")
        return self


class Embedding(Payload):
    dimension: int = Field(ge=128, le=4096)
    truncate_prompt_tokens: int = Field(default=0, ge=0, le=100_000)
    supports_dimension_override: bool = False


class EmbeddingPatch(NonemptyPatch):
    dimension: int | None = Field(default=None, ge=128, le=4096)
    truncate_prompt_tokens: int | None = Field(default=None, ge=0, le=100_000)
    supports_dimension_override: bool | None = None


class ModelSpec(NonemptyPatch):
    api: ShortText | None = None
    reasoning: bool | None = None
    input: list[ShortText] | None = Field(default=None, max_length=16)
    context_window: int | None = Field(default=None, ge=1024, le=5_000_000)
    max_output_tokens: int | None = Field(default=None, gt=0, le=1_000_000)
    thinking_levels: dict[ShortText, ShortText | None] | None = Field(default=None, max_length=16)
    # The provider adapter validates field names against the actual model type.
    # An empty mapping is an explicit reset, unlike an omitted compat field.
    compat: dict[ShortText, bool | Literal["max_tokens", "max_completion_tokens"]] | None = Field(default=None, max_length=8)


class _ModelParameters(Payload):
    spec: ModelSpec | None = None
    base_url: URL | None = None
    provider: Provider | None = None
    api_key: Key | None = Field(default=None, repr=False)
    app_secret: Key | None = Field(default=None, repr=False)
    supports_vision: bool | None = None
    context_window: int | None = Field(default=None, ge=1024, le=5_000_000)
    max_output_tokens: int | None = Field(default=None, gt=0, le=1_000_000)
    max_concurrency: int | None = Field(default=None, ge=0, le=1024)


class ModelParameters(_ModelParameters):
    embedding_parameters: Embedding | None = None


class ModelEditParameters(_ModelParameters):
    embedding_parameters: EmbeddingPatch | None = None


class ModelCreate(Payload):
    name: Name
    display_name: ShortText = ""
    description: Text = ""
    type: ModelType
    source: Literal["remote"]
    parameters: ModelParameters

    @model_validator(mode="after")
    def coherent(self):
        if not self.parameters.base_url or not self.parameters.provider:
            raise ValueError("Remote models require provider and endpoint")
        if (self.type == "Embedding") != (self.parameters.embedding_parameters is not None):
            raise ValueError("Embedding parameters belong to embedding models")
        return self


class ModelPatch(NonemptyPatch):
    name: Name | None = None
    display_name: ShortText | None = None
    description: Text | None = None
    type: ModelType | None = None
    source: Literal["local", "remote"] | None = None
    parameters: ModelEditParameters | None = None

    @model_validator(mode="after")
    def no_secrets(self):
        if self.parameters is not None:
            if self.parameters.model_fields_set & {"api_key", "app_secret"}:
                raise ValueError("Use the independent credentials endpoint")
            if any(getattr(self.parameters, field) is None for field in self.parameters.model_fields_set):
                raise ValueError("Omit untouched model parameters instead of sending null")
        return self


class Credentials(NonemptyPatch):
    api_key: Key | None = Field(default=None, repr=False)
    app_secret: Key | None = Field(default=None, repr=False)


class CatalogResolve(Payload):
    provider: Provider
    model: Name
    base_url: URL | None = None
    model_type: ModelType | None = None
    spec: ModelSpec | None = None


class SavedModelTestKey(Payload):
    api_key: Key = Field(repr=False)


class ModelTest(Payload):
    modelName: Name
    baseUrl: URL
    provider: Provider
    apiKey: Key | None = Field(default=None, repr=False)
    appSecret: Key | None = Field(default=None, repr=False)
    source: Literal["remote"] = "remote"
    spec: ModelSpec | None = None
    dimension: int | None = Field(default=None, ge=128, le=4096)
    supportsDimensionOverride: bool | None = None
