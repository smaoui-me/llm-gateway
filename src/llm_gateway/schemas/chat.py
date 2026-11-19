"""Supported subset of the chat completions API: text, one choice, no streaming."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1, max_length=100_000)


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    messages: list[Message] = Field(min_length=1, max_length=100)
    model: str | None = Field(default=None, min_length=1)
    provider: Literal["groq", "openrouter"] | None = None
    stream: Literal[False] = False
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
    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)


class ChatResponse(BaseModel):
    id: str = Field(min_length=1)
    object: Literal["chat.completion"]
    created: int
    model: str = Field(min_length=1)
    choices: list[Choice] = Field(min_length=1, max_length=1)
    usage: Usage
