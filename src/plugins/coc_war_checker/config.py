from pydantic import BaseModel, Field


class UserReminderConfig(BaseModel):
    qq_id: int
    group_id: int
    hours: str = "8,20"
    minute: int = 0


def _default_user_reminders() -> list[UserReminderConfig]:
    return [
        UserReminderConfig(
            qq_id=2591482572,
            group_id=712531032,
            hours="8,20",
            minute=0,
        )
    ]


class Config(BaseModel):
    coc_war_group_id: int = 939830691
    coc_war_clan_tag: str = "#2LL0PRJGU"
    coc_war_api_token: str = ""
    coc_war_api_base_url: str = "http://100.115.20.35:8081/v1"
    coc_war_proxy: str = ""
    coc_war_timeout_seconds: float = 15.0
    coc_war_poll_enabled: bool = True
    coc_war_poll_hours: str = "0,6,12,18"
    coc_war_poll_minute: int = 5
    coc_war_align_buffer_seconds: int = 60
    coc_war_quiet_start_hour: int = 0
    coc_war_quiet_end_hour: int = 8
    coc_war_quiet_catchup_min_gap_hours: float = 3.0
    coc_war_min_cache_seconds: int = 60
    coc_war_max_cache_seconds: int = 600
    coc_war_ack_emoji_id: str = "124"
    coc_war_user_reminders: list[UserReminderConfig] = Field(
        default_factory=_default_user_reminders
    )
