"""Inert one-line display of an UNTRUSTED stored title (no language reading): whitespace collapsed, length bounded, markdown escaped,
and every mention form (@everyone/@here, <@user>, <@&role>, <#channel>) broken so it can neither format a message nor ping anybody.
The task receipt (``task_nl_runtime.safe_title``) uses the defaults; the reminder and the progress preview mark a cut with '…'."""
import re

ZERO_WIDTH = '​'


def safe_title(title, limit=200, *, ellipsis=False):
    text = re.sub(r'\s+', ' ', str(title or '')).strip()
    if len(text) > limit:
        text = (text[:limit - 1] + '…') if ellipsis else text[:limit]
    text = re.sub(r'([\\*_~`|])', r'\\\1', text)
    return text.replace('@', '@' + ZERO_WIDTH).replace('<', '<' + ZERO_WIDTH)
