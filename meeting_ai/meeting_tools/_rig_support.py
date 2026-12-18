"""Test-only seam: re-exports the EXISTING real-storage text-meeting rig (``meeting_ai.check_text_meeting``) for the offline
acceptance. Imported lazily by ``acceptance`` only; never by the backend modules (``contract``/``snapshot``/``runtime``...)."""
from team_storage.access_policy import SourceRef

from .. import ask_channel
from ..check_task_foundation import BOT
from ..check_task_resolution_runtime import CHANNEL, GUILD, LEADER
from ..check_text_meeting import CHANNEL_B, END, MEMBER, OTHER, START, Access, MeetingRig, scope_for, source_of, turn

__all__ = ['Access', 'BOT', 'CHANNEL', 'CHANNEL_B', 'END', 'GUILD', 'LEADER', 'MEMBER', 'OTHER', 'START', 'MeetingRig', 'SourceRef',
           'ask_channel', 'scope_for', 'source_of', 'turn']
