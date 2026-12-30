from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
DEPLOY_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "deploy.yml"
SHA_PIN_RE = re.compile(r"@[0-9a-f]{40}$")

FORBIDDEN_SECRET_PATTERNS = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "secrets.AWS_",
)

AWS_OIDC_JOBS = frozenset({"terraform-plan", "build", "deploy-dev", "deploy-prod"})


def _load_workflow(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path.name} must parse to a mapping"
    return data


def _iter_uses(workflow: dict[str, Any]) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    jobs = workflow.get("jobs", {})
    assert isinstance(jobs, dict)
    for job_name, job in jobs.items():
        if not isinstance(job, dict):
            continue
        for step in job.get("steps", []):
            if isinstance(step, dict) and "uses" in step:
                found.append((job_name, str(step["uses"])))
    return found


def _job_text(job: dict[str, Any]) -> str:
    parts: list[str] = []
    for step in job.get("steps", []):
        if isinstance(step, dict) and "run" in step:
            parts.append(str(step["run"]))
    return "\n".join(parts)


def test_top_level_permissions_are_read_only() -> None:
    for path in (CI_WORKFLOW, DEPLOY_WORKFLOW):
        workflow = _load_workflow(path)
        assert workflow.get("permissions") == {"contents": "read"}, (
            f"{path.name} must restrict top-level permissions to contents: read"
        )


def test_all_actions_pinned_to_full_commit_shas() -> None:
    for path in (CI_WORKFLOW, DEPLOY_WORKFLOW):
        workflow = _load_workflow(path)
        uses_entries = _iter_uses(workflow)
        assert uses_entries, f"Expected at least one uses: entry in {path.name}"
        for job_name, ref in uses_entries:
            assert SHA_PIN_RE.search(ref), (
                f"{path.name} job '{job_name}' uses unpinned action reference: {ref!r}"
            )


def test_no_long_lived_aws_keys_in_workflows() -> None:
    for path in (CI_WORKFLOW, DEPLOY_WORKFLOW):
        raw_text = path.read_text(encoding="utf-8")
        for forbidden in FORBIDDEN_SECRET_PATTERNS:
            assert forbidden not in raw_text, (
                f"{path.name} must not reference {forbidden!r}; use OIDC roles instead"
            )


def test_deploy_triggers_are_manual_or_pr_only() -> None:
    workflow = _load_workflow(DEPLOY_WORKFLOW)
    triggers = workflow.get("on", workflow.get(True))
    assert isinstance(triggers, dict)
    assert "pull_request" in triggers
    assert "workflow_dispatch" in triggers
    assert "push" not in triggers


def test_deploy_concurrency_does_not_cancel_prod() -> None:
    workflow = _load_workflow(DEPLOY_WORKFLOW)
    concurrency = workflow.get("concurrency")
    assert isinstance(concurrency, dict)
    assert concurrency.get("cancel-in-progress") == "${{ github.event_name == 'pull_request' }}"


def test_deploy_job_dag_and_image_promotion() -> None:
    workflow = _load_workflow(DEPLOY_WORKFLOW)
    jobs = workflow["jobs"]

    expected_jobs = {"terraform-plan", "build", "deploy-dev", "short-eval", "deploy-prod"}
    assert expected_jobs.issubset(jobs.keys())

    assert jobs["deploy-dev"].get("needs") == "build"
    assert jobs["short-eval"].get("needs") == "deploy-dev"
    assert jobs["deploy-prod"].get("needs") == ["build", "deploy-dev", "short-eval"]

    assert jobs["deploy-prod"].get("environment") == "production"

    build_outputs = jobs["build"].get("outputs", {})
    assert "image_digest" in build_outputs
    assert "image_uri" in build_outputs

    docker_build_jobs = [
        name for name, job in jobs.items() if "docker build" in _job_text(job)
    ]
    assert docker_build_jobs == ["build"], (
        f"Only 'build' may run docker build; found: {docker_build_jobs}"
    )

    build_script = _job_text(jobs["build"])
    assert "--platform linux/amd64" in build_script
    assert "--provenance=false" in build_script
    assert "--sbom=false" in build_script

    for env_job in ("build", "deploy-dev", "deploy-prod"):
        condition = str(jobs[env_job].get("if", ""))
        assert "github.ref == 'refs/heads/main'" in condition, (
            f"{env_job} must restrict execution to refs/heads/main"
        )

    for env_job in ("deploy-dev", "deploy-prod"):
        serialized = yaml.safe_dump(jobs[env_job])
        script = _job_text(jobs[env_job])
        assert "needs.build.outputs.image_uri" in serialized, (
            f"{env_job} must promote needs.build.outputs.image_uri"
        )
        assert '-var="api_image_uri=${IMAGE_URI}"' in script, (
            f"{env_job} must pass -var=\"api_image_uri=${{IMAGE_URI}}\""
        )
        assert "TF_VAR_site_bucket_name" in serialized
        assert "TF_VAR_policy_bucket_name" in serialized
        assert "TF_VAR_ingestion_image_uri" in serialized
        assert "TF_VAR_alert_email" in serialized
        assert "vars.ALERT_EMAIL" in serialized
        assert 'export TF_VAR_ingestion_image_uri="${IMAGE_URI}"' in script

    plan_serialized = yaml.safe_dump(jobs["terraform-plan"])
    plan_script = _job_text(jobs["terraform-plan"])
    assert "TF_VAR_alert_email" in plan_serialized
    assert "vars.ALERT_EMAIL" in plan_serialized
    assert 'export TF_VAR_ingestion_image_uri="${PLAN_IMAGE_URI}"' in plan_script

    deploy_text = DEPLOY_WORKFLOW.read_text(encoding="utf-8")
    assert "TF_VAR_image_uri" not in deploy_text
    assert '-var="image_uri=' not in deploy_text


