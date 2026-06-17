from pydantic import BaseModel, ConfigDict
from datetime import datetime
from uuid import UUID
from pydantic import Field
from typing import Optional, Dict, Any
from app.models.tool import ToolType, ToolStatus
from app.schemas.general import PaginatedResponse


class PythonCodeRequest(BaseModel):
    code: str = Field(..., description="The Python code")
    description: Optional[str] = Field(None, description="Optional description")
    toolcall_id: Optional[str] = Field(default=None, description="Identifier of the toolcall this code belongs to")
    type: str = Field(..., description="Type of code, either 'tool' or 'workflow'")

    model_config = ConfigDict(from_attributes=True)


class PythonCodeResponse(BaseModel):
    id: UUID = Field(..., description="Unique ID of the code")
    code: str = Field(..., description="The Python code")
    description: Optional[str] = Field(None, description="Optional description")
    type: str = Field(..., description="Type of code, either 'tool' or 'workflow'")
    created_at: Optional[datetime] = Field(None, description="Creation timestamp")
    updated_at: Optional[datetime] = Field(None, description="Update timestamp")

    model_config = ConfigDict(from_attributes=True)


class ToolCreateRequest(BaseModel):
    name: str = Field(..., description="The name of the tool")
    display_name: str = Field(..., description="Human-friendly display name")
    type: str = Field(default=ToolType.TOOL.value, description="Type of this tool, either 'tool' or 'workflow'")
    description: str = Field(default="", description="LLM-readable description")
    code: Optional[str] = Field(default=None, description="Full Python source code")
    function_name: Optional[str] = Field(default="main", description="Entry point function name")
    is_background: bool = Field(default=False, description="Whether the tool runs as a background task")
    is_active: bool = Field(default=True, description="Whether the tool is enabled")
    visibility: str = Field(default="user", description="user | system")
    status: str = Field(default=ToolStatus.APPROVED.value, description="Approval status")

    model_config = ConfigDict(from_attributes=True)


class ToolUpdateRequest(BaseModel):
    name: Optional[str] = Field(None, description="The name of the tool")
    display_name: Optional[str] = Field(None, description="Human-friendly display name")
    type: Optional[str] = Field(None, description="Type of this tool, either 'tool' or 'workflow'")
    description: Optional[str] = Field(None, description="LLM-readable description")
    code: Optional[str] = Field(None, description="Full Python source code")
    function_name: Optional[str] = Field(None, description="Entry point function name")
    is_background: Optional[bool] = Field(None, description="Whether the tool runs as a background task")
    is_active: Optional[bool] = Field(None, description="Whether the tool is enabled")
    visibility: Optional[str] = Field(None, description="user | system")
    status: Optional[str] = Field(None, description="Approval status")

    model_config = ConfigDict(from_attributes=True)


class ToolResponse(BaseModel):
    id: UUID = Field(..., description="Unique ID of the tool")
    name: str = Field(..., description="The name of the tool")
    display_name: str = Field(..., description="Human-friendly display name")
    type: str = Field(..., description="Type of this tool, either 'tool' or 'workflow'")
    description: str = Field(default="", description="LLM-readable description")
    code: Optional[str] = Field(None, description="Full Python source code")
    function_name: Optional[str] = Field(default="main", description="Entry point function name")
    is_background: bool = Field(default=False, description="Whether the tool runs as a background task")
    is_active: bool = Field(default=True, description="Whether the tool is enabled")
    visibility: str = Field(default="user", description="user | system")
    source: str = Field(default="database", description="codebase | database")
    status: str = Field(default=ToolStatus.APPROVED.value, description="Approval status")
    created_at: Optional[datetime] = Field(None, description="Creation timestamp")
    updated_at: Optional[datetime] = Field(None, description="Update timestamp")

    model_config = ConfigDict(from_attributes=True)


class ToolGenerationRequest(BaseModel):
    user_prompt: str = Field(..., description="User's prompt for tool generation", min_length=1)
    thread_id: Optional[str] = Field(
        default=None, description="Thread ID for conversation memory (managed by LangChain)"
    )
    temperature: float = Field(default=0.3, ge=0.0, le=1.0, description="LLM temperature (0.0-1.0, default 0.3)")

    model_config = ConfigDict(from_attributes=True)


