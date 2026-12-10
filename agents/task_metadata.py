"""Provenance-tracked task metadata builder, catalog generator, and live 3-mode JUnit verifier."""
from __future__ import annotations

from datetime import datetime, timezone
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

PROVENANCE_RANK: dict[str, int] = {
    "default": 0,
    "idea_memory": 1,
    "artifact_log": 2,
    "trace_log": 3,
    "cfn_fingerprint": 3,
    "instruction_md": 3,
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


def _can_override(existing_source: str | None, new_source: str, *, force: bool = False) -> bool:
    if not existing_source:
        return True
    if existing_source == "manual" and not force:
        return False
    if force:
        return True
    return PROVENANCE_RANK.get(new_source, 0) >= PROVENANCE_RANK.get(existing_source, 0)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2) + "\n"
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
            tmp.write(serialized)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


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


def _extract_instruction_title(task_dir: Path, fallback: str) -> tuple[str, str]:
    inst_path = task_dir / "instruction.md"
    if inst_path.exists():
        for line in inst_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                title = stripped.lstrip("#").strip()
                if title:
                    return title, "instruction_md"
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


def parse_junit_xml(junit_path: Path) -> dict[str, Any]:
    """Parse pytest --junitxml into per-phase durations and exact pass/fail/skip statuses."""
    tree = ET.parse(junit_path)
    root = tree.getroot()
    cases: dict[str, dict[str, Any]] = {}
    total_time = 0.0
    for tc in root.iter("testcase"):
        name = tc.attrib.get("name", "")
        classname = tc.attrib.get("classname", "")
        duration = float(tc.attrib.get("time", "0") or 0.0)
        total_time += duration
        if tc.find("failure") is not None or tc.find("error") is not None:
            status = "failed"
        elif tc.find("skipped") is not None:
            status = "skipped"
        else:
            status = "passed"
        key = name or classname
        cases[key] = {"status": status, "duration_seconds": round(duration, 2)}
    return {
        "total_duration_seconds": round(total_time, 2),
        "cases": cases,
    }


def _evaluate_3mode_junit(
    answer_junit: dict[str, Any],
    skip_junit: dict[str, Any],
    wrong_junit: dict[str, Any] | None,
) -> dict[str, Any]:
    """Evaluate strict 3-mode verification criteria and extract real per-phase AWS durations."""
    ans_cases = answer_junit["cases"]
    skp_cases = skip_junit["cases"]
    wrg_cases = wrong_junit["cases"] if wrong_junit else {}

    answer_passed = bool(ans_cases) and all(c["status"] == "passed" for c in ans_cases.values())
    skip_check_failed = (
        skp_cases.get("test_answer", {}).get("status") == "skipped"
        and (
            skp_cases.get("test_check", {}).get("status") == "failed"
            or skp_cases.get("test_challenge", {}).get("status") == "failed"
        )
    )
    wrong_check_failed: bool | None = None
    if wrong_junit is not None:
        wrong_check_failed = (
            wrg_cases.get("test_answer", {}).get("status") == "passed"
            and (
                wrg_cases.get("test_check", {}).get("status") == "failed"
                or wrg_cases.get("test_challenge", {}).get("status") == "failed"
            )
            and wrg_cases.get("test_cleanup", {}).get("status") == "passed"
        )

    setup_sec = ans_cases.get("test_setup", {}).get("duration_seconds", 0.0)
    ready_sec = ans_cases.get("test_ready", {}).get("duration_seconds", 0.0)
    setup_estimate = max(1, int(round(setup_sec + ready_sec)))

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
        "setup_seconds_estimate": setup_estimate,
        "phase_durations_seconds": {
            name: info["duration_seconds"] for name, info in ans_cases.items()
        },
        "answer_total_seconds": answer_junit["total_duration_seconds"],
        "skip_answer_total_seconds": skip_junit["total_duration_seconds"],
        "wrong_answer_total_seconds": wrong_junit["total_duration_seconds"] if wrong_junit else None,
    }


