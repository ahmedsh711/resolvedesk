import shutil
import subprocess
from pathlib import Path


def _run(cmd: list[str], cwd: Path, *, check: bool = True) -> subprocess.CompletedProcess[str]:
    # Executables are resolved via shutil.which with fixed argument lists.
    return subprocess.run(cmd, cwd=cwd, check=check, capture_output=True, text=True)  # noqa: S603


def test_gitleaks_blocks_staged_fake_aws_key(tmp_path: Path) -> None:
    gitleaks = shutil.which("gitleaks")
    assert gitleaks is not None, "gitleaks must be installed and on PATH"

    git = shutil.which("git")
    assert git is not None, "git must be installed and on PATH"

    _run([git, "init"], cwd=tmp_path)
    _run([git, "config", "user.name", "Test User"], cwd=tmp_path)
    _run([git, "config", "user.email", "test@example.com"], cwd=tmp_path)

    # Assemble a synthetic base32 AWS-format key ([A-Z2-7]{16}) at runtime:
    # gitleaks v8.30.1 allowlists AWS's documented example suffix, and the
    # literal key must not appear contiguously in this test file.
    secret_file = tmp_path / "config.txt"
    fake_prefix = "AKIA"
    fake_suffix = "J3K5M7N2P4Q6R2S4"
    secret_file.write_text(
        f"AWS_ACCESS_KEY_ID={fake_prefix}{fake_suffix}\n",
        encoding="utf-8",
    )

    _run([git, "add", "config.txt"], cwd=tmp_path)

    result = _run(
        [gitleaks, "git", "--pre-commit", "--redact", "--staged", "--verbose"],
        cwd=tmp_path,
        check=False,
    )

    output = f"{result.stdout}\n{result.stderr}"
    assert result.returncode != 0, f"Expected gitleaks to block fake key, output:\n{output}"
    assert "leaks found" in output.lower(), f"Expected 'leaks found' in output:\n{output}"
