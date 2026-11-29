"""Load reviewed core instructions without exposing metadata or maintenance notes."""

from pathlib import Path

CORE_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "core.md"


def load_core_prompt() -> str:
    """Read the versioned Markdown body; fail closed if the file is missing or malformed."""
    text = CORE_PROMPT_PATH.read_text(encoding="utf-8-sig").replace("\r\n", "\n")
    if not text.startswith("---\n"):
        raise ValueError("Core prompt metadata is missing")
    sections = text.split("\n---\n")
    if len(sections) != 3:
        raise ValueError("Core prompt must separate metadata, instructions and maintenance notes")
    instructions = sections[1].strip()
    if not instructions or not instructions.startswith("# Project Assistant 核心規範"):
        raise ValueError("Core prompt instructions are missing")
    return instructions
