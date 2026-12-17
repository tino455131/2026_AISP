"""Trusted DB evidence and request-scoped project provenance; never model arguments."""
from dataclasses import dataclass, field
from threading import RLock
from types import MappingProxyType

from .common import StorageError, identity, digest
from .membership import require_member


@dataclass(frozen=True)
class ProjectSnapshot:
    team_id: str
    source_versions: tuple[tuple[str,int], ...] = ()
    evidence_ids: tuple[str, ...] = ()
    captured_ids: tuple[str, ...] = ()
    private_owner_ids: tuple[str, ...] = field(default=(), repr=False)

    def __post_init__(self):
        versions=tuple(self.source_versions);refs=tuple(self.evidence_ids);captured=tuple(self.captured_ids)
        if (any(not isinstance(s,str) or not s or type(v) is not int or v<0 for s,v in versions)
                or len({s for s,_ in versions})!=len(versions) or any(not isinstance(e,str) or not e for e in (*refs,*captured))
                or not set(captured).issubset(refs)):
            raise StorageError('INVALID_EVIDENCE')
        object.__setattr__(self,'source_versions',tuple(sorted(versions)))
        object.__setattr__(self,'evidence_ids',tuple(sorted(set(refs))))
        object.__setattr__(self,'captured_ids',tuple(sorted(set(captured))))
        if any(not isinstance(owner,str) or not owner.isascii() or not owner.isdecimal() for owner in self.private_owner_ids):
            raise StorageError('INVALID_EVIDENCE')
        object.__setattr__(self,'private_owner_ids',tuple(sorted(set(self.private_owner_ids))))

    @property
    def source_ids(self):return tuple(source for source,_ in self.source_versions)


@dataclass(frozen=True)
class HistorySnapshot:
    team_id: str
    source_id: str
    history_version: int
    messages: tuple = field(repr=False)


def _message_digest(source,row):
    return digest({'source':source,'message':str(row['message_id']),'author':str(row['user_id']),
                   'content':row['content'],'created_at':row['created_at'],'edited_at':row['edited_at']})


class ProvenanceTracker:
    """One per request, shared by invocation copies. No private command text is stored here."""
    def __init__(self,team_id):
        self.team_id=team_id;self._versions={};self._evidence=set();self._captured=set();self._receipts={};self._private=set();self._lock=RLock()

    def observe_private(self, owner_id):
        owner=str(owner_id)
        if not owner.isascii() or not owner.isdecimal():raise StorageError('INVALID_EVIDENCE')
        with self._lock:self._private.add(owner)

    def _include(self,source,version):
        if source in self._versions and self._versions[source]!=version:
            raise StorageError('HISTORY_CHANGED')
        self._versions[source]=version

    def observe(self,snapshot):
        if not isinstance(snapshot,HistorySnapshot) or snapshot.team_id!=self.team_id:
            raise StorageError('INVALID_EVIDENCE')
        with self._lock:
            self._include(snapshot.source_id,snapshot.history_version)
            for row in snapshot.messages:
                key=(snapshot.source_id,str(row['message_id']));value=_message_digest(snapshot.source_id,row)
                if key in self._receipts and self._receipts[key]!=value:raise StorageError('HISTORY_CHANGED')
                self._receipts[key]=value

    def observe_resource(self,store,c,resource_id):
        """Called only for content already selected by the live-authorized memory reader."""
        with self._lock:
            for source in store.source_ids(c,resource_id,self.team_id):
                row=c.execute("SELECT history_version FROM sources WHERE id=? AND team_id=? AND availability='present'",(source,self.team_id)).fetchone()
                if not row:raise StorageError('HISTORY_CHANGED')
                self._include(source,row[0])
            self._evidence.update(r[0] for r in c.execute('SELECT source_ref_id FROM resource_evidence WHERE resource_id=? AND team_id=?',(resource_id,self.team_id)))

    def include(self,snapshot):
        """Trusted inclusion of ALREADY VERIFIED dependency metadata (versions + evidence IDs, no text and never
        'captured'): a sealed P15 record's pinned deps, validated against the current DB by its own verifier."""
        if not isinstance(snapshot,ProjectSnapshot) or snapshot.team_id!=self.team_id:raise StorageError('INVALID_EVIDENCE')
        with self._lock:
            for source,version in snapshot.source_versions:self._include(source,version)
            self._evidence.update(snapshot.evidence_ids)

    def union(self,other):
        """Answer provenance = this tracker's snapshot merged with ``other``'s (e.g. the isolated memory tracker).
        Conflicting versions of one source fail closed; private owners and captured IDs are preserved."""
        a,b=self.snapshot(),other.snapshot()
        if a.team_id!=b.team_id:raise StorageError('INVALID_EVIDENCE')
        merged=dict(a.source_versions)
        for source,version in b.source_versions:
            if merged.setdefault(source,version)!=version:raise StorageError('HISTORY_CHANGED')
        return ProjectSnapshot(a.team_id,tuple(merged.items()),a.evidence_ids+b.evidence_ids,a.captured_ids+b.captured_ids,
                               a.private_owner_ids+b.private_owner_ids)

    def receipt(self,source,message):
        with self._lock:
            value=self._receipts.get((source,str(message)))
            if value is None:raise StorageError('INVALID_EVIDENCE','Message was not observed through the trusted reader')
            return self._versions[source],value

    def attach(self,evidence_id):
        """Attach only after capture has revalidated a raw message in this request."""
        with self._lock:
            self._evidence.add(evidence_id);self._captured.add(evidence_id)

    def snapshot(self):
        with self._lock:return ProjectSnapshot(self.team_id,tuple(sorted(self._versions.items())),tuple(sorted(self._evidence)),tuple(sorted(self._captured)),tuple(sorted(self._private)))


