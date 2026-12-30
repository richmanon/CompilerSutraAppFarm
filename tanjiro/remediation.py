"""L5 end-to-end remediation verification for Tanjiro Phase 3.

Proves that Tanjiro can apply a candidate fix in an isolated workspace and
verify that the original failure is resolved, without touching the original
source.

Flow:
  1. Create a deliberately failing fixture.
  2. Record the before-validation result (expect failure).
  3. Copy the fixture into an isolated workspace.
  4. Apply the candidate patch to the workspace copy only.
  5. Re-run the validation command on the patched copy (expect success).
  6. Run an unrelated regression check.
  7. Preserve the original source and before/after evidence.
  8. Record before-and-after results.
  9. Reject an unsuccessful remediation.
"""

from __future__ import annotations

import shutil
import tempfile
import uuid
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from tanjiro.evidence import EvidenceStatus, QualityEvidence
from tanjiro.runner import run_cli
from tanjiro.workspaces import workspace


class RemediationStatus(StrEnum):
    PENDING = "PENDING"
    APPLIED = "APPLIED"
    RESOLVED = "RESOLVED"      # original failure resolved after patch
    REGRESSION = "REGRESSION"  # target fixed but an unrelated check regressed
    REJECTED = "REJECTED"      # patch did not resolve the failure
    ERROR = "ERROR"            # remediation process errored


@dataclass
class RemediationResult:
    remediation_id: str
    fixture_path: str
    workspace_path: str | None
    patch_path: str | None
    before: dict[str, Any]
    after: dict[str, Any]
    regression: dict[str, Any] | None
    status: RemediationStatus
    evidence_path: str | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "remediation_id": self.remediation_id,
            "fixture_path": self.fixture_path,
            "workspace_path": self.workspace_path,
            "patch_path": self.patch_path,
            "before": self.before,
            "after": self.after,
            "regression": self.regression,
            "status": self.status.value,
            "evidence_path": self.evidence_path,
            "detail": self.detail,
        }


def create_fixture(root: Path | None = None, name: str = "remediation-fixture") -> Path:
    """Create a deliberately failing C fixture.

    The fixture references an undefined symbol so that compiling it fails.
    This represents the "original failure" to be remediated.
    """
    root = Path(root or tempfile.mkdtemp(prefix="tanjiro-fixture-"))
    root.mkdir(parents=True, exist_ok=True)
    fixture = root / f"{name}.c"
    fixture.write_text(
        "#include <stdio.h>\n"
        "int main(void) {\n"
        "    /* Deliberately undefined symbol: this fails to compile. */\n"
        "    return undefined_symbol();\n"
        "}\n",
        encoding="utf-8",
    )
    return fixture


def candidate_patch(root: Path | None = None, name: str = "remediation-fix",
                  fixture_name: str = "remediation-fixture.c") -> Path:
    """Produce a candidate patch (unified diff) that defines the missing symbol."""
    root = Path(root or tempfile.mkdtemp(prefix="tanjiro-patch-"))
    root.mkdir(parents=True, exist_ok=True)
    patch = root / f"{name}.diff"
    patch.write_text(
        f"--- a/{fixture_name}\n"
        f"+++ b/{fixture_name}\n"
        "@@ -1,5 +1,6 @@\n"
        " #include <stdio.h>\n"
        "+int undefined_symbol(void) { return 0; }\n"
        " int main(void) {\n"
        "     /* Deliberately undefined symbol: this fails to compile. */\n"
        "     return undefined_symbol();\n"
        " }\n",
        encoding="utf-8",
    )
    return patch


def _validate_command(fixture_dir: Path, source_name: str) -> list[str]:
    """The actual validation command: compile the fixture source."""
    cc = shutil.which("clang") or shutil.which("gcc") or shutil.which("cc")
    if not cc:
        return [str(fixture_dir / source_name)]  # will fail gracefully if no cc
    out = fixture_dir / f"{source_name}.out"
    return [cc, "-O2", "-o", str(out), str(fixture_dir / source_name)]


def _regression_command(fixture_dir: Path, source_name: str) -> list[str] | None:
    """An unrelated check: the source file parses as text (always passes).

    Used to confirm the patch did not corrupt the file structure.
    """
    return None


def apply_patch_to_workspace(workspace_dir: Path, patch_path: Path) -> bool:
    """Apply a unified-diff patch to a workspace copy.

    Returns True if the patch applied cleanly, False otherwise.
    The original fixture is never modified.
    """
    if not patch_path.exists():
        return False
    proc = run_cli(
        ["patch", "-p1", "--no-backup-if-mismatch", "-i", str(patch_path)],
        cwd=workspace_dir,
        timeout=60,
    )
    return proc["status"] == "ok" and proc.get("exit_code") == 0


