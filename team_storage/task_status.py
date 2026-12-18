"""The ONE task-status policy (no imports, so any storage module may use it without an import cycle).

``OPEN`` tasks are the live work; ``CLOSED`` tasks stay queryable, referable and explicitly reopenable (history is never hidden).
Only ``DUPLICATE_STATUSES`` take part when a NEW task is compared against stored ones: the comparison is by status only,
never by due date, so an overdue open/blocked task still counts and a completed/cancelled one never does."""
CLOSED = ('completed', 'cancelled')
OPEN = ('in_progress', 'blocked')           # 'not_started' is retired (migration 003); a new/reopened task is in_progress
STATUSES = OPEN + CLOSED
DUPLICATE_STATUSES = OPEN
