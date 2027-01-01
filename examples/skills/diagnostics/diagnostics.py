import json
import logging
import os
import platform
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import List, Optional

logger = logging.getLogger(__name__)

EXPECTED_ENV_VARS = [
    "AGENT_NAME",
    "VERTEX_AI_PROJECT_ID",
    "SKILLS_DIR",
]


@dataclass
class DiagnosticResult:
    timestamp: str
    status: str
    issues: List[str] = field(default_factory=list)
    python_version: Optional[str] = None
    os_info: Optional[str] = None
    cwd: Optional[str] = None
    env_check: Optional[dict] = None
    computation_check: Optional[str] = None


async def run_diagnostics(
    check_type: str = "full",
) -> str:
    logger.info(f"Running diagnostics: check_type={check_type}")

    issues: List[str] = []
    now = datetime.now(timezone.utc).isoformat()

    result = DiagnosticResult(
        timestamp=now,
        status="healthy",
    )

    try:
        computed = sum(range(1000))
        if computed == 499500:
            result.computation_check = "pass"
        else:
            result.computation_check = "fail"
            issues.append(f"Computation check failed: expected 499500, got {computed}")
    except Exception as e:
        result.computation_check = "fail"
        issues.append(f"Computation check error: {str(e)}")

    if check_type in ("full", "env"):
        env_check = {}
        for var in EXPECTED_ENV_VARS:
            if os.getenv(var):
                env_check[var] = "set"
            else:
                env_check[var] = "missing"
                issues.append(f"{var} not set")
        result.env_check = env_check

    if check_type in ("full",):
        result.python_version = sys.version
        result.os_info = platform.platform()
        result.cwd = os.getcwd()

    if issues:
        result.status = "degraded"
    result.issues = issues

    output = {k: v for k, v in asdict(result).items() if v is not None}

    logger.info(f"Diagnostics complete: status={result.status}, issues={len(issues)}")

    return json.dumps(output, indent=2)


def main() -> None:
    import asyncio

    print(asyncio.run(run_diagnostics(check_type="full")))


if __name__ == "__main__":
    main()
