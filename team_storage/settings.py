"""Validated local-time scheduling primitives shared by settings and delivery eligibility."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import re

def minute(value, *, end=False):
    if end and value=='24:00': return 1440
    if not isinstance(value,str) or not re.fullmatch(r'\d{2}:\d{2}',value): raise ValueError('HH:MM required')
    hours,minutes=map(int,value.split(':'))
    if not 0<=hours<24 or not 0<=minutes<60: raise ValueError('Invalid local time')
    return hours*60+minutes

def weekdays(value):
    if not isinstance(value,list) or not value or any(type(x) is not int or not 0<=x<=6 for x in value) or len(value)!=len(set(value)):
        raise ValueError('weekdays must contain unique integers 0..6 (Monday=0)')

def validate_schedule(config):
    minute(config['daily_summary_time'])
    windows=config['delivery_windows']
    if not isinstance(windows,list) or not windows: raise ValueError('At least one delivery window is required')
    for window in windows:
        if set(window)!={'weekdays','start','end'}: raise ValueError('Invalid delivery window')
        weekdays(window['weekdays'])
        if minute(window['start'])==minute(window['end'],end=True): raise ValueError('Ambiguous empty window')
    mode=config['leader_report_mode']
    if mode not in ('event','scheduled','both'): raise ValueError('Invalid report mode')
    if mode in ('scheduled','both'):
        schedule=config.get('leader_report_schedule')
        if not isinstance(schedule,dict): raise ValueError('Report schedule required')
        kind=schedule.get('kind')
        if kind=='interval':
            if type(schedule.get('interval_minutes')) is not int or schedule['interval_minutes']<=0: raise ValueError('Positive interval required')
        elif kind in ('daily','weekly'):
            minute(schedule['time'])
            if kind=='weekly': weekdays(schedule['weekdays'])
        else: raise ValueError('Invalid schedule kind')

def allowed_at(instant,zone,windows):
    local=instant.astimezone(ZoneInfo(zone));now=local.hour*60+local.minute;day=local.weekday()
    for window in windows:
        start=minute(window['start']);end=minute(window['end'],end=True);days=window['weekdays']
        if start<end and day in days and start<=now<end: return True
        if start>end and ((day in days and now>=start) or ((day-1)%7 in days and now<end)): return True
    return False

def next_allowed(instant,zone,windows):
    if allowed_at(instant,zone,windows): return instant
    # Walk UTC minutes to respect DST gaps/folds without guessing ambiguous local offsets.
    candidate=instant.replace(second=0,microsecond=0)+timedelta(minutes=1)
    for _ in range(8*24*60):
        if allowed_at(candidate,zone,windows): return candidate
        candidate+=timedelta(minutes=1)
    raise ValueError('No delivery window in the next eight days')
