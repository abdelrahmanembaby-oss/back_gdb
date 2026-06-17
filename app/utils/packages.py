import ast
import importlib.util
import sys
import sysconfig
import logging
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from app.core.execution.diagnostics import (
    SubprocessExecutionError,
    first_nonempty_line,
    run_checked_subprocess,
)
from app.sdk.governance import check_package_policies, report_package_usage

logger = logging.getLogger(__name__)
RUNTIME_CONSTRAINTS_PATH = Path(__file__).resolve().parents[2] / "constraints-runtime.txt"

# Common mappings for libraries where the import name differs from the PyPI package name.
# Headless versions are preferred for server-side environments.
IMPORT_TO_PACKAGE_MAPPING = {
    "cv2": "opencv-python-headless",
    "sklearn": "scikit-learn",
    "PIL": "Pillow",
    "skimage": "scikit-image",
    "yaml": "PyYAML",
    "attr": "attrs",
    "fitz": "pymupdf",
    "psycopg2": "psycopg2-binary",
    "psycopg_pool": "psycopg-pool",
    "bs4": "beautifulsoup4",
    "dateutil": "python-dateutil",
    "dotenv": "python-dotenv",
    "jose": "python-jose[cryptography]",
    "osgeo": "GDAL",
    "pystac_client": "pystac-client",
}

NAMESPACE_PACKAGE_MAPPING = {
    "osgeo.gdal": "GDAL",
    "osgeo.ogr": "GDAL",
    "osgeo.osr": "GDAL",
    "PIL.Image": "Pillow",
    "PIL.ImageOps": "Pillow",
    "PIL.ImageEnhance": "Pillow",
    "dateutil.parser": "python-dateutil",
    "dateutil.relativedelta": "python-dateutil",
    "sklearn.model_selection": "scikit-learn",
    "sklearn.cluster": "scikit-learn",
    "sklearn.ensemble": "scikit-learn",
    "skimage.exposure": "scikit-image",
    "skimage.filters": "scikit-image",
    "skimage.measure": "scikit-image",
    "skimage.morphology": "scikit-image",
    "dotenv.main": "python-dotenv",
    "odc.stac": "odc-stac",
}


@dataclass(frozen=True)
class ImportTarget:
    """Structured import target extracted from generated code."""

    import_name: str
    install_check_name: str
    root_name: str


@dataclass(frozen=True)
class ResolvedPackage:
    """Resolved PyPI installation candidates for an import target."""

    target: ImportTarget
    candidates: tuple[str, ...]

    @property
    def primary(self) -> str:
        return self.candidates[0]


def is_externally_managed_python() -> bool:
    """Return True when the active interpreter is protected by PEP 668."""
    try:
        stdlib = sysconfig.get_path("stdlib")
        if not stdlib:
            return False
        return (Path(stdlib) / "EXTERNALLY-MANAGED").exists()
    except Exception:
        return False


