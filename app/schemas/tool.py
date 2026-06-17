from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field
import inspect

class ToolSpec(BaseModel):
    """Standardized specification for any tool in the platform."""
    name: str
    display_name: str
    description: str
    type: str = "tool" # tool | workflow
    code: Optional[str] = None
    function_name: str = "main"
    is_background: bool = False
    source: str = "database" # codebase | database
    visibility: str = "user" # user | system
    status: str = "approved"
    auto_size_args: List[str] = Field(default_factory=list) # Parameters typed as AssetID
    return_type: Optional[Any] = None # Return type hint
    outputs: Dict[str, Any] = Field(default_factory=dict) # Output schema (legacy/manual)
    failure_hint: Optional[str] = None # Tool-specific recovery guidance injected on failure

    @property
    def output_docs(self) -> str:
        """Generate human-readable documentation for the tool's outputs."""
        docs = []
        
        # 1. Automatic Schema from Return Type Hint (Pydantic model)
        if self.return_type and inspect.isclass(self.return_type) and issubclass(self.return_type, BaseModel):
            try:
                for name, field in self.return_type.model_fields.items():
                    # Skip standard ToolResult fields
                    if name in ("message", "status", "failure_code", "error_details", "artifacts", "payload"):
                        continue
                    
                    f_type = field.annotation
                    type_name = str(f_type).replace("typing.", "")
                    if hasattr(f_type, "__name__"):
                        type_name = f_type.__name__
                    
                    docs.append(f"payload.{name} ({type_name})")
            except Exception:
                pass

        # 2. Fallback to Manual Schema (if provided in decorator/DB)
        if not docs and self.outputs:
            # Handle artifacts
            for k, v in self.outputs.get("artifacts", {}).items():
                docs.append(f"artifacts.{k} ({v})")
            # Handle payload
            for k, v in self.outputs.get("payload", {}).items():
                docs.append(f"payload.{k} ({v})")

        if docs:
            return "\n\nOUTPUTS:\n- " + "\n- ".join(docs)
        
        return ""

    @property
    def full_description(self) -> str:
        """Combined description including output documentation for the AI Agent."""
        return (self.description or "") + self.output_docs
