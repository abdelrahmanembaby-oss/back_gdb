# __init__.py
from .analyst import analyst_system_prompt
from .session_name import session_name_system_prompt

prompts = [analyst_system_prompt, session_name_system_prompt]

__all__ = ["analyst_system_prompt", "session_name_system_prompt", "prompts"]
