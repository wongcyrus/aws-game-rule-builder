#!/usr/bin/env python3
"""Query Account A AWS Cost Explorer for billed Amazon Bedrock usage."""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sys
from typing import Any

# Ensure repo root is on sys.path when invoked directly as `python scripts/bedrock_cost_report.py`.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from agents.config import STRANDS_CONFIG  # noqa: E402


def resolve_date_range(
    days: int = 7,
    start: str | None = None,
    end: str | None = None,
    *,
    today_utc: date | None = None,
) -> tuple[str, str]:
    """Compute inclusive Start and exclusive End ISO dates for Cost Explorer."""
    today = today_utc or datetime.now(timezone.utc).date()
    if end is not None:
        end_str = end
        end_date = date.fromisoformat(end_str)
    else:
        # Cost Explorer End is exclusive; tomorrow includes today's UTC partial charges.
        end_date = today + timedelta(days=1)
        end_str = end_date.isoformat()

    if start is not None:
        start_str = start
    else:
        safe_days = max(1, int(days))
        start_str = (end_date - timedelta(days=safe_days)).isoformat()
    return start_str, end_str


def fetch_bedrock_costs(
    ce_client: Any,
    *,
    start_date: str,
    end_date: str,
) -> dict[str, Any]:
    """Query ce:GetCostAndUsage for Amazon Bedrock UnblendedCost excluding Credits/Refunds."""
    by_usage_type: dict[str, float] = defaultdict(float)
    by_day: dict[str, float] = defaultdict(float)
    next_token: str | None = None

    while True:
        kwargs: dict[str, Any] = {
            "TimePeriod": {"Start": start_date, "End": end_date},
            "Granularity": "DAILY",
            "Metrics": ["UnblendedCost"],
            "Filter": {
                "And": [
                    {
                        "Dimensions": {
                            "Key": "SERVICE",
                            "Values": ["Amazon Bedrock"],
                        }
                    },
                    {
                        "Not": {
                            "Dimensions": {
                                "Key": "RECORD_TYPE",
                                "Values": ["Credit", "Refund"],
                            }
                        }
                    },
                ]
            },
            "GroupBy": [{"Type": "DIMENSION", "Key": "USAGE_TYPE"}],
        }
        if next_token:
            kwargs["NextPageToken"] = next_token

        resp = ce_client.get_cost_and_usage(**kwargs)
        for day_row in resp.get("ResultsByTime", []):
            day_key = str(day_row.get("TimePeriod", {}).get("Start", "unknown"))
            for group in day_row.get("Groups", []):
                keys = group.get("Keys") or ["unknown"]
                usage_type = str(keys[0])
                amount_str = (
                    group.get("Metrics", {})
                    .get("UnblendedCost", {})
                    .get("Amount", "0")
                )
                amount = float(amount_str)
                by_usage_type[usage_type] += amount
                by_day[day_key] += amount

        next_token = resp.get("NextPageToken")
        if not next_token:
            break

    total_usd = round(sum(by_usage_type.values()), 6)
    sorted_usage = {
        k: round(v, 6)
        for k, v in sorted(by_usage_type.items(), key=lambda kv: (-kv[1], kv[0]))
    }
    sorted_days = {k: round(v, 6) for k, v in sorted(by_day.items())}
    return {
        "start_date": start_date,
        "end_date_exclusive": end_date,
        "total_usd": total_usd,
        "by_usage_type": sorted_usage,
        "by_day": sorted_days,
    }


def format_cost_report(summary: dict[str, Any]) -> str:
    """Format deterministic Bedrock Cost Explorer summary for CLI output."""
    lines = [
        f"Amazon Bedrock Cost Explorer Report ({summary['start_date']} to {summary['end_date_exclusive']} exclusive)",
        f"Total UnblendedCost (excl. Credits/Refunds): ${summary['total_usd']:.6f}",
        "",
        "By Usage Type:",
    ]
    by_usage = summary.get("by_usage_type") or {}
    if not by_usage:
        lines.append("  (no billed Amazon Bedrock usage reported in this window)")
    else:
        for usage_type, usd in by_usage.items():
            lines.append(f"  - {usage_type}: ${usd:.6f}")

    by_day = summary.get("by_day") or {}
    if by_day:
        lines.append("")
        lines.append("By Day (UTC):")
        for day_key, usd in by_day.items():
            lines.append(f"  - {day_key}: ${usd:.6f}")

    lines.append("")
    lines.append(
        "Note: AWS Cost Explorer reflects billed charges with ~24-48h lag; "
        "use per-task reports/artifacts/<task_id>/usage_trace.json for immediate run totals."
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Report billed Amazon Bedrock costs from Account A Cost Explorer."
    )
    parser.add_argument("--days", type=int, default=7, help="Number of trailing days (default: 7)")
    parser.add_argument("--start", type=str, default=None, help="Inclusive start date (YYYY-MM-DD)")
    parser.add_argument("--end", type=str, default=None, help="Exclusive end date (YYYY-MM-DD)")
    args = parser.parse_args(argv)

    start_str, end_str = resolve_date_range(args.days, args.start, args.end)
    session = STRANDS_CONFIG.create_boto_session()
    ce_client = session.client("ce", region_name="us-east-1")
    summary = fetch_bedrock_costs(ce_client, start_date=start_str, end_date=end_str)
    print(format_cost_report(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
