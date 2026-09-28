from pydantic import BaseModel, Field


class Config(BaseModel):
    osu_replay_review_allowed_group_ids: set[int] = Field(
        default_factory=lambda: {473296961}
    )
