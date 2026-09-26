from __future__ import annotations

from pydantic import BaseModel, Field


class Config(BaseModel):
    auto_ping_proposal_approval_threshold: int = Field(default=3, ge=1)
    # Silently ignore messages that would ping this many users or more.
    auto_ping_burst_threshold: int = Field(default=5, ge=1)
