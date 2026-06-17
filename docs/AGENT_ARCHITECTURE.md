# GriidAi — Multi-Node Graph Agent Architecture

Design document for the refactor from a single ReAct loop to a sequential graph-based workflow.

---

## Why Graph Over Single Agent

The current monolithic ReAct loop has one system prompt doing planning, coding, validation, and discovery simultaneously. Problems:

- The agent CAN skip validation — it's enforced by prompt, not by architecture
- Planning rules dilute coding rules — a 620-line prompt fighting itself
- Discovery happens mid-thought — `get_dataset_metadata` interrupts reasoning
- Retry logic is prompt-only ("retry up to 4 times") — unreliable

A sequential graph solves all of this at the architecture level, not the prompt level. Graph edges cannot be skipped.

---

## Target Architecture

```
START
  │
  ▼
Planner Node
  │  (structured GISPlan output)
  │
  ▼
interrupt() ──── User amends ──► Planner Node (re-plan)
  │
  │ User confirms
  ▼
Executor Node
  │  (tool calls: run_python, get_dataset_metadata, etc.)
  │
  ▼
Validator Node
  │
  ├── validation_passed=False AND retry_count < 4 ──► Executor Node
  │
  └── validation_passed=True
          │
          ▼
         END
```

**Start with 3 nodes. Add Discovery as a 4th when you feel the pain** (planner being interrupted by tool calls mid-reasoning).

---

## State Schema

```python
from typing import Annotated
from typing_extensions import TypedDict, NotRequired
from langgraph.graph.message import add_messages
from pydantic import BaseModel


class GISPlan(BaseModel):
    title: str
    inputs: list[str]        # verified asset names from workspace
    steps: list[str]         # fully resolved, no TBDs, no "suitable CRS"
    crs: str                 # exact: e.g. "EPSG:32643"
    assumptions: list[str]   # business-level only, user can correct
    edge_cases: list[str]    # user-actionable risks
    output_name: str


class GISAgentState(TypedDict):
    # ── Shared ──────────────────────────────────────────
    messages: Annotated[list, add_messages]
    session_id: str
    user_id: str | None
    files: str | None              # workspace asset table string
    selected_model: str | None
    selected_provider: str | None
    routing_category: str | None

    # ── Planner output ──────────────────────────────────
    plan: NotRequired[GISPlan | None]
    plan_confirmed: NotRequired[bool]

    # ── Executor output ─────────────────────────────────
    artifacts: NotRequired[list[dict] | None]
    retry_count: NotRequired[int]

    # ── Validator output ────────────────────────────────
    validation_passed: NotRequired[bool]
    validation_issues: NotRequired[list[str] | None]

    # ── Control ─────────────────────────────────────────
    task_scheduled: NotRequired[bool]
    is_manual_invocation: NotRequired[bool]
```

**Critical:** `GISPlan` is structured output — a typed Python object in `state["plan"]`. The Executor reads it directly. It is never free text in the message history.

---

## Node Designs

### Node 1 — Planner

**Role:** Reason about the request, produce a fully resolved `GISPlan`.

**System prompt:** Planning-only instructions. No code generation rules. No SDK rules. Contains:
- Discovery rules (CRS checks, schema verification, geometry type checks)
- Decision resolution rules (exact CRS, explicit alignment, no TBDs)
- Plan format specification
- CRS selection rule (UTM for local, EPSG:6933 for large extent)

**Tools available:** `get_dataset_metadata`, `query_dataset` (read-only discovery tools only)

**Structured output:** `GISPlan` via `llm.with_structured_output(GISPlan)`

**Behavior:**
- Runs discovery tool calls first, reasons on clean facts
- Outputs `GISPlan` → stored in `state["plan"]`
- Transitions to `interrupt()`

```python
async def planner_node(state: GISAgentState) -> dict:
    llm = get_planner_llm()  # high-reasoning model
    planner_llm = llm.with_structured_output(GISPlan)
    
    messages = build_planner_messages(state)
    plan: GISPlan = await planner_llm.ainvoke(messages)
    
    plan_text = format_plan_for_user(plan)  # human-readable version for chat
    
    return {
        "plan": plan,
        "plan_confirmed": False,
        "messages": [AIMessage(content=plan_text + "\n\nDo you want to proceed?")],
    }
```

