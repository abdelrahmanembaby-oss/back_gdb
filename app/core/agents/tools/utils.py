from typing import Any, Dict, get_type_hints, get_origin, get_args

def _is_asset_id_type(arg_type: Any) -> bool:
    """Return True if the type (or any nested type) is annotated as AssetID."""
    if hasattr(arg_type, "__metadata__") and "AssetID" in getattr(arg_type, "__metadata__", ()):
        return True

    origin = get_origin(arg_type)
    if origin is None:
        return False

    # Handle containers and Optional/Union
    return any(_is_asset_id_type(t) for t in get_args(arg_type))


def inspect_tool_signature(func: Any) -> Dict[str, Any]:
    """Consolidated utility to perform Python reflection on a tool function.
    
    Extracts:
    1. auto_size_args: List of parameter names typed as AssetID.
    2. return_type: The actual Python class hint for the return value.
    """
    auto_size_args = []
    return_type = None
    
    try:
        hints = get_type_hints(func, include_extras=True)
        return_type = hints.get("return")
        
        for arg_name, arg_type in hints.items():
            if arg_name == "return":
                continue
            
            # Detect AssetID marker (Annotated[str, "AssetID"]) including list/optional containers
            if _is_asset_id_type(arg_type):
                auto_size_args.append(arg_name)
    except Exception:
        # Graceful fallback if type hints cannot be resolved (e.g. dynamic code issues)
        pass
        
    return {
        "auto_size_args": auto_size_args,
        "return_type": return_type
    }
