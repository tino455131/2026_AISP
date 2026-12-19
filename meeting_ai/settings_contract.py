"""Settings DTOs. Only ApplyTeamSettingsArgs is a model tool argument schema."""
from typing import Literal
from pydantic import BaseModel,ConfigDict,Field
from .tool_contract import ToolArguments

class StrictDTO(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)

class DeliveryWindow(StrictDTO):
    weekdays:list[int]=Field(min_length=1,max_length=7)
    start:str
    end:str

class ReportSchedule(StrictDTO):
    kind:Literal['interval','daily','weekly']
    interval_minutes:int|None=None
    time:str|None=None
    weekdays:list[int]|None=None

class SettingsPatch(StrictDTO):
    timezone:str|None=None
    remind_before_minutes:list[int]|None=None
    followup_interval_minutes:int|None=None
    max_followups:int|None=None
    leader_report_mode:Literal['event','scheduled','both']|None=None
    leader_report_events:list[Literal['blocked','overdue','no_response','progress_updated','contact_failed','task_completed']]|None=None
    leader_report_schedule:ReportSchedule|None=None
    no_response_report_after_minutes:int|None=None
    contact_failed_after_minutes:int|None=None
    daily_summary_time:str|None=None
    delivery_windows:list[DeliveryWindow]|None=None

class ApplyTeamSettingsArgs(ToolArguments):
    draft_id:str=Field(min_length=36,max_length=36)
    draft_version:int=Field(ge=1)

FIELDS=tuple(SettingsPatch.model_fields)