---

### Node 2 — Executor

**Role:** Execute the confirmed plan. Generate and run tool calls.

**System prompt:** Execution-only instructions. Contains:
- SDK rules (storage, duckdb, run_python)
- Code generation rules (raster/vector routing, memory safety, output format)
- Tool call rules
- Retry behavior

**Tools available:** All tools (`run_python`, `get_dataset_metadata`, `query_dataset`, etc.)

**Reads from state:** `state["plan"]` — the typed `GISPlan` object, not conversation history.

**Behavior:**
- Injects `GISPlan` directly into executor prompt as structured context
- Executes tool calls
- On background task scheduled: sets `task_scheduled=True` → graph suspends
- On resume: continues from where it left off

```python
async def executor_node(state: GISAgentState) -> dict:
    plan = state.get("plan")
    # Plan is injected as structured context, not parsed from messages
    messages = build_executor_messages(state, plan=plan)
    
    llm = get_executor_llm()  # best coding model
    response = await llm.ainvoke(messages)
    
    return {
        "messages": [response],
        "artifacts": extract_artifacts(response),
    }
```

---

### Node 3 — Validator

**Role:** Verify the output matches the plan. Gate before reporting.

**System prompt:** Validation rules only. Contains:
- Structural checks (feature count, CRS, geometry type match)
- Data checks (null geometry, invalid geometry sample, value ranges)
- When to pass vs. fail

**Tools available:** `get_dataset_metadata`, `query_dataset` only

**Behavior:**
- Runs `get_dataset_metadata` on each output artifact
- Spot-checks data with `query_dataset`
- Sets `validation_passed` and `validation_issues` in state
- If failed and `retry_count < 4`: routes back to Executor with issues injected
- If failed and `retry_count >= 4`: escalates to user
- If passed: generates final report and routes to END

```python
async def validator_node(state: GISAgentState) -> dict:
    # Validate against state["plan"] — not against message history
    plan = state.get("plan")
    artifacts = state.get("artifacts") or []
    
    issues = await run_validation_checks(plan, artifacts)
    
    if issues:
        return {
            "validation_passed": False,
            "validation_issues": issues,
            "retry_count": state.get("retry_count", 0) + 1,
        }
    
    return {
        "validation_passed": True,
        "validation_issues": None,
        "messages": [AIMessage(content=build_final_report(plan, artifacts))],
    }
```

---

### Node 4 (Future) — Discovery

**Role:** Run all metadata fetching before the Planner reasons. Planner receives clean facts, no tool call interruptions.

**When to add:** When you observe the Planner making tool calls mid-reasoning and producing inconsistent plans.

**Placement:** `START → Discovery → Planner → ...`

**State additions:**
```python
metadata_context: NotRequired[dict | None]  # {asset_id: metadata_dict}
```

---

## Graph Wiring

```python
from langgraph.graph import StateGraph, END
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

def build_gis_graph(checkpointer) -> CompiledStateGraph:
    graph = StateGraph(GISAgentState)

    graph.add_node("planner", planner_node)
    graph.add_node("executor", executor_node)
    graph.add_node("validator", validator_node)

    graph.set_entry_point("planner")

    # Planner → interrupt (user confirm) → Executor
    graph.add_edge("planner", END)  # interrupt suspends here; resume goes to executor

    # Executor → Validator
    graph.add_edge("executor", "validator")

    # Validator → conditional
    graph.add_conditional_edges(
        "validator",
        route_after_validation,
        {
            "retry": "executor",
            "end": END,
        }
    )

    return graph.compile(
        checkpointer=checkpointer,
        interrupt_after=["planner"],  # always pause after plan for user confirm
    )


def route_after_validation(state: GISAgentState) -> str:
    if not state.get("validation_passed") and state.get("retry_count", 0) < 4:
        return "retry"
    return "end"
```

---

## Integration with Existing Execution Pipeline

The existing TaskDispatcher → Worker → Finalize → Resume pipeline does not change. The graph nodes just use the same tools and SDK.

### What stays the same

