"""Trusted membership observations from the Discord logger, never model arguments.

One logger serializes full REST snapshots and freshly verified member events per guild.
These functions preserve project history and never select a replacement task owner.
"""
from .common import StorageError, identity


def _discord_id(value):
    value = str(value)
    if not value.isascii() or not value.isdecimal() or int(value) <= 0:
        raise StorageError('INVALID_ARGUMENT', 'A positive Discord ID is required')
    return value


def require_member(c, team, user):
    if not c.execute("SELECT 1 FROM team_members WHERE team_id=? AND user_id=? AND membership_state='active'",
                     (team, str(user))).fetchone():
        raise StorageError('ROLE_REQUIRED', 'Current team membership is required')


def _team(store, c, guild):
    team = identity('guild', guild)
    c.execute("INSERT OR IGNORE INTO teams(id,guild_id,state,version,created_at) VALUES (?,?,'unconfigured',1,?)",
              (team, guild, store.now()))
    return team


def _set(store, c, team, user, active):
    old = c.execute('SELECT membership_state FROM team_members WHERE team_id=? AND user_id=?',
                    (team, user)).fetchone()
    if active:
        c.execute("""INSERT INTO team_members(team_id,user_id,membership_state,joined_at)
            VALUES (?,?,'active',?) ON CONFLICT(team_id,user_id)
            DO UPDATE SET membership_state='active',left_at=NULL""", (team, user, store.now()))
    elif old:
        c.execute("UPDATE team_members SET membership_state='left',left_at=COALESCE(left_at,?) WHERE team_id=? AND user_id=?",
                  (store.now(), team, user))
    # Known departure blocks old queued work even if it was claimed before the event.
    # Retain leases so an already-started Discord ACK can still be recorded truthfully.
    if not active:
        c.execute("""UPDATE deliveries SET processing_state='paused',hold_reason='access_denied'
            WHERE team_id=? AND state<>'sent'
            AND (processing_state='active' OR (processing_state='paused' AND hold_reason='permission_unverified'))
            AND (requester_user_id=? OR artifact_id IN
              (SELECT id FROM artifacts WHERE team_id=? AND destination_kind='dm' AND destination_id=?))""",
                  (team, user, team, user))


def replace_members(store, guild_id, human_user_ids):
    """Commit only a COMPLETE, successfully fetched human roster. Bots are filtered upstream."""
    guild = _discord_id(guild_id)
    users = {_discord_id(user) for user in human_user_ids}  # validate before any writes
    with store.connection(write=True) as c:
        team = _team(store, c, guild)
        previous = {r['user_id'] for r in c.execute(
            "SELECT user_id FROM team_members WHERE team_id=? AND membership_state='active'", (team,))}
        for user in sorted(users):
            _set(store, c, team, user, True)
        for user in sorted(previous - users):
            _set(store, c, team, user, False)
        return {'active': len(users), 'left': len(previous - users)}


def observe_member(store, guild_id, user_id, *, active):
    """Single freshly REST-verified observation; a rejoin never resumes old paused deliveries."""
    guild, user = _discord_id(guild_id), _discord_id(user_id)
    if not isinstance(active, bool):
        raise StorageError('INVALID_ARGUMENT')
    with store.connection(write=True) as c:
        team = _team(store, c, guild)
        _set(store, c, team, user, active)


def delivery_member_left(c, delivery):
    """Supplement live Discord checks with known departures, including in-flight work."""
    artifact = c.execute('SELECT destination_kind,destination_id FROM artifacts WHERE id=? AND team_id=?',
                         (delivery['artifact_id'], delivery['team_id'])).fetchone()
    users = {delivery['requester_user_id']}
    if artifact and artifact['destination_kind'] == 'dm':
        users.add(artifact['destination_id'])
    return any(c.execute("SELECT 1 FROM team_members WHERE team_id=? AND user_id=? AND membership_state='left'",
                         (delivery['team_id'], user)).fetchone() for user in users if user)
