"""Format 3: source-free settings may use P38 ordinary DM continuation.

Format 2 remains untouched for issued evidence and source-bound previews.
The original value rendering/questions remain the frozen format-2 contract.
"""
from .settings_presentation import render_settings_preview


def render_settings_preview_v3(row,payload):
    text=render_settings_preview(row,payload)
    text=text.replace('請用 Discord 的「回覆」功能回覆這則草稿；我會保留已填內容，再產生新版草稿。',
        '只有一份有效設定草稿時，你可以直接傳訊息回答。多份草稿或要指定版本時，請用 Discord 的「回覆」功能選擇。')
    return text.replace('如要修改，請用 Discord 的「回覆」功能回覆這則草稿；舊草稿不會自動生效。',
        '如要修改，可直接說明變更；如有多份草稿，請用 Discord 的「回覆」功能指定。舊草稿不會自動生效。')
