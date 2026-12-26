from dataclasses import dataclass


@dataclass
class Plan:
    test_id: str
    component: str
    command: list[str]
    expected_exit: int = 0
    timeout: int | None = None


def plan_cli_help() -> Plan:
    import sys
    return Plan("cli-help", "cli", [sys.executable, "-m", "csfarm.cli", "--help"], 0)
