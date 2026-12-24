"""Reviewed read-only settings query modules (P40 / TOOL12).

Loaded ONLY by ``meeting_ai.settings_query_runtime`` into its own dedicated registry, never by ``settings_registry`` or the extension
policy. The module is offered to no model: the DM ingress executes it from the model's structured ``settings_help`` choice.
"""