def _read(c,guild,channel,*,limit=100,message_id=None):
    if type(limit) is not int or not 1<=limit<=1000:raise StorageError('INVALID_ARGUMENT')
    if any(not str(v).isascii() or not str(v).isdecimal() or int(v)<=0 for v in (guild,channel,*(() if message_id is None else (message_id,)))):
        raise StorageError('INVALID_ARGUMENT')
    team=identity('guild',str(guild));source=identity(team,'channel',str(channel))
    row=c.execute("SELECT history_version FROM sources WHERE id=? AND team_id=? AND availability='present'",(source,team)).fetchone()
    if not row:raise StorageError('INVALID_EVIDENCE')
    columns={r[1] for r in c.execute('PRAGMA table_info(messages)')}
    author='user_id' if 'user_id' in columns else 'author_id' if 'author_id' in columns else None
    if author is None:raise StorageError('INVALID_EVIDENCE')
    live=''.join(' AND '+name+' IS NULL' for name in ('deleted_at','invalidated_at') if name in columns)
    if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deleted_messages'").fetchone():
        live+=' AND NOT EXISTS (SELECT 1 FROM deleted_messages d WHERE d.guild_id=messages.guild_id AND d.message_id=messages.message_id)'
    specific=' AND message_id=?' if message_id is not None else ''
    params=[int(guild),int(channel)]+([int(message_id)] if message_id is not None else [])+[limit]
    rows=c.execute(f'''SELECT * FROM (SELECT message_id,guild_id,channel_id,{author} AS user_id,content,created_at,edited_at
        FROM messages WHERE guild_id=? AND channel_id=? AND content<>'' {live}{specific}
        ORDER BY created_at DESC,message_id DESC LIMIT ?) ORDER BY created_at,message_id''',params).fetchall()
    return HistorySnapshot(team,source,row[0],tuple(MappingProxyType(dict(r)) for r in rows))


def read_project_history(store,guild_id,channel_id,*,limit=100,message_id=None):
    with store.connection() as c:return _read(c,guild_id,channel_id,limit=limit,message_id=message_id)


def validate_snapshot(c,team,snapshot):
    if not isinstance(snapshot,ProjectSnapshot) or snapshot.team_id!=team:raise StorageError('INVALID_EVIDENCE')
    for source,version in snapshot.source_versions:
        row=c.execute('SELECT history_version,availability FROM sources WHERE id=? AND team_id=?',(source,team)).fetchone()
        if not row or row['availability']!='present' or row['history_version']!=version:
            raise StorageError('HISTORY_CHANGED')
    refs=[]
    for eid in snapshot.evidence_ids:
        row=c.execute('SELECT id,source_id FROM source_refs WHERE id=? AND team_id=?',(eid,team)).fetchone()
        if not row or row['source_id'] not in snapshot.source_ids:raise StorageError('INVALID_EVIDENCE')
        refs.append((row['source_id'],eid))
    return refs


def validate_current_ref(c,team,eid,actor):
    row=c.execute('''SELECT r.*,s.channel_id,t.guild_id FROM source_refs r
        JOIN sources s ON s.id=r.source_id AND s.team_id=r.team_id
        JOIN teams t ON t.id=r.team_id WHERE r.id=? AND r.team_id=? AND r.author_id=?''',(eid,team,str(actor))).fetchone()
    if not row or not row['message_id']:raise StorageError('INVALID_EVIDENCE')
    current=_read(c,row['guild_id'],row['channel_id'],message_id=row['message_id'])
    if len(current.messages)!=1 or _message_digest(row['source_id'],current.messages[0])!=row['content_digest']:
        raise StorageError('INVALID_EVIDENCE')


@dataclass(frozen=True)
class ProjectEvidence:
    id: str
    team_id: str
    source_id: str
    message_id: str
    author_id: str
    content_digest: str


