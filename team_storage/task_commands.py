"""Task schema limits shared by the structured task tools (P50).

There is no command grammar here: every natural-language question is answered by the model's structured task call
and verified by the backend schema. Only the numeric limits used by the model-call schema remain.
"""

DEADLINE_LIMIT = 60
TITLE_LIMIT = 200