class ToolGenerationResult(BaseModel):
    name: str = Field(..., description="Internal tool name (snake_case)")
    display_name: str = Field(..., description="Human-friendly display name")
    description: str = Field(..., description="Tool description")
    type: str = Field(default=ToolType.TOOL.value, description="Tool type (tool/workflow)")
    is_background: bool = Field(default=False, description="Run in background?")
    code: Optional[str] = Field(None, description="The Python code")
    function_name: str = Field(default="main", description="Entry point function")
    visibility: str = Field(default="user", description="system | user")
    message: Optional[str] = Field(None, description="Message to the user (if code not generated or for explanation)")
    is_active: bool = Field(default=True)


class ToolGenerationResponse(BaseModel):
    result: ToolGenerationResult = Field(..., description="Structured tool generation result")
    thread_id: str = Field(..., description="Thread ID for conversation tracking")

    model_config = ConfigDict(from_attributes=True)


class LLMModelResponse(BaseModel):
    value: str = Field(..., description="Provider-prefixed model identifier (e.g., openai:gpt-4.1)")
    display: str = Field(..., description="Human-friendly model name")
    isLocal: Optional[bool] = Field(default=None, description="True if model is local")
    disabled: bool = Field(default=False, description="True if model is disabled in UI")
    internalOnly: bool = Field(default=False, description="True if model is hidden from main agent")
    isDefault: bool = Field(default=False, description="True if this is the admin-configured default model")

    model_config = ConfigDict(from_attributes=True)



class LLMUsageRangeReportRequest(BaseModel):
    start_date: datetime = Field(..., description="Range start (inclusive, UTC)")
    end_date: datetime = Field(..., description="Range end (exclusive, UTC)")
    user_id: Optional[UUID] = Field(None, description="Optional single user ID filter (deprecated, use users)")
    users: Optional[list[UUID]] = Field(None, description="Optional list of user IDs to filter")
    models: Optional[list[str]] = Field(None, description="Optional list of model names to filter")
    providers: Optional[list[str]] = Field(None, description="Optional list of providers to filter (e.g. openai, google)")
    prompt_page: int = Field(default=1, ge=1, description="Prompt pagination page (1-based)")
    include_prompts: bool = Field(default=True, description="Include prompt-level rows")
    top_level_only: bool = Field(default=True, description="Only include top-level prompt observations")

    model_config = ConfigDict(from_attributes=True)

class LLMUsagePromptItem(BaseModel):
    observation_id: Optional[str] = Field(None, description="Langfuse observation ID")
    started_at: Optional[datetime] = Field(None, description="Observation start time")
    session_id: Optional[str] = Field(None, description="Session ID")
    input_tokens: int = Field(..., description="Input tokens")
    output_tokens: int = Field(..., description="Output tokens")
    cached_tokens: int = Field(..., description="cached tokens")
    total_tokens: int = Field(..., description="Total tokens")
    cost_usd: float = Field(..., description="Cost in USD")
    prompt: Optional[str] = Field(None, description="Prompt content (possibly truncated)")
    prompt_truncated: bool = Field(default=False, description="True if prompt content was truncated")

    model_config = ConfigDict(from_attributes=True)
class LLMUsageDaySummary(BaseModel):
    total_cost_usd: float = Field(..., description="Total cost in USD for the day")
    input_tokens: int = Field(..., description="Total input tokens for the day")
    output_tokens: int = Field(..., description="Total output tokens for the day")
    cached_tokens: int = Field(..., description="Total cached tokens for the day")
    total_tokens: int = Field(..., description="Total tokens for the day")
    by_model: dict[str, float] = Field(default_factory=dict, description="Cost breakdown by model for the day")

    model_config = ConfigDict(from_attributes=True)

class LLMUsageModelSummary(BaseModel):
    total_cost_usd: float
    input_tokens: int
    cached_tokens: int
    output_tokens: int
    total_tokens: int
    prompts: list[LLMUsagePromptItem] = []