def capture_project_evidence(store,tracker,source_id,message_id,*,expected_author_id=None,start=0,length=2000):
    if type(start) is not int or start<0 or type(length) is not int or not 1<=length<=2000:
        raise StorageError('INVALID_ARGUMENT')
    version,witness=tracker.receipt(source_id,message_id)
    with store.connection(write=True) as c:
        source=c.execute('SELECT s.channel_id,t.guild_id FROM sources s JOIN teams t ON t.id=s.team_id WHERE s.id=? AND s.team_id=?',(source_id,tracker.team_id)).fetchone()
        if not source:raise StorageError('INVALID_EVIDENCE')
        observed=_read(c,source['guild_id'],source['channel_id'],message_id=message_id)
        if observed.history_version!=version:raise StorageError('HISTORY_CHANGED')
        if len(observed.messages)!=1:raise StorageError('INVALID_EVIDENCE')
        row=observed.messages[0]
        if _message_digest(source_id,row)!=witness or (expected_author_id is not None and str(row['user_id'])!=str(expected_author_id)):
            raise StorageError('INVALID_EVIDENCE')
        excerpt=row['content'][start:start+length]
        if not excerpt.strip():raise StorageError('INVALID_EVIDENCE')
        eid=identity(tracker.team_id,'message-evidence',source_id,str(message_id),witness,start,length)
        c.execute('''INSERT OR IGNORE INTO source_refs(id,team_id,source_id,message_id,author_id,captured_at,content_digest,evidence_excerpt,edited_at_capture)
            VALUES (?,?,?,?,?,?,?,?,?)''',(eid,tracker.team_id,source_id,str(message_id),str(row['user_id']),store.now(),witness,excerpt,row['edited_at']))
    tracker.attach(eid)
    return ProjectEvidence(eid,tracker.team_id,source_id,str(message_id),str(row['user_id']),witness)


@dataclass(frozen=True)
class PrivateCommandEvent:
    """Created only by a trusted DM/interaction controller, never from model parameters."""
    guild_id: str
    actor_id: str
    event_key: str
    kind: str
    content: str = field(repr=False)


@dataclass(frozen=True)
class PrivateEvidenceRef:
    id: str
    team_id: str
    owner_id: str
    content_digest: str = field(repr=False)
    purpose: str | None = None


def capture_private_command(store,event,*,purpose=None,start=0,length=2000,ttl_seconds=86400):
    import re
    from .private_proof import PURPOSES, record
    if (not isinstance(event,PrivateCommandEvent) or not isinstance(event.content,str) or event.kind not in ('dm','interaction')
            or not re.fullmatch(('message' if event.kind=='dm' else 'interaction')+r':[1-9][0-9]*',event.event_key)
            or purpose not in PURPOSES or type(start) is not int or start<0 or type(length) is not int or not 1<=length<=2000):
        raise StorageError('INVALID_ARGUMENT')
    team=identity('guild',str(event.guild_id))
    with store.connection(write=True) as c:
        require_member(c,team,event.actor_id)
        excerpt=event.content[start:start+length]
        eid=store._private_evidence(c,team,event.actor_id,event.event_key,excerpt,kind=event.kind,ttl_seconds=ttl_seconds,keyed=True)
        content_digest=c.execute('SELECT content_digest FROM command_evidence WHERE id=?',(eid,)).fetchone()[0]
        record(c,team,event.actor_id,'private-proof:'+eid,{'evidence_id':eid,'purpose':purpose,'event_key':event.event_key},store.now())
        return PrivateEvidenceRef(eid,team,str(event.actor_id),content_digest,purpose)


def validate_private_ref(c,team,actor,ref,now,*,purpose=None,resource_id=None):
    if not isinstance(ref,PrivateEvidenceRef) or ref.team_id!=team or ref.owner_id!=str(actor):
        raise StorageError('INVALID_EVIDENCE')
    row=c.execute('SELECT content_digest,evidence_excerpt,redacted_at,expires_at FROM command_evidence WHERE id=? AND team_id=? AND owner_id=?',(ref.id,team,str(actor))).fetchone()
    if not row or row['content_digest']!=ref.content_digest or row['redacted_at'] or not row['evidence_excerpt'] or row['expires_at']<=now:
        raise StorageError('INVALID_EVIDENCE')
    from .private_proof import purpose as validate_purpose,record
    if not purpose or ref.purpose!=purpose:raise StorageError('INVALID_EVIDENCE')
    validate_purpose(c,team,ref.id,actor,purpose)
    if resource_id:
        record(c,team,actor,'private-proof-use:'+ref.id,{'evidence_id':ref.id,'purpose':purpose,'resource_id':resource_id},now,resource=resource_id)
    return ref.id
