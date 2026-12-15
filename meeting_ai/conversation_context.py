"""Presentation for trusted conversational metadata, never execution authority."""


def clarification_text(requester):
    value=(requester or {}).get('conversation_focus',{})
    state=value.get('state') if isinstance(value,dict) else None
    if state=='awaiting_delivery':
        return '設定草稿尚未確認送達，請等候草稿，或傳「待確認」重新查看；目前尚未套用設定。'
    if state=='paused':
        return '剛才的設定對話已暫停。若要繼續，請傳「回到設定」，或用 Discord 回覆要繼續的草稿。'
    if state=='expired':
        return '上一份設定草稿已超過確認期限，尚未套用，正式設定沒有變更。若要沿用該草稿已填的內容，請傳「回到設定」，收到新版草稿後再回答其中的問題。'
    if state=='selection_required':
        return '目前無法唯一對應要繼續的設定草稿。請傳「待確認」，再用 Discord 回覆你要處理的那則草稿；尚未修改設定。'
    return '目前沒有足夠的有效前文可確認這段話的意思，請補充要接續的問題或操作。'
