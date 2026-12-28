from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RUNBOOKS_DIR = REPO_ROOT / "docs" / "RUNBOOKS"
ALARMS_MAIN_TF = REPO_ROOT / "infra" / "modules" / "alarms" / "main.tf"
ALARMS_VARS_TF = REPO_ROOT / "infra" / "modules" / "alarms" / "variables.tf"
ROLLBACK_RUNBOOK = RUNBOOKS_DIR / "rollback.md"

@dataclass(frozen=True)
class _RunbookMapping:
    filename: str
    resource_name: str


ALARM_RUNBOOK_MAPPINGS: tuple[_RunbookMapping, ...] = (
    _RunbookMapping(filename="alarm-error-rate.md", resource_name="api_error_rate"),
    _RunbookMapping(filename="alarm-p95-latency.md", resource_name="api_p95_latency"),
    _RunbookMapping(filename="alarm-queue-age.md", resource_name="ingestion_queue_age"),
    _RunbookMapping(filename="alarm-daily-cost.md", resource_name="estimated_charges"),
)

ALARM_RUNBOOK_MAP: dict[str, str] = {
    item.resource_name: item.filename for item in ALARM_RUNBOOK_MAPPINGS
}

REQUIRED_HEADINGS: tuple[str, ...] = (
    "## Alarm Details",
    "## Customer Impact",
    "## First 5 Minutes",
    "## Common Root Causes",
    "## Immediate Mitigation",
    "## Rollback",
    "## Post-Incident Follow-Up",
)

ALLOWED_EXAMPLE_ACCOUNT_IDS = frozenset({"123456789012", "000000000000"})

AWS_ACCOUNT_ID_RE = re.compile(r"(?<!\d)(\d{12})(?!\d)")
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("AWS access key ID", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("Private key block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    (
        "Hardcoded secret assignment",
        re.compile(
            r"(?i)\b(?:AWS_SECRET_ACCESS_KEY|AWS_SESSION_TOKEN|DATABASE_URL|API_KEY)\s*=\s*"
            r"['\"]?(?!\$|<|REPLACE|example|placeholder)[A-Za-z0-9/+=:_-]{16,}"
        ),
    ),
)

BLOCK_HEADER_RE = re.compile(r'^resource\s+"aws_cloudwatch_metric_alarm"\s+"([^"]+)"\s*\{')
VAR_BLOCK_RE = re.compile(r'^variable\s+"([^"]+)"\s*\{')
ATTR_STRING_RE = re.compile(r'^\s*(\w+)\s*=\s*"([^"]*)"\s*$')
ATTR_RAW_RE = re.compile(r"^\s*(\w+)\s*=\s*([^\s#]+)\s*$")
VAR_REF_RE = re.compile(r"^var\.(\w+)$")
HCL_EXPRESSION_RE = re.compile(r'expression\s*=\s*"([^"]+)"')
HCL_METRIC_NAME_RE = re.compile(r'metric_name\s*=\s*"([^"]+)"')
HCL_NAMESPACE_RE = re.compile(r'namespace\s*=\s*"([^"]+)"')
HCL_STAT_RE = re.compile(r'stat\s*=\s*"([^"]+)"')
HCL_PERIOD_RE = re.compile(r"\bperiod\s*=\s*(\d+)")
HCL_EVAL_PERIODS_RE = re.compile(r"\bevaluation_periods\s*=\s*(\d+)")


@dataclass(frozen=True)
class AlarmSpec:
    resource_name: str
    alarm_name: str
    namespace: str | None
    metric_name: str | None
    statistic: str | None
    threshold: str
    period: str | None
    evaluation_periods: str
    comparison_operator: str
    treat_missing_data: str
    query_expressions: tuple[str, ...]
    query_metrics: tuple[str, ...]
    query_namespaces: tuple[str, ...]
    query_stats: tuple[str, ...]
    query_periods: tuple[str, ...]


def _extract_braced_blocks(text: str, header_re: re.Pattern[str]) -> dict[str, str]:
    blocks: dict[str, str] = {}
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        match = header_re.match(lines[idx])
        if not match:
            idx += 1
            continue
        name = match.group(1)
        depth = lines[idx].count("{") - lines[idx].count("}")
        body_lines: list[str] = []
        idx += 1
        while idx < len(lines) and depth > 0:
            line = lines[idx]
            depth += line.count("{") - line.count("}")
            if depth > 0:
                body_lines.append(line)
            idx += 1
        blocks[name] = "\n".join(body_lines)
    return blocks


