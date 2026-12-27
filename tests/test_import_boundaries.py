import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
FORBIDDEN_PROBE = (
    REPO_ROOT / "packages" / "core" / "src" / "resolvedesk_core" / "_tmp_forbidden_check.py"
)


def _find_lint_imports() -> str:
    exe = shutil.which("lint-imports")
    if exe is not None:
        return exe
    candidate = Path(sys.executable).parent / (
        "lint-imports.exe" if os.name == "nt" else "lint-imports"
    )
    if candidate.is_file():
        return str(candidate)
    raise FileNotFoundError("Could not locate lint-imports executable.")


def _run_lint_imports() -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [_find_lint_imports()],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def test_clean_core_passes_import_linter() -> None:
    result = _run_lint_imports()
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"


def test_forbidden_import_fails_import_linter() -> None:
    FORBIDDEN_PROBE.write_text("import fastapi\n", encoding="utf-8")
    try:
        result = _run_lint_imports()
    finally:
        FORBIDDEN_PROBE.unlink(missing_ok=True)

    output = f"{result.stdout}\n{result.stderr}"
    assert result.returncode != 0, f"Expected failure, got 0.\n{output}"
    assert "fastapi" in output.lower(), f"Expected 'fastapi' in output.\n{output}"
