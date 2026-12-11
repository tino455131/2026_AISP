"""Official guild-bound identity metadata, never inferred from conversation text."""
BACKEND_MODEL = 'backend:team-identity'
PROMPT_SUFFIX = '+team-identity'
PROMPT_VERSION = 'core-1.1.0'+PROMPT_SUFFIX

def read_identity(c,guild_id):
    from .common import identity
    guild=str(guild_id)
    row=c.execute('SELECT leader_user_id,state,version FROM teams WHERE id=? AND guild_id=?',(identity('guild',guild),guild)).fetchone()
    if not row or row['state']!='active': return {'state':'unconfigured'}
    return {'state':'active','leader_user_id':row['leader_user_id'],'version':row['version']}

def render_identity(value, *, requester_user_id=None, about_requester=False):
    if not value or value.get('state') not in ('active','unconfigured'):
        return '目前無法確認正式組長設定，請稍後再試。'
    if value['state']=='unconfigured':
        return '目前尚未設定正式組長，請伺服器擁有者或 Administrator 使用 /team-setup 指定。'
    if about_requester:
        if not isinstance(requester_user_id,str) or not requester_user_id.isdecimal():
            return '目前無法確認你的身分，請透過 Discord 的本人帳號重新提問。'
        if requester_user_id==value['leader_user_id']:
            return '是，你是目前設定的正式組長。'
        return f"不是，目前正式組長是 <@{value['leader_user_id']}>。"
    return f"目前正式組長是 <@{value['leader_user_id']}>（設定版本 {value['version']}）。"
