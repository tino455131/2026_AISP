"""Load reviewed core instructions without exposing metadata or maintenance notes."""

from pathlib import Path
from hashlib import sha256
from types import MappingProxyType

CORE_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "core.md"


class LoadedPrompt(str):
    """String-compatible instructions plus the metadata from the same file read."""
    def __new__(cls,body,metadata):
        value=super().__new__(cls,body)
        value.metadata=MappingProxyType(dict(metadata))
        value.revision=(metadata.get('prompt_id','core')+'@'+metadata.get('version','unversioned')
                        +':'+sha256(body.encode('utf-8')).hexdigest()[:16])
        return value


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
    metadata={}
    for line in sections[0].splitlines()[1:]:
        if not line.strip():continue
        if ':' not in line:raise ValueError('Invalid core metadata')
        name,value=line.split(':',1)
        if not name.strip() or name.strip() in metadata:raise ValueError('Duplicate core metadata')
        metadata[name.strip()]=value.strip().strip('\"\'')
    return LoadedPrompt(instructions,metadata)
