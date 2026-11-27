"""Supported chat completions subset: text and one choice, JSON or streaming."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1, max_length=100_000)


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    messages: list[Message] = Field(min_length=1, max_length=100)
    model: str | None = Field(default=None, min_length=1)
    provider: Literal["groq", "openrouter"] | None = None
    stream: bool = Field(default=False, strict=True)
    max_completion_tokens: int = Field(default=512, ge=1, le=8192, strict=True)
    temperature: float | None = Field(default=None, ge=0, le=2)


class AssistantMessage(BaseModel):
    role: Literal["assistant"]
    content: str | None


class Choice(BaseModel):
    index: int = Field(ge=0)
    message: AssistantMessage
    finish_reason: str


class Usage(BaseModel):
    prompt_tokens: int = Field(ge=0, le=9_000_000_000_000_000, strict=True)
    completion_tokens: int = Field(ge=0, le=9_000_000_000_000_000, strict=True)
    total_tokens: int = Field(ge=0, le=9_000_000_000_000_000, strict=True)

    @model_validator(mode="after")
    def consistent_totals(self):
        if self.total_tokens != self.prompt_tokens + self.completion_tokens:
            raise ValueError("Total tokens must equal prompt plus completion tokens.")
        return self


class ChatResponse(BaseModel):
    id: str = Field(min_length=1)
    object: Literal["chat.completion"]
    created: int
    model: str = Field(min_length=1)
    choices: list[Choice] = Field(min_length=1, max_length=1)
    usage: Usage


class Delta(BaseModel):
    role: Literal["assistant"] | None = None
    content: str | None = None


class ChunkChoice(BaseModel):
    index: Literal[0]
    delta: Delta
    finish_reason: str | None = None


class ChatChunk(BaseModel):
    id: str = Field(min_length=1)
    object: Literal["chat.completion.chunk"]
    created: int
    model: str = Field(min_length=1)
    choices: list[ChunkChoice] = Field(max_length=1)
    usage: Usage | None = None