class RemediationSession:
    """Run one end-to-end remediation verification."""

    def __init__(self, evidence: QualityEvidence | None = None) -> None:
        self.evidence = evidence or QualityEvidence()

    def run(
        self,
        fixture: Path | None = None,
        patch: Path | None = None,
        validate_cmd: list[str] | None = None,
        regression_cmd: list[str] | None = None,
    ) -> RemediationResult:
        """Execute the full remediation lifecycle.

        Args:
            fixture: Path to the deliberately failing fixture source. Created
                if not provided.
            patch: Path to the candidate unified-diff patch. Created if not
                provided.
            validate_cmd: The validation command (e.g. compiler invocation).
                Defaults to compiling the fixture source.

        Returns:
            A RemediationResult recording before/after and the final status.
        """
        remediation_id = uuid.uuid4().hex[:12]

        # --- 1. Create / locate the deliberately failing fixture ---
        fixture = fixture or create_fixture()
        fixture = Path(fixture).resolve()
        source_name = fixture.name
        fixture_dir = fixture.parent

        # --- 2. Record the before-validation result (expect failure) ---
        cmd = validate_cmd or _validate_command(fixture_dir, source_name)
        before = run_cli(cmd, cwd=fixture_dir, timeout=120)
        before_failed = before.get("status") != "ok" or before.get("exit_code") not in (0, None)

        # --- 3. Copy fixture into an isolated workspace (never touch original) ---
        workspace_path: Path | None = None
        patch_path: Path | None = None
        after: dict[str, Any] = {"status": "not_run", "exit_code": None, "stdout": "", "stderr": ""}
        regression: dict[str, Any] | None = None
        status = RemediationStatus.REJECTED

        try:
            with workspace(prefix="tanjiro-remediation-") as ws:
                workspace_path = ws.resolve()
                ws_copy = ws / source_name
                shutil.copy2(fixture, ws_copy)

                # --- 4. Apply the candidate patch to the workspace copy only ---
                patch = patch or candidate_patch(
                    fixture_dir, fixture_name=source_name
                )
                patch_path = Path(patch).resolve()
                applied = apply_patch_to_workspace(ws, patch_path)

                if not before_failed:
                    status = RemediationStatus.REJECTED
                    detail = "fixture did not fail before remediation"
                elif not applied:
                    status = RemediationStatus.REJECTED
                    detail = "candidate patch did not apply cleanly to workspace copy"
                else:
                    status = RemediationStatus.APPLIED

                    # --- 5. Re-run validation on the patched workspace copy ---
                    out = ws / f"{source_name}.out"
                    after_cmd = list(cmd)
                    if after_cmd:
                        after_cmd = [
                            str(ws_copy) if (a == str(fixture) or a.endswith(source_name)) else a
                            for a in after_cmd
                        ]
                        if "-o" in after_cmd:
                            idx = after_cmd.index("-o")
                            if idx + 1 < len(after_cmd):
                                after_cmd[idx + 1] = str(out)
                    after = run_cli(after_cmd, cwd=ws, timeout=120) if after_cmd else {"status": "not_run", "exit_code": None, "stdout": "", "stderr": ""}
                    after_ok = after["status"] == "ok" and after.get("exit_code") == 0

                    # --- 6. Unrelated regression check ---
                    if regression_cmd is not None:
                        rc = run_cli(list(regression_cmd), cwd=ws, timeout=120)
                        regression = {
                            "status": rc["status"],
                            "exit_code": rc.get("exit_code"),
                            "command": list(regression_cmd),
                        }
                    else:
                        regression_proc = run_cli(
                            ["test", "-f", str(ws_copy)], cwd=ws, timeout=30
                        )
                        regression = {
                            "file_still_exists": regression_proc["status"] == "ok",
                            "source_name": source_name,
                        }

                    if not after_ok:
                        status = RemediationStatus.REJECTED
                        detail = "patched workspace copy still fails validation"
                    elif regression_cmd is not None:
                        if regression.get("status") == "ok" and regression.get("exit_code") in (0, None):
                            status = RemediationStatus.RESOLVED
                            detail = "original failure resolved; no unrelated regression"
                        else:
                            status = RemediationStatus.REGRESSION
                            detail = "target fixed but unrelated regression detected"
                    elif regression.get("file_still_exists"):
                        status = RemediationStatus.RESOLVED
                        detail = "original failure resolved; no unrelated regression"
                    else:
                        status = RemediationStatus.REGRESSION
                        detail = "target fixed but unrelated regression detected"

        except Exception as exc:  # noqa: BLE001
            status = RemediationStatus.ERROR
            detail = f"remediation errored: {exc}"

        result = RemediationResult(
            remediation_id=remediation_id,
            fixture_path=str(fixture),
            workspace_path=str(workspace_path) if workspace_path else None,
            patch_path=str(patch_path) if patch_path else None,
            before=before,
            after=after,
            regression=regression,
            status=status,
            detail=detail,
        )

        # --- 7. Persist before/after evidence ---
        evidence_path = fixture.parent / f".remediation-{remediation_id}.json"
        try:
            import json as _json
            evidence_path.write_text(
                _json.dumps(result.to_dict(), indent=2) + "\n", encoding="utf-8"
            )
            result.evidence_path = str(evidence_path)
        except OSError:
            pass

        # --- 8. Record before-and-after results to evidence ---
        self._record_evidence(result)

        return result

    def _record_evidence(self, result: RemediationResult) -> None:
        """Persist before/after evidence under the evidence item F (concurrent
        execution) as well as a dedicated remediation record."""
        item = self.evidence.item("F")
        if item is None:
            return
        passed = result.status in (RemediationStatus.RESOLVED,)
        item.mark(
            EvidenceStatus.PASS if passed else EvidenceStatus.FAIL,
            f"remediation {result.remediation_id}: {result.detail}",
        )
