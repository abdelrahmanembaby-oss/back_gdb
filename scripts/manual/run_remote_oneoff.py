import argparse
import asyncio
import json
from pathlib import Path
import sys

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.execution.remote_debug import DEFAULT_LOCATION, DEFAULT_TIER, dispatch_inline_debug


load_dotenv()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Dispatch a one-off Python function to the remote Cloud Run runner without redeploying."
    )
    parser.add_argument(
        "--file",
        required=True,
        help="Local Python file to inline and send to the remote runner.",
    )
    parser.add_argument(
        "--function",
        required=True,
        help="Function name inside the file to invoke remotely.",
    )
    parser.add_argument(
        "--args",
        default="{}",
        help="JSON object of function arguments, e.g. '{\"asset_id\":\"...\"}'.",
    )
    parser.add_argument(
        "--tier",
        default=DEFAULT_TIER,
        help=f"Runner tier to use (default: {DEFAULT_TIER})",
    )
    parser.add_argument(
        "--location",
        default=DEFAULT_LOCATION,
        help=f"Cloud Run location to use (default: {DEFAULT_LOCATION})",
    )
    parser.add_argument(
        "--tool-name",
        default=None,
        help="Optional tool_name shown in remote task logs. Defaults to the function name.",
    )
    parser.add_argument(
        "--tool-display-name",
        default=None,
        help="Optional human-readable display name. Defaults to the function name.",
    )
    parser.add_argument(
        "--workspace-prefix",
        default="remote-oneoff",
        help="Workspace prefix for the remote run.",
    )
    return parser.parse_args()


def load_code(path: str) -> str:
    file_path = Path(path).resolve()
    if not file_path.exists():
        raise FileNotFoundError(f"File not found: {file_path}")
    return file_path.read_text(encoding="utf-8")


def parse_json_args(raw: str) -> dict:
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"--args must be valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("--args must decode to a JSON object.")
    return parsed


async def run_remote(args: argparse.Namespace) -> str:
    code = load_code(args.file)
    fn_args = parse_json_args(args.args)

    execution_name = await dispatch_inline_debug(
        function_name=args.function,
        code=code,
        args=fn_args,
        tier=args.tier,
        location=args.location,
        tool_name=args.tool_name or args.function,
        tool_display_name=args.tool_display_name or args.function,
        workspace_prefix=args.workspace_prefix,
    )

    print(f"Dispatched one-off remote execution: {execution_name}")
    print("Check Cloud Run job logs for progress, ToolResult, and final status.")
    return execution_name


def main() -> None:
    args = parse_args()
    asyncio.run(run_remote(args))


if __name__ == "__main__":
    main()
