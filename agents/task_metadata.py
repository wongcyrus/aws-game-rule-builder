"""Provenance-tracked task metadata builder, catalog generator, and live 3-mode JUnit verifier."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any
import xml.etree.ElementTree as ET

from agents.task_dedup import extract_cfn_fingerprint

SCHEMA_VERSION = 1

DEFAULT_MARKS_BY_DIFFICULTY: dict[str, int] = {
    "beginner": 20,
    "intermediate": 40,
    "advanced": 60,
}

PROVENANCE_RANK: dict[str, int] = {
    "default": 0,
    "idea_memory": 1,
    "artifact_log": 2,
    "trace_log": 3,
    "cfn_fingerprint": 3,
    "instruction_md": 3,
    "challenge_md": 3,
    "live_pytest_junit": 4,
    "manual": 5,
}

# Primary AWS service -> clean curriculum category
SERVICE_TO_CATEGORY: dict[str, str] = {
    "lambda": "Compute & Serverless",
    "ec2": "Compute & Serverless",
    "ecr": "Compute & Serverless",
    "stepfunctions": "Compute & Serverless",
    "apigateway": "Compute & Serverless",
    "s3": "Storage",
    "efs": "Storage",
    "dynamodb": "Databases",
    "rds": "Databases",
    "sqs": "Messaging & Event-Driven",
    "sns": "Messaging & Event-Driven",
    "eventbridge": "Messaging & Event-Driven",
    "kinesis": "Analytics & Data Engineering",
    "glue": "Analytics & Data Engineering",
    "secretsmanager": "Security & Secrets",
    "iam": "Security & Secrets",
    "kms": "Security & Secrets",
    "cloudwatch": "Observability & Operations",
    "ssm": "Observability & Operations",
    "vpc": "Networking",
    "elb": "Networking",
}

# Preferred service priority when choosing a single primary category for multi-service tasks
CATEGORY_PRIORITY: tuple[str, ...] = (
    "glue",
    "kinesis",
    "rds",
    "dynamodb",
    "efs",
    "s3",
    "secretsmanager",
    "stepfunctions",
    "apigateway",
    "eventbridge",
    "sns",
    "sqs",
    "ecr",
    "ssm",
    "cloudwatch",
    "vpc",
    "ec2",
    "lambda",
)

_ACCOUNT_ID_RE = re.compile(r"\b\d{12}\b")
_ACCESS_KEY_RE = re.compile(r"\b(?:ASIA|AKIA)[0-9A-Z]{16}\b")
_HOME_PATH_RE = re.compile(r"/home/[^/\s]+/")
_PYTEST_DURATION_RE = re.compile(r"in\s+(\d+(?:\.\d+)?)s")
_PYTEST_PASSED_RE = re.compile(r"(\d+)\s+passed")
_PYTEST_FAILED_RE = re.compile(r"(\d+)\s+failed")
_PYTEST_SKIPPED_RE = re.compile(r"(\d+)\s+skipped")


def sanitize_text(text: str) -> str:
    """Scrub AWS account IDs, temporary access keys, and local home paths for safe repo storage."""
    cleaned = _ACCESS_KEY_RE.sub("<REDACTED_ACCESS_KEY>", text)
    cleaned = _ACCOUNT_ID_RE.sub("<AWS_ACCOUNT_ID>", cleaned)
    cleaned = _HOME_PATH_RE.sub("<HOME>/", cleaned)
    return cleaned


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


_HASH_EXCLUDED_NAMES = {
    "metadata.json",
    "test_result.txt",
    "no_answer_test_result.txt",
    "wrong_answer_test_result.txt",
}


def compute_task_content_hash(task_dir: Path) -> str:
    """Compute a deterministic SHA-256 fingerprint of a task's functional files."""
    hasher = hashlib.sha256()
    files: list[Path] = []
    for p in sorted(task_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(task_dir)
        if any(part in {"__pycache__", ".pytest_cache"} for part in rel.parts):
            continue
        if rel.name in _HASH_EXCLUDED_NAMES or rel.name.endswith(".gen.yaml") or rel.suffix in {".pyc", ".pyo"}:
            continue
        if rel.suffix in {".py", ".yaml", ".yml", ".json", ".md"}:
            files.append(p)
    for p in files:
        rel_posix = p.relative_to(task_dir).as_posix()
        hasher.update(rel_posix.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(p.read_bytes())
        hasher.update(b"\x00")
    return hasher.hexdigest()[:16]


def should_run_live_verification(
    existing_meta: dict[str, Any] | None,
    current_content_hash: str,
    *,
    full_reset: bool = False,
) -> tuple[bool, str]:
    """Decide whether a task needs live 3-mode pytest in incremental vs full-reset mode.

    Returns (should_run, reason).
    """
    if full_reset:
        return True, "full_reset"
    if not existing_meta:
        return True, "unverified"
    prov = existing_meta.get("provenance") or {}
    if prov.get("verification") != "live_pytest_junit":
        return True, "unverified"
    recorded_hash = str(prov.get("live_verified_sha256") or "")
    if not recorded_hash:
        return True, "previous_run_not_certified"
    if recorded_hash != current_content_hash:
        return True, "content_changed"
    return False, "cached"


def _can_override(existing_source: str | None, new_source: str, *, force: bool = False) -> bool:
    if not existing_source:
        return True
    if existing_source == "manual" and not force:
        return False
    if force:
        return True
    return PROVENANCE_RANK.get(new_source, 0) >= PROVENANCE_RANK.get(existing_source, 0)


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(payload, indent=2) + "\n")


def infer_category(services: list[str], *, title: str = "") -> str:
    """Map ground-truth AWS services to one primary curriculum category (preferring title match)."""
    norm = [s.strip().lower() for s in services if s and str(s).strip()]
    title_l = title.lower()
    if title_l:
        for svc in norm:
            if svc in title_l and svc in SERVICE_TO_CATEGORY:
                return SERVICE_TO_CATEGORY[svc]
    for preferred in CATEGORY_PRIORITY:
        if preferred in norm and preferred in SERVICE_TO_CATEGORY:
            return SERVICE_TO_CATEGORY[preferred]
    for svc in norm:
        if svc in SERVICE_TO_CATEGORY:
            return SERVICE_TO_CATEGORY[svc]
    return "Cloud Fundamentals"


def _is_setup_empty(task_dir: Path) -> bool:
    """Return True when setup.cfn.yaml has no CloudFormation Resources."""
    setup_path = task_dir / "setup.cfn.yaml"
    if not setup_path.exists():
        return True
    raw = setup_path.read_text(encoding="utf-8")
    if "Resources: {}" in raw or "Resources:\n  {}" in raw:
        return True
    try:
        import yaml

        # Strip Jinja tags temporarily just to inspect Resources presence
        scrubbed = re.sub(r"\{\{.*?\}\}", "sample", raw)
        parsed = yaml.safe_load(scrubbed)
        if isinstance(parsed, dict):
            return not bool(parsed.get("Resources"))
    except Exception:
        pass
    # Fallback regex check: does Resources: have any indented resource keys?
    return not bool(re.search(r"(?m)^\s+Type:\s*AWS::", raw))


_GENERIC_SECTION_HEADINGS: frozenset[str] = frozenset(
    {
        "diagnosis",
        "overview",
        "step-by-step guide",
        "step-by-step guide (aws management console)",
        "verify before submitting",
        "background",
        "scenario",
        "requirements",
        "success criteria",
    }
)


def _extract_headings_from_markdown(
    md_path: Path, *, strip_challenge_prefix: bool = False
) -> tuple[str | None, str | None]:
    """Return ``(first_non_generic_h1, first_non_generic_h2_plus)`` from a markdown file."""
    if not md_path.exists():
        return None, None
    first_h1: str | None = None
    first_sub: str | None = None
    in_fence = False
    for raw_line in md_path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not stripped.startswith("#"):
            continue
        level = len(stripped) - len(stripped.lstrip("#"))
        title = stripped[level:].strip()
        if strip_challenge_prefix:
            title = re.sub(r"^challenge\s*:\s*", "", title, flags=re.IGNORECASE).strip()
        if not title or title.lower() in _GENERIC_SECTION_HEADINGS:
            continue
        if level == 1 and first_h1 is None:
            first_h1 = title
        elif level >= 2 and first_sub is None:
            first_sub = title
        if first_h1 is not None:
            break
    return first_h1, first_sub


def _extract_instruction_title(task_dir: Path, fallback: str) -> tuple[str, str]:
    """Extract a meaningful task title from instruction.md or challenge.md headings."""
    inst_h1, inst_sub = _extract_headings_from_markdown(task_dir / "instruction.md")
    if inst_h1:
        return inst_h1, "instruction_md"
    chal_h1, chal_sub = _extract_headings_from_markdown(
        task_dir / "challenge.md", strip_challenge_prefix=True
    )
    if chal_h1:
        return chal_h1, "challenge_md"
    if inst_sub:
        return inst_sub, "instruction_md"
    if chal_sub:
        return chal_sub, "challenge_md"
    return fallback, "default"


def _infer_task_type(task_dir: Path, session_data: dict[str, Any], memory_var: dict[str, Any] | None) -> tuple[str, str]:
    explicit = str(session_data.get("task_type") or "").strip().lower()
    if explicit in {"create", "modify", "debug"}:
        return explicit, "cfn_fingerprint"
    has_challenge = (task_dir / "test_04_challenge.py").exists()
    empty_setup = _is_setup_empty(task_dir)
    if memory_var and str(memory_var.get("task_type") or "").strip().lower() in {"create", "modify", "debug"}:
        mem_type = str(memory_var["task_type"]).strip().lower()
        # Ground-truth check: empty setup cannot be modify/debug
        if empty_setup and mem_type != "create":
            return "create", "cfn_fingerprint"
        return mem_type, "idea_memory"
    if has_challenge and not empty_setup:
        return "debug", "cfn_fingerprint"
    if session_data.get("answer_mode") == "update_setup" or not empty_setup:
        return "modify", "cfn_fingerprint"
    return "create", "cfn_fingerprint"


def _load_memory_lookup(game_root: Path) -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
    mem_path = game_root / "task_ideas_memory.json"
    if not mem_path.exists():
        return {}
    try:
        data = json.loads(mem_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    lookup: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    for entry in (data.get("generated_ideas") or {}).values():
        if not isinstance(entry, dict):
            continue
        for var in entry.get("variations") or []:
            if isinstance(var, dict) and var.get("task_id"):
                lookup[str(var["task_id"])] = (entry, var)
    return lookup


def _load_trace_setup_estimates(reports_root: Path | None) -> dict[str, int]:
    """Estimate CloudFormation setup/verify seconds per task from trace_events.jsonl."""
    if reports_root is None:
        return {}
    trace_path = reports_root / "trace_events.jsonl"
    if not trace_path.exists():
        return {}

    starts: dict[tuple[str, str], datetime] = {}
    last_pytest_sec: dict[str, float] = {}
    try:
        with trace_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                tid = str(ev.get("task_id") or "")
                ph = str(ev.get("phase") or "")
                if not tid or ph not in {"pytest", "skip_answer"}:
                    continue
                ts = ev.get("timestamp") or ev.get("t")
                if not ts:
                    continue
                try:
                    dt = datetime.fromisoformat(str(ts))
                except ValueError:
                    continue
                key = (tid, ph)
                if ev.get("event") == "phase_start":
                    starts[key] = dt
                elif ev.get("event") == "phase_end" and key in starts:
                    elapsed = max(1.0, (dt - starts.pop(key)).total_seconds())
                    # skip_answer measures setup + ready + failed check + cleanup closely;
                    # pytest measures setup + ready + answer + check + cleanup (~half is setup+ready)
                    if ph == "skip_answer":
                        last_pytest_sec[tid] = min(elapsed * 0.65, 300.0)
                    elif tid not in last_pytest_sec:
                        last_pytest_sec[tid] = min(elapsed * 0.45, 300.0)
    except OSError:
        return {}

    return {tid: max(5, int(round(sec))) for tid, sec in last_pytest_sec.items()}


def _parse_artifact_verification(reports_root: Path | None, task_id: str) -> dict[str, Any] | None:
    """Read latest historical 3-mode verification artifacts from reports/artifacts/<task_id>/."""
    if reports_root is None:
        return None
    art_dir = reports_root / "artifacts" / task_id
    if not art_dir.exists():
        return None

    def _latest(prefix: str) -> Path | None:
        matches = sorted(art_dir.glob(f"{prefix}_attempt*.txt"))
        return matches[-1] if matches else None

    result: dict[str, Any] = {"source": "artifact_log"}
    any_found = False
    for key, prefix in (
        ("answer_run", "pytest"),
        ("skip_answer_run", "skip_answer"),
        ("wrong_answer_run", "wrong_answer"),
    ):
        p = _latest(prefix)
        if p is None:
            continue
        any_found = True
        txt = p.read_text(encoding="utf-8", errors="replace")
        passed = int(m.group(1)) if (m := _PYTEST_PASSED_RE.search(txt)) else 0
        failed = int(m.group(1)) if (m := _PYTEST_FAILED_RE.search(txt)) else 0
        skipped = int(m.group(1)) if (m := _PYTEST_SKIPPED_RE.search(txt)) else 0
        dur = float(m.group(1)) if (m := _PYTEST_DURATION_RE.search(txt)) else None
        result[key] = {
            "passed": passed,
            "failed": failed,
            "skipped": skipped,
            "duration_seconds": dur,
        }
    if not any_found:
        return None
    ans = result.get("answer_run") or {}
    skp = result.get("skip_answer_run") or {}
    wrg = result.get("wrong_answer_run") or {}
    result["answer_passed"] = ans.get("passed", 0) > 0 and ans.get("failed", 0) == 0
    result["skip_answer_check_failed"] = skp.get("skipped", 0) >= 1 and skp.get("failed", 0) >= 1
    result["wrong_answer_check_failed"] = wrg.get("failed", 0) >= 1 if wrg else None
    return result


_CANONICAL_PHASE_TOKENS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("test_01_setup", ("test_01_setup", "test_setup")),
    ("test_02_ready", ("test_02_ready", "test_ready")),
    ("test_03_answer", ("test_03_answer", "test_answer")),
    ("test_04_challenge", ("test_04_challenge", "test_challenge")),
    ("test_05_check", ("test_05_check", "test_check")),
    ("test_06_cleanup", ("test_06_cleanup", "test_cleanup")),
)


def _canonical_phase_for_testcase(file_attr: str, classname: str, name: str) -> str | None:
    ctx = " ".join(filter(None, (file_attr, classname, name)))
    for phase_key, tokens in _CANONICAL_PHASE_TOKENS:
        if any(tok in ctx for tok in tokens):
            return phase_key
    return None


def parse_junit_xml(junit_path: Path) -> dict[str, Any]:
    """Parse pytest --junitxml into per-testcase and per-phase durations and pass/fail/skip statuses."""
    tree = ET.parse(junit_path)
    root = tree.getroot()
    cases: dict[str, dict[str, Any]] = {}
    phases: dict[str, dict[str, Any]] = {}
    total_time = 0.0
    for tc in root.iter("testcase"):
        name = tc.attrib.get("name", "")
        classname = tc.attrib.get("classname", "")
        file_attr = tc.attrib.get("file", "")
        duration = float(tc.attrib.get("time", "0") or 0.0)
        total_time += duration
        if tc.find("failure") is not None or tc.find("error") is not None:
            status = "failed"
        elif tc.find("skipped") is not None:
            status = "skipped"
        else:
            status = "passed"
        key = name or classname
        if key in cases:
            # Preserve unique entry if two files define the same test function name
            key = f"{classname}::{name}" if classname else f"{key}_{len(cases)}"
        cases[key] = {"status": status, "duration_seconds": round(duration, 2)}

        phase_key = _canonical_phase_for_testcase(file_attr, classname, name)
        if phase_key is not None:
            existing = phases.get(phase_key)
            if existing is None:
                phases[phase_key] = {"status": status, "duration_seconds": round(duration, 2)}
            else:
                prev_status = existing["status"]
                if prev_status == "failed" or status == "failed":
                    merged_status = "failed"
                elif prev_status == "skipped" or status == "skipped":
                    merged_status = "skipped"
                else:
                    merged_status = "passed"
                phases[phase_key] = {
                    "status": merged_status,
                    "duration_seconds": round(existing["duration_seconds"] + duration, 2),
                }
    return {
        "total_duration_seconds": round(total_time, 2),
        "cases": cases,
        "phases": phases,
    }


WAIT_ESTIMATE_KEYS: tuple[str, ...] = (
    "setup_seconds_estimate",
    "check_seconds_estimate",
    "check_fail_seconds_estimate",
    "cleanup_seconds_estimate",
)


def _is_strict_int(value: Any) -> bool:
    """Return True only for real integers (excluding bool, which subclasses int in Python)."""
    return isinstance(value, int) and not isinstance(value, bool)


def validate_task_metadata_file(
    task_dir: Path | str,
    *,
    require_measured: bool = False,
) -> list[str]:
    """Validate <task_dir>/metadata.json schema and per-phase player wait-time estimates.

    Returns a list of error strings (empty list means valid).
    """
    tdir = Path(task_dir)
    meta_path = tdir / "metadata.json"
    if not meta_path.exists():
        return [f"{tdir.name}: missing required metadata.json"]

    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        return [f"{tdir.name}: invalid metadata.json ({exc})"]

    if not isinstance(data, dict):
        return [f"{tdir.name}: metadata.json must be a JSON object"]

    errors: list[str] = []
    title = data.get("title")
    if not isinstance(title, str) or not title.strip():
        errors.append(f"{tdir.name}: metadata.json must define non-empty string 'title'")

    difficulty = data.get("difficulty")
    if not isinstance(difficulty, str) or not difficulty.strip():
        errors.append(f"{tdir.name}: metadata.json must define non-empty string 'difficulty'")

    est_min = data.get("estimated_minutes")
    if not _is_strict_int(est_min) or est_min < 1:
        errors.append(f"{tdir.name}: metadata.json 'estimated_minutes' must be an integer >= 1")

    marks = data.get("marks")
    if not _is_strict_int(marks) or marks < 2 or marks % 2 != 0:
        errors.append(
            f"{tdir.name}: metadata.json 'marks' must be an even integer >= 2 (got {marks!r})"
        )

    for key in WAIT_ESTIMATE_KEYS:
        val = data.get(key)
        if not _is_strict_int(val) or val < 0:
            errors.append(f"{tdir.name}: metadata.json '{key}' must be an integer >= 0")

    if require_measured:
        for key in ("setup_seconds_estimate", "check_seconds_estimate", "cleanup_seconds_estimate"):
            val = data.get(key)
            if _is_strict_int(val) and val < 1:
                errors.append(
                    f"{tdir.name}: metadata.json '{key}' must be >= 1 when require_measured=True (got {val})"
                )

    return errors


def _to_wait_seconds(raw_seconds: float | None) -> int | None:
    """Round measured phase seconds to int (minimum 1 when > 0; 0 when == 0; None if unmeasured)."""
    if raw_seconds is None:
        return None
    val = float(raw_seconds)
    if val <= 0.0:
        return 0
    return max(1, int(round(val)))


def _phase_duration(
    cases: dict[str, dict[str, Any]],
    *aliases: str,
) -> tuple[float, bool]:
    """Extract duration_seconds for a phase from a parsed JUnit or phase_timings dict."""
    for alias in aliases:
        entry = cases.get(alias)
        if isinstance(entry, dict):
            raw = entry.get("duration_seconds")
            if raw is None:
                raw = entry.get("duration_s")
            if raw is not None:
                return float(raw), True
    return 0.0, False


def _resolve_junit_phase(
    junit_dict: dict[str, Any] | None,
    phase_key: str,
    *aliases: str,
) -> dict[str, Any] | None:
    """Look up a canonical phase from parsed JUnit 'phases' first, falling back to 'cases' aliases."""
    if not junit_dict:
        return None
    phases = junit_dict.get("phases")
    if isinstance(phases, dict) and phase_key in phases:
        return phases[phase_key]
    cases = junit_dict.get("cases") or {}
    for alias in (phase_key, *aliases):
        entry = cases.get(alias)
        if isinstance(entry, dict):
            return entry
    return None


def _phase_entry_duration(entry: dict[str, Any] | None) -> tuple[float, bool]:
    if not isinstance(entry, dict):
        return 0.0, False
    raw = entry.get("duration_seconds")
    if raw is None:
        raw = entry.get("duration_s")
    if raw is not None:
        return float(raw), True
    return 0.0, False


def _evaluate_3mode_junit(
    answer_junit: dict[str, Any],
    skip_junit: dict[str, Any],
    wrong_junit: dict[str, Any] | None,
) -> dict[str, Any]:
    """Evaluate strict 3-mode verification criteria and extract real per-phase AWS durations."""
    ans_cases = answer_junit["cases"]

    answer_passed = bool(ans_cases) and all(c["status"] == "passed" for c in ans_cases.values())

    skp_setup = _resolve_junit_phase(skip_junit, "test_01_setup", "test_setup")
    skp_ready = _resolve_junit_phase(skip_junit, "test_02_ready", "test_ready")
    skp_ans = _resolve_junit_phase(skip_junit, "test_03_answer", "test_answer")
    skp_ch = _resolve_junit_phase(skip_junit, "test_04_challenge", "test_challenge")
    skp_ck = _resolve_junit_phase(skip_junit, "test_05_check", "test_check")
    skp_cl = _resolve_junit_phase(skip_junit, "test_06_cleanup", "test_cleanup")
    skp_setup_ok = (skp_setup is None or skp_setup.get("status") != "failed") and (
        skp_ready is None or skp_ready.get("status") != "failed"
    )
    skp_check_ok = (
        (skp_ck is not None and skp_ck.get("status") == "failed")
        or (skp_ck is None and skp_ch is not None and skp_ch.get("status") == "failed")
    )
    skip_check_failed = (
        skp_setup_ok
        and skp_ans is not None
        and skp_ans.get("status") == "skipped"
        and skp_check_ok
        and (skp_cl is None or skp_cl.get("status") != "failed")
    )

    wrong_check_failed: bool | None = None
    if wrong_junit is not None:
        wrg_setup = _resolve_junit_phase(wrong_junit, "test_01_setup", "test_setup")
        wrg_ready = _resolve_junit_phase(wrong_junit, "test_02_ready", "test_ready")
        wrg_ans = _resolve_junit_phase(wrong_junit, "test_03_answer", "test_answer")
        wrg_ch = _resolve_junit_phase(wrong_junit, "test_04_challenge", "test_challenge")
        wrg_ck = _resolve_junit_phase(wrong_junit, "test_05_check", "test_check")
        wrg_cl = _resolve_junit_phase(wrong_junit, "test_06_cleanup", "test_cleanup")
        wrg_setup_ok = (wrg_setup is None or wrg_setup.get("status") != "failed") and (
            wrg_ready is None or wrg_ready.get("status") != "failed"
        )
        wrg_check_ok = (
            (wrg_ck is not None and wrg_ck.get("status") == "failed")
            or (wrg_ck is None and wrg_ch is not None and wrg_ch.get("status") == "failed")
        )
        wrong_check_failed = (
            wrg_setup_ok
            and wrg_ans is not None
            and wrg_ans.get("status") == "passed"
            and wrg_check_ok
            and wrg_cl is not None
            and wrg_cl.get("status") == "passed"
        )

    # 1. setup_seconds_estimate: max(test_01_setup + test_02_ready) across all modes
    setup_samples: list[float] = []
    for mode_j in (answer_junit, skip_junit, wrong_junit):
        if not mode_j:
            continue
        s_dur, s_ok = _phase_entry_duration(_resolve_junit_phase(mode_j, "test_01_setup", "test_setup"))
        r_dur, r_ok = _phase_entry_duration(_resolve_junit_phase(mode_j, "test_02_ready", "test_ready"))
        if s_ok or r_ok:
            setup_samples.append(s_dur + r_dur)
    setup_estimate = _to_wait_seconds(max(setup_samples)) if setup_samples else 0
    if setup_samples and setup_estimate == 0:
        setup_estimate = 1

    # 2. check_seconds_estimate: test_04_challenge + test_05_check from full_answer
    ans_ch_dur, ans_ch_ok = _phase_entry_duration(_resolve_junit_phase(answer_junit, "test_04_challenge", "test_challenge"))
    ans_ck_dur, ans_ck_ok = _phase_entry_duration(_resolve_junit_phase(answer_junit, "test_05_check", "test_check"))
    check_estimate = _to_wait_seconds(ans_ch_dur + ans_ck_dur) if (ans_ch_ok or ans_ck_ok) else 0

    # 3. check_fail_seconds_estimate: max(test_04_challenge + test_05_check) across skip & wrong
    fail_samples: list[float] = []
    for mode_j in (skip_junit, wrong_junit):
        if not mode_j:
            continue
        ch_dur, ch_ok = _phase_entry_duration(_resolve_junit_phase(mode_j, "test_04_challenge", "test_challenge"))
        ck_dur, ck_ok = _phase_entry_duration(_resolve_junit_phase(mode_j, "test_05_check", "test_check"))
        if ch_ok or ck_ok:
            fail_samples.append(ch_dur + ck_dur)
    check_fail_estimate = _to_wait_seconds(max(fail_samples)) if fail_samples else 0

    # 4. cleanup_seconds_estimate: max(test_06_cleanup) across all modes
    cleanup_samples: list[float] = []
    for mode_j in (answer_junit, skip_junit, wrong_junit):
        if not mode_j:
            continue
        cl_dur, cl_ok = _phase_entry_duration(_resolve_junit_phase(mode_j, "test_06_cleanup", "test_cleanup"))
        if cl_ok:
            cleanup_samples.append(cl_dur)
    cleanup_estimate = _to_wait_seconds(max(cleanup_samples)) if cleanup_samples else 0

    return {
        "source": "live_pytest_junit",
        "verified_at": _now_utc_iso(),
        "answer_passed": answer_passed,
        "skip_answer_check_failed": skip_check_failed,
        "wrong_answer_check_failed": wrong_check_failed,
        "certified": bool(
            answer_passed
            and skip_check_failed
            and (wrong_check_failed is None or wrong_check_failed)
        ),
        "setup_seconds_estimate": int(setup_estimate or 0),
        "check_seconds_estimate": int(check_estimate or 0),
        "check_fail_seconds_estimate": int(check_fail_estimate or 0),
        "cleanup_seconds_estimate": int(cleanup_estimate or 0),
        "phase_durations_seconds": {
            name: info["duration_seconds"] for name, info in ans_cases.items()
        },
        "answer_total_seconds": answer_junit["total_duration_seconds"],
        "skip_answer_total_seconds": skip_junit["total_duration_seconds"],
        "wrong_answer_total_seconds": wrong_junit["total_duration_seconds"] if wrong_junit else None,
    }


def load_timings_json(timings_path: Path) -> dict[str, dict[str, Any]]:
    """Load multi-mode live pytest JUnit timings JSON into per-task live_verification dicts."""
    raw = json.loads(timings_path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        entries = [
            {"task_id": k, **v} if isinstance(v, dict) and "task_id" not in v else v
            for k, v in raw.items()
            if isinstance(v, dict)
        ]
    elif isinstance(raw, list):
        entries = [e for e in raw if isinstance(e, dict)]
    else:
        raise ValueError(f"Unsupported timings JSON structure in {timings_path}")

    verified_at = _now_utc_iso()
    out: dict[str, dict[str, Any]] = {}
    for entry in entries:
        tid = str(entry.get("task_id") or "").strip()
        if not tid:
            continue
        modes = entry.get("modes") if isinstance(entry.get("modes"), dict) else {}
        summary = (
            entry.get("player_wait_summary")
            if isinstance(entry.get("player_wait_summary"), dict)
            else {}
        )

        full_m = modes.get("full_answer") if isinstance(modes.get("full_answer"), dict) else {}
        skip_m = modes.get("skip_answer") if isinstance(modes.get("skip_answer"), dict) else {}
        wrong_m = modes.get("wrong_answer") if isinstance(modes.get("wrong_answer"), dict) else {}

        full_pt = full_m.get("phase_timings") if isinstance(full_m.get("phase_timings"), dict) else {}
        skip_pt = skip_m.get("phase_timings") if isinstance(skip_m.get("phase_timings"), dict) else {}
        wrong_pt = wrong_m.get("phase_timings") if isinstance(wrong_m.get("phase_timings"), dict) else {}

        # 1. setup_seconds_estimate: max(test_01_setup + test_02_ready) across modes
        setup_samples: list[float] = []
        for pt in (full_pt, skip_pt, wrong_pt):
            if not pt:
                continue
            s_dur, s_ok = _phase_duration(pt, "test_01_setup", "test_setup")
            r_dur, r_ok = _phase_duration(pt, "test_02_ready", "test_ready")
            if s_ok or r_ok:
                setup_samples.append(s_dur + r_dur)
        if setup_samples:
            setup_est = _to_wait_seconds(max(setup_samples))
        elif summary.get("setup_wait_max_s") is not None:
            setup_est = _to_wait_seconds(float(summary["setup_wait_max_s"]))
        else:
            setup_est = None

        # 2. check_seconds_estimate: test_04_challenge + test_05_check from full_answer
        f_ch, f_ch_ok = _phase_duration(full_pt, "test_04_challenge", "test_challenge")
        f_ck, f_ck_ok = _phase_duration(full_pt, "test_05_check", "test_check")
        if f_ch_ok or f_ck_ok:
            check_est = _to_wait_seconds(f_ch + f_ck)
        elif summary.get("check_pass_wait_s") is not None:
            check_est = _to_wait_seconds(float(summary["check_pass_wait_s"]))
        else:
            check_est = None

        # 3. check_fail_seconds_estimate: max(test_04_challenge + test_05_check) across skip & wrong
        fail_samples: list[float] = []
        for pt in (skip_pt, wrong_pt):
            if not pt:
                continue
            ch_dur, ch_ok = _phase_duration(pt, "test_04_challenge", "test_challenge")
            ck_dur, ck_ok = _phase_duration(pt, "test_05_check", "test_check")
            if ch_ok or ck_ok:
                fail_samples.append(ch_dur + ck_dur)
        if fail_samples:
            check_fail_est = _to_wait_seconds(max(fail_samples))
        else:
            fallback_fails = [
                float(summary[k])
                for k in ("check_fail_skip_wait_s", "check_fail_wrong_wait_s")
                if summary.get(k) is not None
            ]
            check_fail_est = _to_wait_seconds(max(fallback_fails)) if fallback_fails else None

        # 4. cleanup_seconds_estimate: max(test_06_cleanup) across all modes
        cleanup_samples: list[float] = []
        for pt in (full_pt, skip_pt, wrong_pt):
            if not pt:
                continue
            cl_dur, cl_ok = _phase_duration(pt, "test_06_cleanup", "test_cleanup")
            if cl_ok:
                cleanup_samples.append(cl_dur)
        if cleanup_samples:
            cleanup_est = _to_wait_seconds(max(cleanup_samples))
        elif summary.get("cleanup_wait_max_s") is not None:
            cleanup_est = _to_wait_seconds(float(summary["cleanup_wait_max_s"]))
        else:
            cleanup_est = None

        ans_passed = bool(full_m.get("verdict_pass")) if full_m else False
        skip_passed = bool(skip_m.get("verdict_pass")) if skip_m else False
        wrong_passed = bool(wrong_m.get("verdict_pass")) if wrong_m else None
        certified = bool(
            entry.get("all_3_modes_pass")
            if "all_3_modes_pass" in entry
            else (ans_passed and skip_passed and (wrong_passed is None or wrong_passed))
        )

        phase_durations: dict[str, float] = {}
        for pname, pinfo in full_pt.items():
            if isinstance(pinfo, dict) and pinfo.get("duration_s") is not None:
                phase_durations[pname] = round(float(pinfo["duration_s"]), 2)

        out[tid] = {
            "source": "live_pytest_junit",
            "verified_at": str(entry.get("verified_at") or verified_at),
            "answer_passed": ans_passed,
            "skip_answer_check_failed": skip_passed,
            "wrong_answer_check_failed": wrong_passed,
            "certified": certified,
            "setup_seconds_estimate": setup_est,
            "check_seconds_estimate": check_est,
            "check_fail_seconds_estimate": check_fail_est,
            "cleanup_seconds_estimate": cleanup_est,
            "phase_durations_seconds": phase_durations,
            "answer_total_seconds": full_m.get("total_s"),
            "skip_answer_total_seconds": skip_m.get("total_s"),
            "wrong_answer_total_seconds": wrong_m.get("total_s") if wrong_m else None,
        }
    return out


def verify_task_live_junit(
    task_dir: Path,
    *,
    pytest_rootdir: Path,
    timeout_seconds: int = 600,
) -> dict[str, Any]:
    """Run live 3-mode pytest --junitxml against Account B and return certified JUnit telemetry."""
    from agents.config import load_academy_session_config
    from agents.pytest_runner import derive_task_session_seed

    academy_cfg = load_academy_session_config()
    env_base = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "AWS_PROFILE",
            "AWS_DEFAULT_PROFILE",
            "AWS_CONFIG_FILE",
            "AWS_SHARED_CREDENTIALS_FILE",
            "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
            "AWS_CONTAINER_CREDENTIALS_FULL_URI",
            "AWS_GAME_SESSION_JSON",
            "ANSWER_TEMPLATE_FILE",
            "SKIP_ANSWER_TESTS",
        }
    }
    env_base.update(academy_cfg.to_env_dict())
    env_base["PYTHONPATH"] = str(pytest_rootdir) + (
        os.pathsep + env_base["PYTHONPATH"] if env_base.get("PYTHONPATH") else ""
    )
    python_bin = sys.executable

    def _run_mode(extra_env: dict[str, str], label: str) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix=f"junit_{label}_") as tmpdir:
            junit_file = Path(tmpdir) / f"{label}.xml"
            env = dict(env_base)
            env["AWS_GAME_SESSION_SEED"] = derive_task_session_seed(
                task_dir.name, phase=label
            )
            env.update(extra_env)
            subprocess.run(
                [
                    python_bin,
                    "-m",
                    "pytest",
                    "--import-mode=importlib",
                    str(task_dir),
                    "-v",
                    "--tb=short",
                    f"--junitxml={junit_file}",
                ],
                cwd=str(pytest_rootdir),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
            if not junit_file.exists():
                return {"total_duration_seconds": 0.0, "cases": {}, "phases": {}}
            return parse_junit_xml(junit_file)

    ans_j = _run_mode({"SKIP_ANSWER_TESTS": "False"}, "answer")
    skp_j = _run_mode({"SKIP_ANSWER_TESTS": "True"}, "skip_answer")
    wrg_j: dict[str, Any] | None = None
    if (task_dir / "wrong_answer.cfn.yaml").exists():
        wrg_j = _run_mode(
            {"SKIP_ANSWER_TESTS": "False", "ANSWER_TEMPLATE_FILE": "wrong_answer.cfn.yaml"},
            "wrong_answer",
        )
    return _evaluate_3mode_junit(ans_j, skp_j, wrg_j)


def build_task_metadata(
    task_dir: Path,
    *,
    memory_entry: dict[str, Any] | None = None,
    memory_var: dict[str, Any] | None = None,
    trace_setup_seconds: int | None = None,
    trace_phase_estimates: dict[str, int] | None = None,
    artifact_verification: dict[str, Any] | None = None,
    live_verification: dict[str, Any] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Build or update student-safe metadata.json with strict provenance precedence."""
    task_id = task_dir.name
    meta_path = task_dir / "metadata.json"
    existing: dict[str, Any] = {}
    if meta_path.exists():
        try:
            loaded = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (json.JSONDecodeError, OSError):
            existing = {}
    existing_prov: dict[str, str] = dict(existing.get("provenance") or {})

    session_path = task_dir / "session.json"
    session_data: dict[str, Any] = {}
    if session_path.exists():
        try:
            session_data = json.loads(session_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            session_data = {}

    _, cfn_services = extract_cfn_fingerprint(task_dir)
    mem_services = list((memory_entry or {}).get("aws_services") or [])
    if cfn_services:
        services = sorted({s.lower() for s in cfn_services})
        services_src = "cfn_fingerprint"
    elif mem_services:
        services = sorted({str(s).lower() for s in mem_services})
        services_src = "idea_memory"
    else:
        services = []
        services_src = "default"

    fallback_title = (memory_var or {}).get("title") or task_id.replace("_", " ").title()
    title, title_src = _extract_instruction_title(task_dir, str(fallback_title))
    task_type, task_type_src = _infer_task_type(task_dir, session_data, memory_var)
    category = infer_category(services, title=title)
    category_src = services_src

    raw_diff = str((memory_var or {}).get("difficulty") or "").strip().lower()
    if raw_diff in {"beginner", "intermediate", "advanced"}:
        difficulty, diff_src = raw_diff, "idea_memory"
    elif "advanced" in task_id.lower():
        difficulty, diff_src = "advanced", "default"
    elif "intermediate" in task_id.lower():
        difficulty, diff_src = "intermediate", "default"
    else:
        difficulty, diff_src = "beginner", "default"

    raw_est = (memory_var or {}).get("estimated_time")
    if isinstance(raw_est, (int, float)) and int(raw_est) > 0:
        est_minutes, est_src = int(raw_est), "idea_memory"
    else:
        est_minutes, est_src = (10 if task_type == "create" else 15), "default"

    raw_marks = (memory_var or {}).get("marks")
    if _is_strict_int(raw_marks) and raw_marks >= 2 and raw_marks % 2 == 0:
        marks_val, marks_src = int(raw_marks), "idea_memory"
    else:
        marks_val = DEFAULT_MARKS_BY_DIFFICULTY.get(difficulty, 20)
        marks_src = "default"

    trace_map = dict(trace_phase_estimates or {})
    if trace_setup_seconds is not None and "setup_seconds_estimate" not in trace_map:
        trace_map["setup_seconds_estimate"] = int(trace_setup_seconds)

    def _resolve_wait_field(key: str, default_val: int) -> tuple[int, str]:
        if live_verification and live_verification.get(key) is not None:
            return int(live_verification[key]), "live_pytest_junit"
        if trace_map.get(key) is not None:
            return int(trace_map[key]), "trace_log"
        return default_val, "default"

    setup_sec, setup_src = _resolve_wait_field(
        "setup_seconds_estimate", 10 if task_type == "create" else 35
    )
    check_sec, check_src = _resolve_wait_field("check_seconds_estimate", 0)
    check_fail_sec, check_fail_src = _resolve_wait_field("check_fail_seconds_estimate", 0)
    cleanup_sec, cleanup_src = _resolve_wait_field("cleanup_seconds_estimate", 0)

    raw_skills = (memory_var or {}).get("key_skills")
    if isinstance(raw_skills, list) and raw_skills:
        skills = [str(s).strip() for s in raw_skills if str(s).strip()]
        skills_src = "idea_memory"
    else:
        skills = [f"AWS {s.upper()} configuration" for s in services[:3]] or ["AWS cloud fundamentals"]
        skills_src = "default"

    if live_verification is not None:
        ver_src = "live_pytest_junit"
    elif artifact_verification is not None:
        ver_src = "artifact_log"
    else:
        ver_src = "default"

    current_hash = compute_task_content_hash(task_dir)

    out: dict[str, Any] = dict(existing)
    prov: dict[str, str] = dict(existing_prov)

    candidates: list[tuple[str, Any, str]] = [
        ("title", title, title_src),
        ("category", category, category_src),
        ("task_type", task_type, task_type_src),
        ("difficulty", difficulty, diff_src),
        ("estimated_minutes", est_minutes, est_src),
        ("marks", marks_val, marks_src),
        ("setup_seconds_estimate", setup_sec, setup_src),
        ("check_seconds_estimate", check_sec, check_src),
        ("check_fail_seconds_estimate", check_fail_sec, check_fail_src),
        ("cleanup_seconds_estimate", cleanup_sec, cleanup_src),
        ("services", services, services_src),
        ("skills", skills, skills_src),
    ]

    for field_name, value, src in candidates:
        if field_name not in out or _can_override(prov.get(field_name), src, force=force):
            out[field_name] = value
            prov[field_name] = src

    if _can_override(prov.get("verification"), ver_src, force=force):
        prov["verification"] = ver_src
        if live_verification is not None:
            out["verified_at"] = live_verification.get("verified_at", _now_utc_iso())
            if live_verification.get("certified") is True:
                prov["live_verified_sha256"] = current_hash
            else:
                prov.pop("live_verified_sha256", None)

    prov["content_sha256"] = current_hash

    # Deterministic student-safe tags derived from final fields
    final_services = out.get("services") or []
    final_tags = sorted(
        {
            str(out.get("task_type", "create")),
            str(out.get("difficulty", "beginner")),
            *(str(s).lower() for s in final_services),
        }
    )
    out["schema_version"] = SCHEMA_VERSION
    out["task_id"] = task_id
    out["tags"] = final_tags
    prov["updated_at"] = _now_utc_iso()
    out["provenance"] = prov
    return out


def _load_existing_qa_map(report_dir: Path, game: str) -> dict[str, dict[str, Any]]:
    report_path = report_dir / f"pack_verification_report_{game}.json"
    if not report_path.exists():
        return {}
    try:
        data = json.loads(report_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for row in data.get("tasks") or []:
        if isinstance(row, dict) and row.get("task_id"):
            out[str(row["task_id"])] = row
    return out


def _write_pack_outputs(
    *,
    game: str,
    game_root: Path,
    report_dir: Path,
    catalog_tasks: list[dict[str, Any]],
    qa_entries: list[dict[str, Any]],
    write_catalog: bool,
    live_run_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    by_category: dict[str, int] = {}
    by_archetype: dict[str, int] = {}
    by_difficulty: dict[str, int] = {}
    for t in catalog_tasks:
        by_category[t["category"]] = by_category.get(t["category"], 0) + 1
        by_archetype[t["task_type"]] = by_archetype.get(t["task_type"], 0) + 1
        by_difficulty[t["difficulty"]] = by_difficulty.get(t["difficulty"], 0) + 1

    generated_at = _now_utc_iso()
    catalog: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "game": game,
        "generated_at": generated_at,
        "total_tasks": len(catalog_tasks),
        "summary": {
            "by_category": dict(sorted(by_category.items())),
            "by_archetype": dict(sorted(by_archetype.items())),
            "by_difficulty": dict(sorted(by_difficulty.items())),
        },
        "tasks": catalog_tasks,
    }
    if live_run_summary is not None:
        catalog["live_run"] = live_run_summary
    if write_catalog:
        _atomic_write_json(game_root / "catalog.json", catalog)

    report_dir.mkdir(parents=True, exist_ok=True)
    qa_payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "game": game,
        "generated_at": generated_at,
        "total_tasks": len(qa_entries),
        "summary": catalog["summary"],
        "tasks": qa_entries,
    }
    if live_run_summary is not None:
        qa_payload["live_run"] = live_run_summary
    sanitized_json = sanitize_text(json.dumps(qa_payload, indent=2)) + "\n"
    _atomic_write_text(report_dir / f"pack_verification_report_{game}.json", sanitized_json)

    md_lines = [
        f"# Task Catalog & Verification Report (`{game}`)",
        "",
        f"- **Generated (UTC)**: `{generated_at}`",
        f"- **Total Tasks**: `{len(qa_entries)}`",
        f"- **Archetypes**: `{catalog['summary']['by_archetype']}`",
        f"- **Categories**: `{catalog['summary']['by_category']}`",
    ]
    if live_run_summary is not None:
        md_lines.append(
            f"- **Last Live Run**: `mode={live_run_summary['mode']}`, "
            f"`ran={live_run_summary['ran']}`, "
            f"`skipped_cached={live_run_summary['skipped_cached']}`, "
            f"`certified={live_run_summary['certified']}`, "
            f"`failed={live_run_summary['failed']}`"
        )
    md_lines.extend(
        [
            "",
            "| Task ID | Title | Category | Type | Difficulty | Est. Min | Setup / Check / Fail / Cleanup (Source) | Services | Verification Source |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for r in qa_entries:
        p = r["provenance"]
        svcs = ", ".join(r["services"])
        md_lines.append(
            f"| `{r['task_id']}` | {r['title']} | {r['category']} | `{r['task_type']}` | `{r['difficulty']}` "
            f"| {r['estimated_minutes']}m (`{p.get('estimated_minutes')}`) "
            f"| {r['setup_seconds_estimate']}s / {r.get('check_seconds_estimate', 0)}s / "
            f"{r.get('check_fail_seconds_estimate', 0)}s / {r.get('cleanup_seconds_estimate', 0)}s "
            f"(`{p.get('setup_seconds_estimate')}`) "
            f"| `{svcs}` | `{p.get('verification')}` |"
        )
    _atomic_write_text(
        report_dir / f"pack_verification_report_{game}.md",
        sanitize_text("\n".join(md_lines) + "\n"),
    )
    return catalog


def build_pack_metadata(
    *,
    repo_root: Path,
    game: str,
    reports_root: Path | None = None,
    verify_live: bool = False,
    timings_json: Path | None = None,
    task_filter: set[str] | None = None,
    force: bool = False,
    full_reset: bool = False,
    write_catalog: bool = True,
    progress_callback: Any | None = None,
) -> dict[str, Any]:
    """Generate/update metadata.json for all tasks in <repo_root>/tests/<game> plus catalog & QA report.

    When verify_live=True, live 3-mode pytest runs are **incremental by default**: tasks already
    certified with ``live_pytest_junit`` whose task content SHA-256 has not changed are skipped
    unless ``full_reset=True`` (or ``force=True``). Outputs are checkpointed after each live task.
    When timings_json is provided, verified multi-mode JUnit phase timings are imported directly
    with provenance ``live_pytest_junit`` without re-running AWS tests.
    """
    game_root = repo_root / "tests" / game
    if not game_root.exists():
        raise FileNotFoundError(f"Game directory not found: {game_root}")

    report_dir = (
        (reports_root / "reports")
        if (reports_root and (reports_root / "reports").exists())
        else (reports_root or (repo_root / "reports"))
    )
    memory_lookup = _load_memory_lookup(game_root)
    trace_estimates = _load_trace_setup_estimates(reports_root)
    existing_qa_map = _load_existing_qa_map(report_dir, game)
    timings_map = load_timings_json(timings_json) if timings_json is not None else {}

    task_dirs = sorted(
        p.parent for p in game_root.glob("*/session.json") if p.parent.is_dir()
    )
    effective_full_reset = bool(full_reset or force)
    catalog_by_id: dict[str, dict[str, Any]] = {}
    qa_by_id: dict[str, dict[str, Any]] = {}

    # Pre-seed existing metadata & QA entries so checkpoint writes during live runs preserve all tasks
    for task_dir in task_dirs:
        tid = task_dir.name
        meta_path = task_dir / "metadata.json"
        if meta_path.exists():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    catalog_by_id[tid] = loaded
            except (json.JSONDecodeError, OSError):
                pass
        if tid in existing_qa_map:
            qa_by_id[tid] = existing_qa_map[tid]

    live_run_summary: dict[str, Any] | None = None
    if verify_live:
        live_run_summary = {
            "mode": "full_reset" if effective_full_reset else "incremental",
            "ran": 0,
            "skipped_cached": 0,
            "certified": 0,
            "failed": 0,
            "reasons": {},
        }

    total_tasks = len(task_dirs)
    for idx, task_dir in enumerate(task_dirs, start=1):
        tid = task_dir.name
        if task_filter and not any(tid == f or tid.startswith(f"{f}_") or f in tid for f in task_filter):
            continue

        mem_entry, mem_var = memory_lookup.get(tid, (None, None))
        art_ver = _parse_artifact_verification(reports_root, tid)
        existing_meta = catalog_by_id.get(tid)
        current_hash = compute_task_content_hash(task_dir)

        live_ver: dict[str, Any] | None = None
        if verify_live:
            run_live, reason = should_run_live_verification(
                existing_meta,
                current_hash,
                full_reset=effective_full_reset,
            )
            assert live_run_summary is not None
            live_run_summary["reasons"][tid] = reason
            if run_live:
                if progress_callback:
                    progress_callback(f"[{idx}/{total_tasks}] {tid}: RUN live 3-mode pytest (reason: {reason})")
                live_ver = verify_task_live_junit(task_dir, pytest_rootdir=repo_root)
                live_run_summary["ran"] += 1
                if live_ver.get("certified"):
                    live_run_summary["certified"] += 1
                else:
                    live_run_summary["failed"] += 1
                if progress_callback:
                    status_lbl = "CERTIFIED" if live_ver.get("certified") else "FAILED"
                    progress_callback(
                        f"[{idx}/{total_tasks}] {tid}: {status_lbl} "
                        f"(setup={live_ver.get('setup_seconds_estimate')}s)"
                    )
            else:
                live_run_summary["skipped_cached"] += 1
                if progress_callback:
                    progress_callback(f"[{idx}/{total_tasks}] {tid}: SKIP (cached live_pytest_junit)")
        elif tid in timings_map:
            live_ver = timings_map[tid]

        meta = build_task_metadata(
            task_dir,
            memory_entry=mem_entry,
            memory_var=mem_var,
            trace_setup_seconds=trace_estimates.get(tid),
            artifact_verification=art_ver,
            live_verification=live_ver,
            force=force,
        )
        _atomic_write_json(task_dir / "metadata.json", meta)
        catalog_by_id[tid] = meta

        qa_row: dict[str, Any] = {
            "task_id": tid,
            "title": meta["title"],
            "category": meta["category"],
            "task_type": meta["task_type"],
            "difficulty": meta["difficulty"],
            "estimated_minutes": meta["estimated_minutes"],
            "marks": meta["marks"],
            "setup_seconds_estimate": meta["setup_seconds_estimate"],
            "check_seconds_estimate": meta["check_seconds_estimate"],
            "check_fail_seconds_estimate": meta["check_fail_seconds_estimate"],
            "cleanup_seconds_estimate": meta["cleanup_seconds_estimate"],
            "services": meta["services"],
            "provenance": meta["provenance"],
        }
        prev_qa_ver = (qa_by_id.get(tid) or {}).get("verification")
        if live_ver is not None:
            qa_row["verification"] = live_ver
        elif (
            isinstance(prev_qa_ver, dict)
            and prev_qa_ver.get("source") == "live_pytest_junit"
            and meta["provenance"].get("verification") == "live_pytest_junit"
        ):
            qa_row["verification"] = prev_qa_ver
        elif art_ver is not None:
            qa_row["verification"] = art_ver
        else:
            qa_row["verification"] = {"source": "default", "certified": None}
        qa_by_id[tid] = qa_row

        # Incremental checkpoint after each live pytest run so partial runs resume cleanly
        if live_ver is not None:
            _write_pack_outputs(
                game=game,
                game_root=game_root,
                report_dir=report_dir,
                catalog_tasks=[catalog_by_id[d.name] for d in task_dirs if d.name in catalog_by_id],
                qa_entries=[qa_by_id[d.name] for d in task_dirs if d.name in qa_by_id],
                write_catalog=write_catalog,
                live_run_summary=live_run_summary,
            )

    return _write_pack_outputs(
        game=game,
        game_root=game_root,
        report_dir=report_dir,
        catalog_tasks=[catalog_by_id[d.name] for d in task_dirs if d.name in catalog_by_id],
        qa_entries=[qa_by_id[d.name] for d in task_dirs if d.name in qa_by_id],
        write_catalog=write_catalog,
        live_run_summary=live_run_summary,
    )
