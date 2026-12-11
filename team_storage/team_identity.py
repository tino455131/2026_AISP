"""Official guild-bound identity metadata, never inferred from conversation text."""
BACKEND_MODEL = 'backend:team-identity'
PROMPT_VERSION = 'core-1.1.0+team-identity'

def read_identity(c,guild_id):
    from .common import identity
    guild=str(guild_id)
    row=c.execute('SELECT leader_user_id,state,version FROM teams WHERE id=? AND guild_id=?',(identity('guild',guild),guild)).fetchone()
    if not row or row['state']!='active': return {'state':'unconfigured'}
    return {'state':'active','leader_user_id':row['leader_user_id'],'version':row['version']}

def render_identity(value):
    if not value or value.get('state') not in ('active','unconfigured'):
        return '目前無法確認正式組長設定，請稍後再試。'
    if value['state']=='unconfigured':
        return '目前尚未設定正式組長，請伺服器擁有者或 Administrator 使用 /team-setup 指定。'
    return f"目前正式組長是 <@{value['leader_user_id']}>（設定版本 {value['version']}）。"