def test_oidc_id_token_permission_scoped_to_aws_jobs() -> None:
    ci_workflow = _load_workflow(CI_WORKFLOW)
    for job_name, job in ci_workflow["jobs"].items():
        perms = job.get("permissions", {})
        assert "id-token" not in perms, f"CI job '{job_name}' must not request id-token"

    deploy_workflow = _load_workflow(DEPLOY_WORKFLOW)
    for job_name, job in deploy_workflow["jobs"].items():
        perms = job.get("permissions", {})
        if job_name in AWS_OIDC_JOBS:
            assert perms == {"contents": "read", "id-token": "write"}, (
                f"AWS job '{job_name}' must scope permissions to contents: read and id-token: write"
            )
        else:
            assert "id-token" not in perms, (
                f"Non-AWS job '{job_name}' must not request id-token permission"
            )


def test_terraform_plan_guards_aws_credentials_for_forks() -> None:
    workflow = _load_workflow(DEPLOY_WORKFLOW)
    plan_job = workflow["jobs"]["terraform-plan"]
    guarded_steps = [
        step
        for step in plan_job["steps"]
        if isinstance(step, dict)
        and (
            "configure-aws-credentials" in str(step.get("uses", ""))
            or (
                "terraform" in str(step.get("run", ""))
                and "plan -no-color" in str(step.get("run", ""))
            )
        )
    ]
    assert len(guarded_steps) == 2
    for step in guarded_steps:
        condition = str(step.get("if", ""))
        assert "vars.AWS_PLAN_ROLE_ARN != ''" in condition
        assert "github.event.pull_request.head.repo.fork == false" in condition


def test_short_eval_checks_relevant_paths_without_extra_actions() -> None:
    workflow = _load_workflow(DEPLOY_WORKFLOW)
    eval_job = workflow["jobs"]["short-eval"]
    script = _job_text(eval_job)

    assert "git diff --name-only" in script
    assert "prompts/" in script
    assert "packages/core/" in script
    assert "policy_" in script
    assert "evals/scripts/eval_action_gate.py --output-json" in script
    assert "--fail-on-regression" not in script

    allowed_actions = ("actions/checkout@", "astral-sh/setup-uv@")
    checkout_steps = []
    for step in eval_job["steps"]:
        if isinstance(step, dict) and "uses" in step:
            uses_ref = str(step["uses"])
            assert uses_ref.startswith(allowed_actions), (
                f"Unexpected action in short-eval: {uses_ref}"
            )
            if uses_ref.startswith("actions/checkout@"):
                checkout_steps.append(step)

    assert len(checkout_steps) == 1
    assert checkout_steps[0].get("with", {}).get("fetch-depth") == 0


def test_infra_hcl_invariants_when_present() -> None:
    if not (REPO_ROOT / "infra" / "modules").exists():
        return

    api_tf = (REPO_ROOT / "infra" / "modules" / "api" / "main.tf").read_text(encoding="utf-8")
    api_tf_code = "\n".join(
        line
        for line in api_tf.splitlines()
        if not line.lstrip().startswith(("#", "//"))
    )
    assert "RESPONSE_STREAM" in api_tf_code
    assert "vpc_config" not in api_tf_code

    alarms_tf = (REPO_ROOT / "infra" / "modules" / "alarms" / "main.tf").read_text(
        encoding="utf-8"
    )
    for amount in ('"5"', '"20"', '"40"'):
        assert amount in alarms_tf
    assert "include_credit = false" in alarms_tf

    bootstrap_dir = REPO_ROOT / "infra" / "bootstrap" / "oidc-and-state"
    bootstrap_tf = (bootstrap_dir / "main.tf").read_text(encoding="utf-8")
    bootstrap_vars = (bootstrap_dir / "variables.tf").read_text(encoding="utf-8")
    bootstrap_outputs = (bootstrap_dir / "outputs.tf").read_text(encoding="utf-8")
    assert "ahmedsh711/resolvedesk" in bootstrap_vars
    assert "github_oidc_subject_prefix" in bootstrap_vars
    assert "var.github_repository" in bootstrap_tf
    assert "github_oidc_subject_prefix" in bootstrap_tf
    assert "use_lockfile" in bootstrap_tf
    assert 'resource "aws_ecr_repository" "api"' in bootstrap_tf
    assert 'image_tag_mutability = "IMMUTABLE"' in bootstrap_tf
    assert 'variable "ecr_repository_name"' in bootstrap_vars
    assert 'output "ecr_repository_name"' in bootstrap_outputs
    assert 'output "ecr_repository_url"' in bootstrap_outputs

    dev_main_tf = (REPO_ROOT / "infra" / "envs" / "dev" / "main.tf").read_text(encoding="utf-8")
    prod_main_tf = (REPO_ROOT / "infra" / "envs" / "prod" / "main.tf").read_text(encoding="utf-8")
    assert re.search(r"\bcreate_ecr_repository\s*=\s*false\b", dev_main_tf)
    assert re.search(r"\bcreate_ecr_repository\s*=\s*false\b", prod_main_tf)

    dev_vars_tf = (REPO_ROOT / "infra" / "envs" / "dev" / "variables.tf").read_text(
        encoding="utf-8"
    )
    deploy_text = DEPLOY_WORKFLOW.read_text(encoding="utf-8")
    assert 'variable "api_image_uri"' in dev_vars_tf
    assert '-var="api_image_uri=${IMAGE_URI}"' in deploy_text
