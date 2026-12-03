"""Generate the review HTML from the runtime DDL using SQLite :memory: only."""
from pathlib import Path
import argparse
import hashlib
import html
import json
import sqlite3

ROOT=Path(__file__).resolve().parents[1]

def render(verification=None):
    sql=(ROOT/'team_storage/schema.sql').read_text(encoding='utf-8')+'\n'+(ROOT/'team_storage/002_history_memory.sql').read_text(encoding='utf-8')
    notes=json.loads((ROOT/'scripts/database_schema_notes.json').read_text(encoding='utf-8'))
    c=sqlite3.connect(':memory:');c.execute('PRAGMA foreign_keys=ON');c.executescript(sql)
    tables=[]
    for name,ddl in c.execute("SELECT name,sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY rowid").fetchall():
        entry={'name':name,**notes.get(name,{'group':'來源與證據','purpose':name,'spec':'runtime schema'})}
        entry['fields']=[ddl[ddl.index('(')+1:ddl.rindex(')')].strip()];entry['rules']=[]
        entry['columns']=[dict(zip(['cid','name','type','notnull','default','pk'],r)) for r in c.execute('PRAGMA table_info('+name+')')]
        entry['foreignKeys']=[dict(zip(['id','seq','table','from','to','on_update','on_delete','match'],r)) for r in c.execute('PRAGMA foreign_key_list('+name+')')]
        entry['uniqueKeys']=[[r[2] for r in c.execute('PRAGMA index_info("'+index[1]+'")')] for index in c.execute('PRAGMA index_list('+name+')').fetchall() if index[2] and not index[4]]
        tables.append(entry)
    template=(ROOT/'scripts/database_design.template.html').read_text(encoding='utf-8')
    validation='此頁由 runtime DDL 產生；正式升級、審查及測試結果請見精簡報告。'
    if verification:
        info=json.loads(Path(verification).read_text(encoding='utf-8'))
        validation=f"驗證狀態：{info.get('status','待確認')}。詳見精簡報告；已知測試範圍與限制分開記錄。"
    rendered=template.replace('__TABLE_DATA__',json.dumps(tables,ensure_ascii=False).replace('</','<\\/')).replace('__SQL_TEXT__',html.escape(sql)).replace('__TABLE_COUNT__',str(len(tables))).replace('__VALIDATION__',html.escape(validation))
    (ROOT/'docs/database-design.html').write_text(rendered,encoding='utf-8')
    (ROOT/'docs/database-design.schema.sql').write_text(sql,encoding='utf-8')
    print(json.dumps({'tables':len(tables),'schema_sha256':hashlib.sha256(sql.encode()).hexdigest(),'in_memory_only':True}))

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--verification');args=parser.parse_args();render(args.verification)