def extract_imports(code: str) -> list[ImportTarget]:
    """Extract structured import targets from Python code."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []

    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(
                    ImportTarget(
                        import_name=alias.name,
                        install_check_name=alias.name,
                        root_name=alias.name.split(".")[0],
                    )
                )
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            module = node.module
            root_name = module.split(".")[0]
            for alias in node.names:
                if alias.name == "*":
                    imports.add(ImportTarget(import_name=module, install_check_name=module, root_name=root_name))
                    continue

                full_name = f"{module}.{alias.name}"
                install_check_name = full_name if _resolve_namespace_package(full_name) else module
                imports.add(
                    ImportTarget(
                        import_name=full_name,
                        install_check_name=install_check_name,
                        root_name=root_name,
                    )
                )

    return sorted(imports, key=lambda item: (item.import_name, item.install_check_name, item.root_name))


def is_installed(package: str) -> bool:
    """Check whether a Python package/module is already installed."""
    if hasattr(sys, "stdlib_module_names") and package in sys.stdlib_module_names:
        return True

    if package in sys.modules:
        return True

    try:
        return importlib.util.find_spec(package) is not None
    except (ImportError, ValueError):
        return False


def report_new_packages(
    packages: list[str],
    *,
    action: str,
    purpose: Optional[str] = None,
    prompt_excerpt: Optional[str] = None,
    session_id: Optional[str] = None,
    user_id: Optional[str] = None,
    version_hints: Optional[dict[str, str]] = None,
) -> None:
    """Fire internal webhook to register newly installed package events."""
    report_package_usage(
        packages,
        action=action,
        purpose=purpose,
        prompt_excerpt=prompt_excerpt,
        session_id=session_id,
        user_id=user_id,
        version_hints=version_hints,
    )


def _dotted_prefixes(name: str) -> list[str]:
    parts = name.split(".")
    return [".".join(parts[:idx]) for idx in range(len(parts), 0, -1)]


def _resolve_namespace_package(import_name: str) -> Optional[str]:
    for candidate in _dotted_prefixes(import_name):
        resolved = NAMESPACE_PACKAGE_MAPPING.get(candidate)
        if resolved:
            return resolved
    return None


def resolve_package_candidates(target: ImportTarget) -> ResolvedPackage:
    """Resolve candidate PyPI package names for an import target."""
    candidates: list[str] = []

    namespace_package = _resolve_namespace_package(target.import_name)
    if namespace_package:
        candidates.append(namespace_package)

    root_mapping = IMPORT_TO_PACKAGE_MAPPING.get(target.root_name)
    if root_mapping and root_mapping not in candidates:
        candidates.append(root_mapping)

    raw_name = target.import_name if "." not in target.import_name else target.root_name
    if raw_name not in candidates:
        candidates.append(raw_name)

    return ResolvedPackage(target=target, candidates=tuple(candidates))


def _build_install_command(
    *,
    packages: list[str],
    constraint_args: list[str],
    break_system_packages: bool,
    uv_path: Optional[str],
) -> list[str]:
    if uv_path:
        cmd = [uv_path, "pip", "install"]
        cmd.extend(["--python", sys.executable])
    else:
        cmd = [sys.executable, "-m", "pip", "install"]

    if break_system_packages:
        cmd.append("--break-system-packages")

    cmd.extend([*constraint_args, "--quiet", *packages])
    return cmd


def _combined_error_text(error: SubprocessExecutionError) -> str:
    return "\n".join(chunk for chunk in [error.stderr, error.stdout] if chunk)


def _looks_like_constraint_conflict(error: SubprocessExecutionError) -> bool:
    text = _combined_error_text(error).lower()
    markers = (
        "resolutionimpossible",
        "conflicting dependencies",
        "the conflict is caused by:",
        "no solution found when resolving dependencies",
        "are incompatible",
    )
    return any(marker in text for marker in markers)


def _looks_like_missing_package(error: SubprocessExecutionError) -> bool:
    text = _combined_error_text(error).lower()
    markers = (
        "no matching distribution found for",
        "could not find a version that satisfies the requirement",
        "package not found",
        "not found in the package registry",
    )
    return any(marker in text for marker in markers)


def _check_policy_allowed(package_name: str) -> bool:
    policy = check_package_policies([package_name]).get(package_name)
    if policy and policy.get("status") == "rejected":
        logger.warning(f"[AutoInstall] Blocked rejected package fallback: {package_name}")
        return False
    return True


def _raise_constraint_error(packages: list[str], error: SubprocessExecutionError) -> None:
    detail = first_nonempty_line(error.stderr) or first_nonempty_line(error.stdout)
    message = (
        f"Auto-install blocked for package(s): {', '.join(packages)}. "
        "The requested install would violate protected runtime dependency constraints."
    )
    if detail:
        message = f"{message} {detail}"
    raise RuntimeError(message) from error


def _install_resolved_package(
    resolved: ResolvedPackage,
    *,
    uv_path: Optional[str],
    constraint_args: list[str],
    break_system_packages: bool,
) -> Optional[str]:
    package_name = resolved.primary
    cmd = _build_install_command(
        packages=[package_name],
        constraint_args=constraint_args,
        break_system_packages=break_system_packages,
        uv_path=uv_path,
    )
    try:
        run_checked_subprocess(cmd, phase="package_install")
        return package_name
    except SubprocessExecutionError as error:
        if constraint_args and _looks_like_constraint_conflict(error):
            _raise_constraint_error([package_name], error)

        if "_" not in package_name or not _looks_like_missing_package(error):
            raise

        fallback_name = package_name.replace("_", "-")
        if fallback_name == package_name:
            raise

        if not _check_policy_allowed(fallback_name):
            return None

        logger.info(f"[AutoInstall] Retrying {package_name} as {fallback_name}")
        fallback_cmd = _build_install_command(
            packages=[fallback_name],
            constraint_args=constraint_args,
            break_system_packages=break_system_packages,
            uv_path=uv_path,
        )
        run_checked_subprocess(fallback_cmd, phase="package_install")
        return fallback_name


def install_missing_packages(
    packages: list[ImportTarget],
    *,
    purpose: Optional[str] = None,
    prompt_excerpt: Optional[str] = None,
    session_id: Optional[str] = None,
    user_id: Optional[str] = None,
) -> None:
    """Attempt to install missing packages.

    Current intended behavior:
    - only missing packages are considered
    - module names are mapped to PyPI package names (e.g., cv2 -> opencv-python-headless)
    - rejected packages are skipped silently from governance logging
    - only successful installs are reported to backend
    """
    missing = [target for target in packages if not is_installed(target.install_check_name)]
    if not missing:
        return

    resolved_targets = [resolve_package_candidates(target) for target in missing]
    for resolved in resolved_targets:
        logger.info(f"[AutoInstall] Resolved {resolved.target.import_name} -> {resolved.primary}")

    pypi_names = sorted({resolved.primary for resolved in resolved_targets})
    policies = check_package_policies(pypi_names)

    blocked_pypi = []
    allowed_pypi = []
    for pypi_name in pypi_names:
        policy = policies.get(pypi_name)
        if policy and policy.get("status") == "rejected":
            blocked_pypi.append(pypi_name)
        else:
            allowed_pypi.append(pypi_name)

    if blocked_pypi:
        logger.warning(f"[AutoInstall] Blocked rejected packages: {', '.join(blocked_pypi)}")

    if not allowed_pypi:
        logger.info("[AutoInstall] No installable packages remain after policy filtering.")
        return

    logger.info(f"[AutoInstall] Installing missing packages: {', '.join(allowed_pypi)}")

    from app.sdk import runtime as sdk_runtime

    sdk_runtime.context.report_progress("Setting up environment...", percent=None)

    try:
        uv_path = shutil.which("uv")
        break_system_packages = is_externally_managed_python()
        constraint_args: list[str] = []
        if RUNTIME_CONSTRAINTS_PATH.exists():
            constraint_args = ["-c", str(RUNTIME_CONSTRAINTS_PATH)]
            logger.info(f"[AutoInstall] Applying runtime constraints from {RUNTIME_CONSTRAINTS_PATH}")
        if uv_path:
            logger.info("[AutoInstall] Using 'uv' for installation")
        else:
            logger.info("[AutoInstall] Using 'pip' for installation")

        successful_installs: list[str] = []
        for pypi_name in allowed_pypi:
            resolved = next(item for item in resolved_targets if item.primary == pypi_name)
            installed_name = _install_resolved_package(
                resolved,
                uv_path=uv_path,
                constraint_args=constraint_args,
                break_system_packages=break_system_packages,
            )
            if installed_name:
                successful_installs.append(installed_name)

        logger.info("[AutoInstall] Installation completed successfully.")

        try:
            report_new_packages(
                successful_installs,
                action="install_success",
                purpose=purpose,
                prompt_excerpt=prompt_excerpt,
                session_id=session_id,
                user_id=user_id,
            )
        except Exception as e:
            logger.warning(f"[AutoInstall] Failed to report installed packages: {e}")

    except Exception as e:
        if isinstance(e, SubprocessExecutionError):
            logger.warning(f"[AutoInstall] Package installation failed: {e}\nstdout: {e.stdout}\nstderr: {e.stderr}")
            if constraint_args and _looks_like_constraint_conflict(e):
                _raise_constraint_error(allowed_pypi, e)
        else:
            logger.warning(f"[AutoInstall] Package installation failed: {e}")
        raise
    finally:
        sdk_runtime.context.report_progress("Environment setup complete.", percent=None)


def prepare_environment_for_code(code: str) -> None:
    """Main hook:
    - detect imports from generated code
    - install only missing and policy-allowed packages
    - only newly installed packages will be reported/logged upstream
    """
    imports = extract_imports(code)
    if not imports:
        return

    prompt_excerpt = code[:1000]
    purpose = "Detected from generated Python code imports"

    install_missing_packages(
        imports,
        purpose=purpose,
        prompt_excerpt=prompt_excerpt,
    )
