"""P06 reproducible demo using a disposable synthetic DB; no keys/network/live DB."""
import json
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlite_api import SQLiteStore
from team_storage import StorageError
from team_storage.common import identity
from team_storage.evidence import (ProvenanceTracker,read_project_history,capture_project_evidence,
    PrivateCommandEvent,capture_private_command)
from team_storage.membership import observe_member


def run_demo(path):
    legacy=SQLiteStore(path);store=legacy.team;team=store.configure_team('10','30')
    observe_member(store,'10','31',active=True)
    legacy.save_message(1,10,20,30,'Prepare the report','2026-12-09T00:00:00Z')
    legacy.save_message(2,10,21,31,'Related discussion from B','2026-12-09T00:01:00Z')
    store.history_version_snapshot('10','20');store.history_version_snapshot('10','21')
    a=identity(team,'channel','20');b=identity(team,'channel','21')
    trace=ProvenanceTracker(team)
    trace.observe(read_project_history(store,10,20));trace.observe(read_project_history(store,10,21))
    evidence=capture_project_evidence(store,trace,a,'1',expected_author_id='30')
    rejected=False
    try:capture_project_evidence(store,trace,a,'999')
    except StorageError as exc:rejected=exc.error_code=='INVALID_EVIDENCE'
    private=capture_private_command(store,PrivateCommandEvent('10','30','interaction:100','interaction','SYNTHETIC_PRIVATE_REASON'),purpose='task_assignment')
    task=store.assign_task(team,'30','Report','Shared work only','31','2099-12-10T10:00:00Z',source_ids=[a],
        assignment_event_key='demo-assignment',source_ref_id=evidence.id,provenance=trace.snapshot(),private_evidence_ref=private)
    with store.connection() as c:
        sources={r[0] for r in c.execute('SELECT source_id FROM resource_sources WHERE resource_id=?',(task['id'],))}
        private_stored=bool(c.execute('SELECT evidence_excerpt FROM command_evidence WHERE id=?',(private.id,)).fetchone()[0])
    legacy.delete_message(1,10,channel_id=20)
    with store.connection() as c:
        preserved=c.execute('SELECT evidence_excerpt FROM source_refs WHERE id=?',(evidence.id,)).fetchone()[0]=='Prepare the report'
    shared=store.get_task_progress(team,task['id'],'30',[a,b])
    return {'all_observed_sources_retained':sources=={a,b},'fake_message_rejected':rejected,
        'task_evidence_retained_after_delete':preserved and shared['task']['id']==task['id'],
        'deleted_message_excluded_from_history':not read_project_history(store,10,20).messages,
        'private_excerpt_isolated':private_stored and 'SYNTHETIC_PRIVATE_REASON' not in json.dumps([shared,asdict(trace.snapshot())])}


def main():
    with TemporaryDirectory(prefix='aisp-p06-') as directory:
        result=run_demo(Path(directory)/'synthetic.sqlite3')
    print(json.dumps(result,ensure_ascii=True,indent=2))
    return 0 if all(result.values()) else 1


if __name__=='__main__':raise SystemExit(main())