def _parse_var_defaults(path: Path) -> dict[str, str]:
    text = path.read_text(encoding="utf-8")
    defaults: dict[str, str] = {}
    for var_name, body in _extract_braced_blocks(text, VAR_BLOCK_RE).items():
        for line in body.splitlines():
            str_match = ATTR_STRING_RE.match(line)
            if str_match and str_match.group(1) == "default":
                defaults[var_name] = str_match.group(2)
                break
            raw_match = ATTR_RAW_RE.match(line)
            if raw_match and raw_match.group(1) == "default":
                defaults[var_name] = raw_match.group(2)
                break
    return defaults


def _resolve_value(raw: str, var_defaults: dict[str, str]) -> str:
    match = VAR_REF_RE.match(raw)
    if match:
        var_name = match.group(1)
        assert var_name in var_defaults, f"Variable {var_name!r} has no default in variables.tf"
        return var_defaults[var_name]
    return raw


def _parse_alarms(main_tf: Path, vars_tf: Path) -> dict[str, AlarmSpec]:
    var_defaults = _parse_var_defaults(vars_tf)
    text = main_tf.read_text(encoding="utf-8")
    alarms: dict[str, AlarmSpec] = {}

    for resource_name, body in _extract_braced_blocks(text, BLOCK_HEADER_RE).items():
        top_level: dict[str, str] = {}
        query_sections: list[str] = []
        depth = 0
        current_query: list[str] | None = None

        for line in body.splitlines():
            stripped = line.strip()
            if depth == 0 and stripped.startswith("metric_query"):
                current_query = []
                depth += line.count("{") - line.count("}")
                continue

            if current_query is not None:
                depth += line.count("{") - line.count("}")
                if depth == 0:
                    query_sections.append("\n".join(current_query))
                    current_query = None
                else:
                    current_query.append(line)
                continue

            line_delta = line.count("{") - line.count("}")
            if depth == 0 and line_delta == 0:
                str_match = ATTR_STRING_RE.match(line)
                if str_match:
                    top_level[str_match.group(1)] = str_match.group(2)
                else:
                    raw_match = ATTR_RAW_RE.match(line)
                    if raw_match:
                        top_level[raw_match.group(1)] = raw_match.group(2)
            depth += line_delta

        query_text = "\n".join(query_sections)
        stat = top_level.get("statistic") or top_level.get("extended_statistic")
        threshold = _resolve_value(top_level["threshold"], var_defaults)
        eval_match = HCL_EVAL_PERIODS_RE.search(body)
        assert eval_match is not None, f"Missing evaluation_periods in {resource_name}"

        alarms[resource_name] = AlarmSpec(
            resource_name=resource_name,
            alarm_name=top_level["alarm_name"],
            namespace=top_level.get("namespace"),
            metric_name=top_level.get("metric_name"),
            statistic=stat,
            threshold=threshold,
            period=top_level.get("period"),
            evaluation_periods=eval_match.group(1),
            comparison_operator=top_level["comparison_operator"],
            treat_missing_data=top_level["treat_missing_data"],
            query_expressions=tuple(HCL_EXPRESSION_RE.findall(query_text)),
            query_metrics=tuple(HCL_METRIC_NAME_RE.findall(query_text)),
            query_namespaces=tuple(HCL_NAMESPACE_RE.findall(query_text)),
            query_stats=tuple(HCL_STAT_RE.findall(query_text)),
            query_periods=tuple(HCL_PERIOD_RE.findall(query_text)),
        )

    return alarms


def _extract_markdown_links(content: str) -> list[str]:
    return re.findall(r"\[[^\]]+\]\(([^)]+)\)", content)


def test_rollback_runbook_exists() -> None:
    assert ROLLBACK_RUNBOOK.is_file(), f"Missing rollback runbook at {ROLLBACK_RUNBOOK}"
    assert ROLLBACK_RUNBOOK.read_text(encoding="utf-8").strip()


def test_alarms_map_one_to_one_to_runbooks() -> None:
    alarms = _parse_alarms(ALARMS_MAIN_TF, ALARMS_VARS_TF)
    assert set(alarms.keys()) == set(ALARM_RUNBOOK_MAP.keys()), (
        f"Alarm resources {sorted(alarms)} do not match expected map {sorted(ALARM_RUNBOOK_MAP)}"
    )

    alarm_runbook_files = sorted(p.name for p in RUNBOOKS_DIR.glob("alarm-*.md"))
    assert alarm_runbook_files == sorted(ALARM_RUNBOOK_MAP.values()), (
        f"Found alarm runbooks {alarm_runbook_files}, expected {sorted(ALARM_RUNBOOK_MAP.values())}"
    )