class LLMUsageSessionSummary(BaseModel):
    session_start_date: Optional[datetime] = None
    total_cost_usd: float = Field(..., description="Total cost in USD for the session")
    input_tokens: int = Field(..., description="Total input tokens for the session")
    output_tokens: int = Field(..., description="Total output tokens for the session")
    cached_tokens: int = Field(..., description="Total cached tokens for the session")
    total_tokens: int = Field(..., description="Total tokens for the session")
    prompt_count: int = Field(..., description="Number of prompt observations in the session")
    by_model: dict[str, LLMUsageModelSummary] = Field(default_factory=dict)
    model_config = ConfigDict(from_attributes=True)


class LLMUsageRangeReportItem(BaseModel):
    user_id: Optional[UUID] = Field(None, description="User ID")
    user_email: Optional[str] = None
    user_name: Optional[str] = None
    input_tokens: int = Field(..., description="Total input tokens")
    output_tokens: int = Field(..., description="Total output tokens")
    cached_tokens: int = Field(..., description="Total cached tokens")
    total_tokens: int = Field(..., description="Total tokens")
    total_cost_usd: float = Field(..., description="Total cost in USD")
    by_model: dict[str, float] = Field(..., description="Cost breakdown by model")
    by_tool: dict[str, int] = Field(default_factory=dict, description="Usage count by tool")
    by_day: dict[str, LLMUsageDaySummary] = Field(default_factory=dict, description="Daily usage breakdown")
    by_session: dict[str, LLMUsageSessionSummary] = Field(default_factory=dict, description="Session usage breakdown")
    prompts: list[LLMUsagePromptItem] = Field(default_factory=list, description="Prompt-level usage entries")
    prompt_total: int = Field(default=0, description="Total prompt count in range")
    prompt_page: int = Field(default=1, description="Prompt pagination page")
    model_config = ConfigDict(from_attributes=True)


class LLMUsageRangeReportResponse(BaseModel):
    items: list[LLMUsageRangeReportItem]
    start_date: datetime
    end_date: datetime


class LLMUsageSessionListRequest(BaseModel):
    start_date: datetime = Field(..., description="Range start (inclusive, UTC)")
    end_date: datetime = Field(..., description="Range end (exclusive, UTC)")
    user_id: UUID = Field(..., description="User ID")
    page: int = Field(default=1, ge=1, description="Session pagination page (1-based)")
    page_size: int = Field(default=25, ge=1, le=200, description="Session pagination size")

    model_config = ConfigDict(from_attributes=True)


class LLMUsageSessionListItem(BaseModel):
    session_id: UUID = Field(..., description="Session ID")
    session_name: Optional[str] = Field(default=None, description="Session name from DB if available")
    session_exists: bool = Field(default=False, description="True if session exists in DB")
    prompt_count: int = Field(default=0, description="Number of prompt observations")
    total_cost_usd: float = Field(..., description="Total cost in USD (full trace)")
    input_tokens: int = Field(..., description="Total input tokens")
    output_tokens: int = Field(..., description="Total output tokens")
    cached_tokens: int = Field(..., description="Total cached tokens")
    total_tokens: int = Field(..., description="Total tokens")
    last_activity_at: Optional[datetime] = Field(None, description="Last activity timestamp")
    by_model: dict[str, dict] = Field(default_factory=dict)   
    prompts: list[LLMUsagePromptItem] = Field(default_factory=list) 
    model_config = ConfigDict(from_attributes=True)


class LLMUsageSessionListResponse(BaseModel):
    items: list[LLMUsageSessionListItem]
    total: int
    page: int
    page_size: int
    start_date: datetime
    end_date: datetime


class LLMUsageSessionPromptsRequest(BaseModel):
    start_date: datetime = Field(..., description="Range start (inclusive, UTC)")
    end_date: datetime = Field(..., description="Range end (exclusive, UTC)")
    user_id: UUID = Field(..., description="User ID")
    session_id: UUID = Field(..., description="Session ID")
    page: int = Field(default=1, ge=1, description="Prompt pagination page (1-based)")
    page_size: int = Field(default=10, ge=1, le=200, description="Prompt pagination size")

    model_config = ConfigDict(from_attributes=True)


