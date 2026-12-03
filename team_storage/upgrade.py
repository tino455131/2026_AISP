"""Explicit additive upgrade/backfill command. Backups are private local files."""
import argparse
import json
from pathlib import Path
import sqlite3

from .migrations import migrate
from .store import TeamStore, StorageError

def upgrade(path):
    result=migrate(path)
    store=TeamStore(path,initialize=False)
    imported=skipped=0
    with store.connection() as c:
        exists=c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='text_meetings'").fetchone()
        meetings=[dict(r) for r in c.execute('SELECT * FROM text_meetings')] if exists else []
    for row in meetings:
        if row.get('deleted_at') or row.get('invalidated_at'): continue
        try:
            for key in ('summary','source_message_ids','speakers'):
                if isinstance(row.get(key),str): row[key]=json.loads(row[key])
            with store.connection(write=True) as c: store.mirror_text_meeting(c,row)
            imported+=1
        except (StorageError,ValueError,TypeError,sqlite3.IntegrityError):
            # Preserve non-conforming legacy rows; do not guess missing provenance/timestamps.
            skipped+=1
    with store.connection() as c:
        integrity=c.execute('PRAGMA integrity_check').fetchone()[0]
        fk=list(c.execute('PRAGMA foreign_key_check'))
        total=c.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchone()[0]
    if integrity!='ok' or fk: raise RuntimeError('Post-upgrade integrity check failed')
    return {**result,'mirrored_text_meetings':imported,'unmapped_legacy_meetings':skipped,'integrity':integrity,'foreign_key_violations':len(fk),'total_tables':total}

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',required=True,type=Path)
    args=parser.parse_args()
    print(json.dumps(upgrade(args.db),ensure_ascii=True))

if __name__=='__main__': main()
