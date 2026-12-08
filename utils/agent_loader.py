import yaml
from pathlib import Path
from pydantic import BaseModel
from typing import List, Dict, Any, Optional

class AgentConfig(BaseModel):
    name: str
    description: str
    model: str
    temperature: float = 0.1
    tools: List[str] = []
    system_instruction: str = ""

def load_agent_spec(spec_name: str) -> AgentConfig:
    """
    Loads an agent spec from specs/<spec_name>.agent.md
    Expects YAML frontmatter enclosed in --- and the rest is the system instruction.
    """
    spec_path = Path(f"specs/{spec_name}.agent.md")
    if not spec_path.exists():
        # Fallback to absolute if called from nested dir
        spec_path = Path(__file__).parent.parent / "specs" / f"{spec_name}.agent.md"
        if not spec_path.exists():
            raise FileNotFoundError(f"Could not find agent spec: {spec_name}")
            
    content = spec_path.read_text(encoding="utf-8")
    
    frontmatter = {}
    instruction = content
    
    if content.startswith("---"):
        parts = content.split("---", 2)
        if len(parts) == 3:
            try:
                frontmatter = yaml.safe_load(parts[1]) or {}
                instruction = parts[2].strip()
            except yaml.YAMLError:
                pass
                
    return AgentConfig(
        name=frontmatter.get("name", spec_name),
        description=frontmatter.get("description", ""),
        model=frontmatter.get("model", "anthropic/claude-4.6-sonnet"),
        temperature=frontmatter.get("temperature", 0.1),
        tools=frontmatter.get("tools", []),
        system_instruction=instruction
    )