class LLMUsageSessionPromptItem(BaseModel):
    prompt: str = Field(..., description="User prompt text (top-level)")
    prompt_truncated: bool = Field(default=False, description="True if prompt content was truncated")
    prompt_created_at: Optional[datetime] = Field(None, description="Prompt creation timestamp")
    total_cost_usd: float = Field(..., description="Total cost in USD (full trace)")
    input_tokens: int = Field(..., description="Total input tokens")
    output_tokens: int = Field(..., description="Total output tokens")
    cached_tokens: int = Field(..., description="Total cached tokens")
    total_tokens: int = Field(..., description="Total tokens")
    by_model: dict[str, float] = Field(default_factory=dict, description="Cost breakdown by model")

    model_config = ConfigDict(from_attributes=True)


class LLMUsageSessionPromptsResponse(BaseModel):
    items: list[LLMUsageSessionPromptItem]
    total: int
    page: int
    page_size: int
    session_id: UUID
    start_date: datetime
    end_date: datetime


class FormatCodeRequest(BaseModel):
    code: str = Field(..., description="Python code to format")

    model_config = ConfigDict(from_attributes=True)


class FormatCodeResponse(BaseModel):
    formatted_code: str = Field(..., description="Formatted Python code")

    model_config = ConfigDict(from_attributes=True)


class JobCreateRequest(BaseModel):
    name: str = Field(..., description="Logical name of the job template")
    executor: str = Field(..., description="Execution backend (cloud_run, celery, etc.)")
    identifier: str = Field(..., description="Provider-specific handle (GCP Job name or Queue name)")
    cpu: float = Field(default=1.0, description="vCPU allocation")
    memory_mib: int = Field(default=2048, description="Memory allocation in MiB")
    cpu_price_per_sec: float = Field(default=0.00002400)
    memory_price_per_sec: float = Field(default=0.00000250)
    ssd_price_per_gb_sec: float = Field(default=0.0000000304)
    base_fee: float = Field(default=0.0)
    ssd_count: int = Field(default=0)
    config: dict = Field(default_factory=dict)
    is_active: bool = Field(default=True)

    model_config = ConfigDict(from_attributes=True)


class JobUpdateRequest(BaseModel):
    name: Optional[str] = None
    executor: Optional[str] = None
    identifier: Optional[str] = None
    cpu: Optional[float] = None
    memory_mib: Optional[int] = None
    cpu_price_per_sec: Optional[float] = None
    memory_price_per_sec: Optional[float] = None
    ssd_price_per_gb_sec: Optional[float] = None
    base_fee: Optional[float] = None
    ssd_count: Optional[int] = None
    config: Optional[dict] = None
    is_active: Optional[bool] = None

    model_config = ConfigDict(from_attributes=True)


class JobResponse(BaseModel):
    id: int
    name: str
    executor: str
    identifier: str
    cpu: float
    memory_mib: int
    cpu_price_per_sec: float
    memory_price_per_sec: float
    ssd_price_per_gb_sec: float
    base_fee: float
    ssd_count: int
    config: Optional[dict] = None
    is_active: bool
    task_count: Optional[int] = 0
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class JobPerformanceReportRequest(BaseModel):
    start_date: datetime
    end_date: datetime
    job_id: Optional[int] = None
    status: Optional[str] = None
    search: Optional[str] = None
    parent_id: Optional[UUID] = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=100)
    cursor: Optional[UUID] = None


class ReportUser(BaseModel):
    id: UUID
    full_name: str
    email: str


class JobPerformanceTaskInput(BaseModel):
    name: str
    args: Dict[str, Any]