def verify_task_live_junit(
    task_dir: Path,
    *,
    pytest_rootdir: Path,
    timeout_seconds: int = 600,
) -> dict[str, Any]:
    """Run live 3-mode pytest --junitxml against Account B and return certified JUnit telemetry."""
    from agents.config import build_academy_subprocess_env

    env_base = build_academy_subprocess_env()
    python_bin = sys.executable

    def _run_mode(extra_env: dict[str, str], label: str) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix=f"junit_{label}_") as tmpdir:
            junit_file = Path(tmpdir) / f"{label}.xml"
            env = dict(env_base)
            env.update(extra_env)
            subprocess.run(
                [
                    python_bin,
                    "-m",
                    "pytest",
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
                return {"total_duration_seconds": 0.0, "cases": {}}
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

    if live_verification and live_verification.get("setup_seconds_estimate") is not None:
        setup_sec = int(live_verification["setup_seconds_estimate"])
        setup_src = "live_pytest_junit"
    elif trace_setup_seconds is not None:
        setup_sec = int(trace_setup_seconds)
        setup_src = "trace_log"
    else:
        setup_sec = 10 if task_type == "create" else 35
        setup_src = "default"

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

    out: dict[str, Any] = dict(existing)
    prov: dict[str, str] = dict(existing_prov)

    candidates: list[tuple[str, Any, str]] = [
        ("title", title, title_src),
        ("category", category, category_src),
        ("task_type", task_type, task_type_src),
        ("difficulty", difficulty, diff_src),
        ("estimated_minutes", est_minutes, est_src),
        ("setup_seconds_estimate", setup_sec, setup_src),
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


def build_pack_metadata(
    *,
    repo_root: Path,
    game: str,
    reports_root: Path | None = None,
    verify_live: bool = False,
    task_filter: set[str] | None = None,
    force: bool = False,
    write_catalog: bool = True,
) -> dict[str, Any]:
    """Generate/update metadata.json for all tasks in <repo_root>/tests/<game> plus catalog & QA report."""
    game_root = repo_root / "tests" / game
    if not game_root.exists():
        raise FileNotFoundError(f"Game directory not found: {game_root}")

    memory_lookup = _load_memory_lookup(game_root)
    trace_estimates = _load_trace_setup_estimates(reports_root)

    task_dirs = sorted(
        p.parent for p in game_root.glob("*/session.json") if p.parent.is_dir()
    )
    catalog_tasks: list[dict[str, Any]] = []
    qa_entries: list[dict[str, Any]] = []

    for task_dir in task_dirs:
        tid = task_dir.name
        if task_filter and not any(tid == f or tid.startswith(f"{f}_") or f in tid for f in task_filter):
            # Still include existing metadata in catalog if present
            existing_meta = task_dir / "metadata.json"
            if existing_meta.exists():
                catalog_tasks.append(json.loads(existing_meta.read_text(encoding="utf-8")))
            continue

        mem_entry, mem_var = memory_lookup.get(tid, (None, None))
        art_ver = _parse_artifact_verification(reports_root, tid)
        live_ver: dict[str, Any] | None = None
        if verify_live:
            live_ver = verify_task_live_junit(task_dir, pytest_rootdir=repo_root)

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
        catalog_tasks.append(meta)

        qa_row: dict[str, Any] = {
            "task_id": tid,
            "title": meta["title"],
            "category": meta["category"],
            "task_type": meta["task_type"],
            "difficulty": meta["difficulty"],
            "estimated_minutes": meta["estimated_minutes"],
            "setup_seconds_estimate": meta["setup_seconds_estimate"],
            "services": meta["services"],
            "provenance": meta["provenance"],
        }
        if live_ver is not None:
            qa_row["verification"] = live_ver
        elif art_ver is not None:
            qa_row["verification"] = art_ver
        else:
            qa_row["verification"] = {"source": "default", "certified": None}
        qa_entries.append(qa_row)

    by_category: dict[str, int] = {}
    by_archetype: dict[str, int] = {}
    by_difficulty: dict[str, int] = {}
    for t in catalog_tasks:
        by_category[t["category"]] = by_category.get(t["category"], 0) + 1
        by_archetype[t["task_type"]] = by_archetype.get(t["task_type"], 0) + 1
        by_difficulty[t["difficulty"]] = by_difficulty.get(t["difficulty"], 0) + 1

    catalog = {
        "schema_version": SCHEMA_VERSION,
        "game": game,
        "generated_at": _now_utc_iso(),
        "total_tasks": len(catalog_tasks),
        "summary": {
            "by_category": dict(sorted(by_category.items())),
            "by_archetype": dict(sorted(by_archetype.items())),
            "by_difficulty": dict(sorted(by_difficulty.items())),
        },
        "tasks": catalog_tasks,
    }
    if write_catalog:
        _atomic_write_json(game_root / "catalog.json", catalog)

    # Write sanitized verification/catalog QA report
    report_dir = (reports_root / "reports") if (reports_root and (reports_root / "reports").exists()) else (reports_root or (repo_root / "reports"))
    report_dir.mkdir(parents=True, exist_ok=True)
    qa_payload = {
        "schema_version": SCHEMA_VERSION,
        "game": game,
        "generated_at": _now_utc_iso(),
        "total_tasks": len(qa_entries),
        "summary": catalog["summary"],
        "tasks": qa_entries,
    }
    sanitized_json = sanitize_text(json.dumps(qa_payload, indent=2)) + "\n"
    (report_dir / f"pack_verification_report_{game}.json").write_text(sanitized_json, encoding="utf-8")

    md_lines = [
        f"# Task Catalog & Verification Report (`{game}`)",
        "",
        f"- **Generated (UTC)**: `{qa_payload['generated_at']}`",
        f"- **Total Tasks**: `{len(qa_entries)}`",
        f"- **Archetypes**: `{catalog['summary']['by_archetype']}`",
        f"- **Categories**: `{catalog['summary']['by_category']}`",
        "",
        "| Task ID | Title | Category | Type | Difficulty | Est. Min (Source) | Setup Sec (Source) | Services | Verification Source |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in qa_entries:
        p = r["provenance"]
        svcs = ", ".join(r["services"])
        md_lines.append(
            f"| `{r['task_id']}` | {r['title']} | {r['category']} | `{r['task_type']}` | `{r['difficulty']}` "
            f"| {r['estimated_minutes']}m (`{p.get('estimated_minutes')}`) "
            f"| {r['setup_seconds_estimate']}s (`{p.get('setup_seconds_estimate')}`) "
            f"| `{svcs}` | `{p.get('verification')}` |"
        )
    (report_dir / f"pack_verification_report_{game}.md").write_text(
        sanitize_text("\n".join(md_lines) + "\n"),
        encoding="utf-8",
    )
    return catalog