- `TaskDispatcher.dispatch()` — called from inside tool implementations
- `ToolExecutionMiddleware` logic (enriches args, detects background tools, sets `task_scheduled`)
- `BackgroundJobMiddleware` (jumps to END when `task_scheduled=True`)
- Worker subprocess, runner, progress reporting, SSE pipeline — unchanged
- `task_service.finalize_task()` and `_resume_agent_graph()` — unchanged
- PostgreSQL checkpointer (`AsyncPostgresSaver`) — same

### What changes

| Old | New |
|---|---|
| Single `create_agent()` ReAct loop | `StateGraph` with 3 explicit nodes |
| 620-line monolithic system prompt | 3 focused prompts (~150 lines each) |
| Validation enforced by prompt | Validator node — graph-level enforcement |
| Plan lives in message history | `state["plan"]` — typed `GISPlan` object |
| Retry logic in prompt | Conditional edge `validator → executor` |
| `interrupt_after` not used | `interrupt_after=["planner"]` — hard gate |
| Middleware stack handles everything | Middleware stack handles infra; nodes handle domain logic |

### Resume integration

The existing `_resume_agent_graph()` in `task_service.py` posts a synthetic `HumanMessage` with `is_task_update=True`. This still works — it re-enters the graph. The graph needs to know which node to resume at.

**Approach:** When `task_scheduled=True`, the Executor node exits to END (via `BackgroundJobMiddleware`). On resume, the synthetic HumanMessage is the new input. The graph should resume at the Executor node, not the Planner.

This requires storing resume target in state:

```python
resume_node: NotRequired[str | None]  # "executor" | None
```

Set `resume_node="executor"` before the graph suspends for a background task. On entry with `is_task_update=True`, route to `resume_node` instead of `planner`.

---

## Middleware Stack Changes

Most middleware stays. Changes needed:

| Middleware | Change |
|---|---|
| `QueryRouterMiddleware` | Must be node-aware — don't re-route mid-executor-loop |
| `DynamicSystemPromptMiddleware` | Inject node-specific prompt instead of monolithic analyst prompt |
| `SmallTalkMiddleware` | Move to graph entry conditional — short-circuit before any node |
| `BackgroundJobMiddleware` | No change — still works at model-call level |
| `ToolExecutionMiddleware` | No change |
| `SingleToolCallGuardMiddleware` | Keep for Executor node; Planner should never parallel call anyway |

---

## Node-to-Model Mapping

| Node | Recommended Model | Why |
|---|---|---|
| Planner | High-reasoning (Claude Opus, GPT-4o) | Deep GIS reasoning, CRS selection, edge case detection |
| Executor | Best coding (Claude Sonnet, GPT-4.1) | Code generation quality, SDK rules adherence |
| Validator | Fast (Claude Haiku, GPT-4o-mini) | Structured checks, no creative reasoning needed |

This replaces the current `QueryRouterMiddleware` model-selection for these phases — the node itself picks the model.

---

## Implementation Order

### Phase 1 (Day 1) — State + Planner
1. Define `GISAgentState` and `GISPlan` in `app/core/agents/state.py`
2. Extract planner system prompt from `analyst.py` (planning + discovery sections only)
3. Implement `planner_node` with `llm.with_structured_output(GISPlan)`
4. Wire graph with `interrupt_after=["planner"]`
5. Verify plan → interrupt → user confirm → resume flow in dev

### Phase 2 (Day 2) — Executor
1. Extract executor system prompt (code generation + SDK rules only)
2. Implement `executor_node` — reads `state["plan"]`, runs tool calls
3. Wire background task suspend/resume with `task_scheduled` flag
4. Test end-to-end: plan → confirm → execute → background task → resume

### Phase 3 (Day 3) — Validator + Smoke Testing
1. Extract validator prompt (validation rules only)
2. Implement `validator_node` with conditional retry edge
3. Test retry cycle: failed validation → executor retry → validator pass
4. Smoke test full pipeline on real GIS tasks (buffer, overlay, raster classification)

### Phase 4 (Later) — Discovery Node
Split discovery out of Planner when you observe the Planner making interleaved tool calls and reasoning inconsistently.