class JobPerformanceReportItem(BaseModel):
    task_id: UUID
    parent_id: Optional[UUID] = None
    session_id: Optional[str] = None
    external_id: str
    job_identifier: Optional[str] = None
    executor: str
    tool_name: str
    intent: Optional[str] = None
    tool_description: Optional[str] = None
    status: str
    failure_code: Optional[str] = None
    duration_seconds: float

    # User Context
    user: Optional[ReportUser] = None

    # Hierarchical Metadata
    child_count: int = 0
    total_tree_cost: float = 0.0

    # Escalation tracking
    escalated_from_id: Optional[UUID] = None
    retry_count: int = 0
    trace_id: Optional[str] = None

    # Allocation
    tier_name: str
    allocated_cpu: float
    allocated_mem_mib: float

    # Efficiency (%)
    cpu_efficiency: Optional[float] = None
    mem_efficiency: Optional[float] = None

    # Performance Metrics
    performance_metrics: Optional[Dict[str, Any]] = Field(default=None, description="CPU/RAM utilization stats")
    io_metrics: Optional[Dict[str, Any]] = Field(default=None, description="Input/output manifest and byte counts")

    # Task input arguments
    task_input: Optional[JobPerformanceTaskInput] = Field(default=None, description="Task input arguments")

    task_message: Optional[str] = Field(default=None, description="Final task message shown to the agent/user")
    task_result: Optional[Dict[str, Any]] = Field(default=None, description="Raw final task result payload")
    estimated_cost: Optional[float] = None
    error_message: Optional[str] = None
    error_details: Optional[Dict[str, Any]] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class JobPerformanceSummary(BaseModel):
    total_executions: int
    avg_cpu_efficiency: Optional[float] = None
    avg_ram_efficiency: Optional[float] = None
    success_rate: Optional[float] = None


class PaginatedJobPerformanceResponse(BaseModel):
    items: list[JobPerformanceReportItem]
    total: int
    page: int
    page_size: int
    pages: Optional[int] = None
    next_cursor: Optional[UUID] = None
    summary: Optional[JobPerformanceSummary] = None


# ------------------------------------------------------------------
# Dependency Registry Schemas
# ------------------------------------------------------------------

class PackageReportRequest(BaseModel):
    packages: list[str]
    version_hints: Optional[dict[str, str]] = None
    purpose: Optional[str] = None
    prompt_excerpt: Optional[str] = None
    action: str = "already_present"
    session_id: Optional[UUID] = None
    user_id: Optional[UUID] = None


class PackagePolicyCheckRequest(BaseModel):
    packages: list[str]


class DependencyPolicyItem(BaseModel):
    name: str
    status: Optional[str] = None
    rejection_reason: Optional[str] = None
    exists: bool = False


class PackagePolicyCheckResponse(BaseModel):
    items: list[DependencyPolicyItem]


class DependencyResponse(BaseModel):
    id: int
    name: str
    category: str
    status: str
    license: Optional[str] = None
    citation: Optional[str] = None
    rejection_reason: Optional[str] = None
    usage_count: int
    first_seen_at: datetime
    last_reported_at: datetime
    version_hint: Optional[str] = None
    links: Optional[Dict[str, Any]] = None

    model_config = ConfigDict(from_attributes=True)


class DependencyUsageLogResponse(BaseModel):
    id: int
    dependency_id: int
    dependency_name_snapshot: str
    action: str
    purpose: Optional[str] = None
    prompt_excerpt: Optional[str] = None
    version_hint: Optional[str] = None
    blocked_reason: Optional[str] = None
    user_id: Optional[UUID] = None
    session_id: Optional[UUID] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class DependencyUpdateRequest(BaseModel):
    status: Optional[str] = None
    category: Optional[str] = None
    license: Optional[str] = None
    citation: Optional[str] = None
    rejection_reason: Optional[str] = None
    links: Optional[Dict[str, Any]] = None


class DependencyCreateRequest(BaseModel):
    name: str
    category: str
    status: str = "pending"
    license: Optional[str] = None
    citation: Optional[str] = None
    rejection_reason: Optional[str] = None
    version_hint: Optional[str] = None
    links: Optional[Dict[str, Any]] = None


class PaginatedDependencyResponse(PaginatedResponse[DependencyResponse]):
    pass


class PaginatedDependencyUsageLogResponse(PaginatedResponse[DependencyUsageLogResponse]):
    pass


class SystemConfigResponse(BaseModel):
    key: str
    value: Any
    category: str
    description: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class JobDefaultsResponse(BaseModel):
    cpu_rate: float
    mem_rate: float
    ssd_rate: float
    base_fee: float
    default_memory_mib: int
    default_cpu: float