def test_each_alarm_runbook_has_required_sections_and_rollback_link() -> None:
    for resource_name, filename in ALARM_RUNBOOK_MAP.items():
        path = RUNBOOKS_DIR / filename
        assert path.is_file(), f"Missing runbook {path} for alarm {resource_name}"
        content = path.read_text(encoding="utf-8")
        assert content.strip(), f"Runbook {filename} must not be empty"

        headings = [line.strip() for line in content.splitlines() if line.startswith("## ")]
        for required in REQUIRED_HEADINGS:
            assert required in headings, f"{filename} is missing required heading: {required}"

        links = _extract_markdown_links(content)
        assert any(link.endswith("rollback.md") for link in links), (
            f"{filename} must link to rollback.md"
        )
        for link in links:
            if link.endswith("rollback.md"):
                resolved = (path.parent / link).resolve()
                assert resolved == ROLLBACK_RUNBOOK.resolve(), (
                    f"{filename} link {link!r} resolves to {resolved}, expected {ROLLBACK_RUNBOOK}"
                )


def test_each_alarm_runbook_matches_terraform_alarm_spec() -> None:
    alarms = _parse_alarms(ALARMS_MAIN_TF, ALARMS_VARS_TF)
    for resource_name, filename in ALARM_RUNBOOK_MAP.items():
        spec = alarms[resource_name]
        content = (RUNBOOKS_DIR / filename).read_text(encoding="utf-8")

        assert f"aws_cloudwatch_metric_alarm.{spec.resource_name}" in content, (
            f"{filename} must reference Terraform resource aws_cloudwatch_metric_alarm."
            f"{spec.resource_name}"
        )
        assert spec.alarm_name in content, (
            f"{filename} must reference alarm_name {spec.alarm_name!r}"
        )
        assert spec.comparison_operator in content, (
            f"{filename} must reference comparison_operator {spec.comparison_operator!r}"
        )
        assert spec.treat_missing_data in content, (
            f"{filename} must reference treat_missing_data {spec.treat_missing_data!r}"
        )
        assert spec.evaluation_periods in content, (
            f"{filename} must reference evaluation_periods {spec.evaluation_periods!r}"
        )
        assert re.search(rf"(?<!\d){re.escape(spec.threshold)}(?!\d)", content), (
            f"{filename} must reference threshold {spec.threshold!r}"
        )

        if spec.namespace is not None:
            assert spec.namespace in content, (
                f"{filename} must reference namespace {spec.namespace!r}"
            )
        if spec.metric_name is not None:
            assert spec.metric_name in content, (
                f"{filename} must reference metric_name {spec.metric_name!r}"
            )
        if spec.statistic is not None:
            assert spec.statistic in content, (
                f"{filename} must reference statistic {spec.statistic!r}"
            )
        if spec.period is not None:
            assert spec.period in content, f"{filename} must reference period {spec.period!r}"

        for expr in spec.query_expressions:
            assert expr in content, f"{filename} must include metric math expression {expr!r}"
        for metric in spec.query_metrics:
            assert metric in content, f"{filename} must reference query metric {metric!r}"
        for namespace in set(spec.query_namespaces):
            assert namespace in content, f"{filename} must reference query namespace {namespace!r}"
        for stat in set(spec.query_stats):
            assert stat in content, f"{filename} must reference query statistic {stat!r}"
        for period in set(spec.query_periods):
            assert period in content, f"{filename} must reference query period {period!r}"


def test_cost_runbook_matches_budget_configuration() -> None:
    alarms_tf = ALARMS_MAIN_TF.read_text(encoding="utf-8")
    assert "include_credit = false" in alarms_tf
    for amount in ("5", "20", "40"):
        assert f'"{amount}"' in alarms_tf

    content = (RUNBOOKS_DIR / ALARM_RUNBOOK_MAP["estimated_charges"]).read_text(encoding="utf-8")
    assert "include_credit = false" in content
    assert "us-east-1" in content
    for amount in ("$5", "$20", "$40"):
        assert amount in content, f"alarm-daily-cost.md must document monthly budget {amount}"


def test_runbooks_contain_no_real_account_ids_or_secrets() -> None:
    checked_files = sorted(ALARM_RUNBOOK_MAP.values()) + [
        ROLLBACK_RUNBOOK.name,
        "aws-bootstrap.md",
    ]
    for filename in checked_files:
        content = (RUNBOOKS_DIR / filename).read_text(encoding="utf-8")

        for account_id in AWS_ACCOUNT_ID_RE.findall(content):
            assert account_id in ALLOWED_EXAMPLE_ACCOUNT_IDS, (
                f"{filename} contains unexpected 12-digit number / possible AWS account ID: "
                f"{account_id}"
            )

        for label, pattern in SECRET_PATTERNS:
            match = pattern.search(content)
            assert match is None, (
                f"{filename} matched forbidden secret pattern ({label}): {match.group(0)!r}"
            )
