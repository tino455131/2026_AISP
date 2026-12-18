"""P51: the ONE shared formatter of bot-written times (display only).

A time the bot shows to a person is ``YYYY/MM/DD HH:MM`` in the team's confirmed zone: always with the date (so a deadline that
crosses midnight stays unambiguous), never seconds, offset or zone name. Without a trustworthy zone (no confirmed settings, a
transition pending, an invalid proof or an unknown pinned name) the instant is shown in UTC and says so (``... UTC``); the
machine's local time is never used. A confirmed ``UTC`` zone is "known" and carries no label, unlike the fallback.

This module only converts for DISPLAY. Stored instants, tool arguments/results, filters, cursors, comparisons, the trusted "now"
the model reasons with and every authorization stay in their raw RFC 3339 form. Nothing here rewrites free text: callers pass a
structured instant at the final rendering boundary. An immutable preview pins ``DisplayClock.pinned(zone)`` (the zone name
sealed with it) so replays reproduce the same text after the team zone changes.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from .common import StorageError
from .task_resolution import SettingsProof, _zone_names, event_instant, parse_instant, read_settings_proof

FORMAT = '%Y/%m/%d %H:%M'
FALLBACK_LABEL = 'UTC'
FALLBACK_NOTICE = '時間以 UTC 顯示（團隊尚未確認時區）'
UNSET = '（未設定）'


def _instant(value):
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError('naive')
        return value.astimezone(timezone.utc)
    return parse_instant(value)


@dataclass(frozen=True)
class DisplayClock:
    """A display zone. ``zone`` is a confirmed/pinned IANA key, or None = UTC fallback (said so in every text)."""
    zone: str | None = None

    @classmethod
    def pinned(cls, zone):
        """The clock of a zone name sealed with an immutable preview; an unusable name is the (labelled) UTC fallback."""
        return cls(zone if isinstance(zone, str) and zone in _zone_names() else None)

    @property
    def known(self):
        return self.zone is not None

    @property
    def notice(self):
        """One header line for a multi-time text: '' when the zone is known (no zone label is ever shown then)."""
        return '' if self.known else FALLBACK_NOTICE

    def format(self, instant, *, missing=UNSET):
        """'2026/12/19 17:00' (known) or '2026/12/19 09:00 UTC' (fallback); ``missing`` for an absent/invalid instant."""
        try:
            moment = _instant(instant)
            if self.zone is None:
                return moment.strftime(FORMAT) + ' ' + FALLBACK_LABEL
            return moment.astimezone(ZoneInfo(self.zone)).strftime(FORMAT)
        except (StorageError, ValueError, TypeError, OverflowError, OSError, KeyError):
            return missing


def zone_in(c, store, team_id, reference_at, *, now=None):
    """``zone_at`` on an OPEN connection/transaction (never opens another one)."""
    try:
        proof = read_settings_proof(c, store, team_id, _instant(reference_at),
                                    now=_instant(now) if now is not None else parse_instant(store.now()))
    except Exception:
        return None
    return proof.timezone if isinstance(proof, SettingsProof) else None


def zone_at(store, team_id, reference_at, *, now=None):
    """The confirmed zone name proven for ``reference_at`` (read-only DB projection), else None. ``now`` only moves the
    "already effective" cut-off (used to show a just-applied version whose effective instant is not yet past)."""
    try:
        with store.connection() as c:
            return zone_in(c, store, team_id, reference_at, now=now)
    except Exception:
        return None


def clock_at(store, team_id, reference_at, *, now=None):
    return DisplayClock(zone_at(store, team_id, reference_at, now=now))


SETTINGS_KEYS = ('effective_at', 'sealed_until', 'expires_at')


def settings_display(store, team_id, data):
    """Display companions ``{key}_display`` of the raw instants of a settings-apply outcome (raw fields are NOT touched).
    An applied version is shown in the zone it put into effect; a blocked/other outcome in the zone confirmed now."""
    try:
        if data.get('state') == 'applied' and data.get('effective_at'):
            effective = _instant(data['effective_at'])
            clock = clock_at(store, team_id, effective, now=effective)
        else:
            clock = clock_at(store, team_id, parse_instant(store.now()))
    except Exception:
        clock = DisplayClock()
    return {k + '_display': clock.format(data[k]) for k in SETTINGS_KEYS if isinstance(data.get(k), str) and data[k]}


def clock_for(store, scope):
    """The clock of one trusted event (the zone confirmed when that event happened)."""
    try:
        return clock_at(store, scope.team_id, event_instant(scope.event_key))
    except Exception:
        return DisplayClock()


def render(store, team_id, reference_at, instant, *, missing=UNSET):
    """One-shot display of ``instant`` for the settings confirmed at ``reference_at``."""
    return clock_at(store, team_id, reference_at).format(instant, missing=missing)
